"""虛擬新鮮人的帳本狀態機。

每個交易日依序處理：
1. 除息日：以「除息前一日收盤」的持股登記應收股利；到發放日才入帳。
2. 用當天開盤價成交前一天收盤時產生的掛單（先賣後買）。
3. 發薪日入帳（正式帳第一天入帳起始資金）。
4. 收盤後依各路線規則產生明天的掛單，並把決策理由寫進 decisions.jsonl。
5. 用收盤價計算各路線淨值。

處理過的日期不會再處理（last_processed_date），所以同一天重跑不會重複交易。
整段先在記憶體算完，最後一次寫入檔案；中途出錯就什麼都不寫。
"""
from __future__ import annotations

import csv
import json
import os
import subprocess
import tomllib
from pathlib import Path

import pandas as pd
from stockagents.committees import decide
from stockagents.costs import TwCosts
from stockagents.toolkits import adjust, load_dividends, load_prices, load_splits

TRADE_FIELDS = ["trade_id", "date", "route", "code", "side", "shares", "price", "fee", "tax",
                "cash_flow", "reason"]
NAV_FIELDS = ["date", "route", "cash", "holdings_value", "nav", "contributed", "status"]


class SimError(RuntimeError):
    pass


def load_config(path: str | Path) -> dict:
    with Path(path).open("rb") as f:
        cfg = tomllib.load(f)
    for name, r in cfg["routes"].items():
        if r["kind"] not in ("dca", "signal"):
            raise SimError(f"路線 {name} 的 kind 必須是 dca 或 signal")
    return cfg


def route_codes(r: dict) -> list[str]:
    s = r["symbols"]
    return list(s.keys()) if isinstance(s, dict) else list(s)


def all_codes(cfg: dict) -> list[str]:
    return sorted({c for r in cfg["routes"].values() for c in route_codes(r)})


def costs_from(cfg: dict) -> TwCosts:
    return TwCosts(**cfg.get("costs", {}))


def code_versions(root: Path) -> dict:
    """記下這次用了哪一版程式，之後才查得到哪版程式下了哪筆單。"""
    versions = {}
    req = root / "requirements.txt"
    if req.exists():
        for line in req.read_text().splitlines():
            if "Stock-Brainstorming@" in line:
                versions["stockagents"] = line.rsplit("@", 1)[1].strip()[:12]
    sha = os.environ.get("GITHUB_SHA")
    if not sha:
        try:
            sha = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                                 text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            sha = "unknown"
    versions["sim1"] = sha[:12]
    return versions


class Market:
    def __init__(self, data_dir: str | Path, codes: list[str], dividends_path: str | Path | None,
                 pay_lag_days: int = 30):
        self.prices: dict[str, pd.DataFrame] = {}
        for c in codes:
            path = Path(data_dir) / "prices" / f"{c}.csv"
            if not path.exists():
                raise SimError(f"找不到 {path}")
            self.prices[c] = load_prices(path)
        # 股利：Stock-Toolkits 的 data/dividends 為主，config 的表可補充或覆蓋（同一除息日以 config 為準）
        self.divs = {}
        for c in codes:
            tk = load_dividends(Path(data_dir) / "dividends" / f"{c}.csv", c)
            own = load_dividends(dividends_path, c)
            both = pd.concat([tk, own]) if len(own) else tk
            both = both.drop_duplicates("ex_date", keep="last").sort_values("ex_date")
            # 沒有發放日的，假設除息後 pay_lag_days 天發放（0050、2330 通常約一個月）
            no_pay = both["pay_date"].isna() | (both["pay_date"] == both["ex_date"])
            both.loc[no_pay, "pay_date"] = both.loc[no_pay, "ex_date"] + pd.Timedelta(days=pay_lag_days)
            self.divs[c] = both.reset_index(drop=True)
        self.splits = {c: load_splits(Path(data_dir) / "splits" / f"{c}.csv") for c in codes}
        self.chips = {c: self._optional(Path(data_dir) / "institutional" / f"{c}.csv", "date") for c in codes}
        self.revenue = {c: self._optional(Path(data_dir) / "revenue" / f"{c}.csv", "month") for c in codes}

    @staticmethod
    def _optional(path: Path, key: str) -> pd.DataFrame | None:
        if not path.exists():
            return None
        df = pd.read_csv(path)
        df[key] = pd.to_datetime(df[key])
        return df.set_index(key).sort_index()

    def chips_on(self, code: str, day: pd.Timestamp) -> dict | None:
        """當天的三大法人買賣超（股數）；只記錄，不拿來下單。"""
        df = self.chips.get(code)
        if df is None or day not in df.index:
            return None
        row = df.loc[day]
        return {k: int(row[k]) for k in ("foreign_net", "trust_net", "dealer_net", "total_net")
                if pd.notna(row.get(k))}

    def revenue_known(self, code: str, day: pd.Timestamp) -> dict | None:
        """day 當天已經公布的最新月營收。月營收在次月 10 日前公布，保守以次月 10 日視為公布日。"""
        df = self.revenue.get(code)
        if df is None:
            return None
        published = df.index + pd.offsets.MonthBegin(1) + pd.Timedelta(days=9)
        known = df[published <= day]
        if known.empty:
            return None
        row = known.iloc[-1]
        out = {"month": f"{known.index[-1]:%Y-%m}"}
        for k in ("revenue_k", "yoy_pct", "mom_pct"):
            if pd.notna(row.get(k)):
                out[k] = float(row[k])
        return out

    def ready_until(self) -> pd.Timestamp:
        """所有代號都有資料的最後一天；之後的日期等資料到齊再處理。"""
        return min(df.index.max() for df in self.prices.values())

    def calendar(self) -> list[pd.Timestamp]:
        days = set()
        for df in self.prices.values():
            days |= set(df.index)
        return sorted(days)

    def bar(self, code: str, day: pd.Timestamp):
        df = self.prices[code]
        return df.loc[day] if day in df.index else None

    def last_close(self, code: str, day: pd.Timestamp) -> float | None:
        df = self.prices[code]
        past = df[df.index <= day]
        return float(past["close"].iloc[-1]) if len(past) else None

    def history(self, code: str, day: pd.Timestamp) -> pd.DataFrame:
        df = self.prices[code]
        df = df[df.index <= day]
        dv = self.divs[code]
        sp = self.splits[code]
        return adjust(df, dv[dv["ex_date"] <= day], sp[sp["date"] <= day]) if len(df) else df

    def split_on(self, code: str, day: pd.Timestamp) -> float | None:
        sp = self.splits[code]
        hit = sp[sp["date"] == day]
        return float(hit["ratio"].iloc[0]) if len(hit) else None

    def dividends_on(self, code: str, day: pd.Timestamp) -> list[dict]:
        dv = self.divs[code]
        return dv[dv["ex_date"] == day].to_dict("records")


def new_state(cfg: dict, start_date: str) -> dict:
    return {
        "schema": 1,
        "start_date": start_date,
        "last_processed_date": None,
        "last_contribution_month": None,
        "routes": {name: {"cash": 0.0, "positions": {}, "contributed": 0.0, "status": "active"}
                   for name in cfg["routes"]},
        "pending_orders": [],
        "receivables": [],
        "code_versions": {},
    }


class Engine:
    def __init__(self, cfg: dict, market: Market, state: dict, versions: dict | None = None):
        self.cfg, self.m, self.state = cfg, market, state
        self.costs = costs_from(cfg)
        self.versions = versions or {}
        self.trades: list[dict] = []
        self.navs: list[dict] = []
        self.decisions: list[dict] = []
        self._ids = set()

    # ---------- 共用 ----------
    def _trade(self, day, route, code, side, shares, price, fee, tax, cash_flow, reason):
        tid = f"{day:%Y-%m-%d}-{route}-{code}-{side}"
        if tid in self._ids:
            raise SimError(f"重複的交易編號 {tid}")
        self._ids.add(tid)
        self.trades.append({"trade_id": tid, "date": f"{day:%Y-%m-%d}", "route": route, "code": code,
                            "side": side, "shares": shares, "price": round(price, 4),
                            "fee": round(fee, 2), "tax": round(tax, 2),
                            "cash_flow": round(cash_flow, 2), "reason": reason})

    def nav(self, name: str, day: pd.Timestamp) -> tuple[float, float]:
        r = self.state["routes"][name]
        value = 0.0
        for code, shares in r["positions"].items():
            px = self.m.last_close(code, day)
            value += shares * (px or 0.0)
        return r["cash"] + value, value

    # ---------- 1. 股利 ----------
    def _dividends(self, day):
        for name, r in self.state["routes"].items():
            for code, shares in r["positions"].items():
                for d in self.m.dividends_on(code, day):
                    if shares > 0 and d["cash_dividend"] > 0:
                        self.state["receivables"].append({
                            "route": name, "code": code, "shares": shares,
                            "amount": round(shares * float(d["cash_dividend"]), 2),
                            "pay_date": f"{d['pay_date']:%Y-%m-%d}"})
        keep = []
        for rec in self.state["receivables"]:
            if pd.Timestamp(rec["pay_date"]) <= day:
                route = self._live_route(rec["route"])
                self.state["routes"][route]["cash"] += rec["amount"]
                self._trade(day, route, rec["code"], "dividend", rec["shares"], 0.0, 0.0, 0.0,
                            rec["amount"], "現金股利入帳")
            else:
                keep.append(rec)
        self.state["receivables"] = keep

    def _live_route(self, name: str) -> str:
        r = self.state["routes"][name]
        if r["status"] == "stopped" and not r["positions"]:
            return self.cfg["routes"][name].get("transfer_to", name)
        return name

    # ---------- 1b. 分割 ----------
    def _splits(self, day):
        """分割後第一個交易日：持股與未成交賣單的股數乘上倍數，成本不變。"""
        for code in self.m.prices:
            ratio = self.m.split_on(code, day)
            if not ratio:
                continue
            for name, r in self.state["routes"].items():
                old = r["positions"].get(code, 0)
                if old:
                    new = int(round(old * ratio))
                    r["positions"][code] = new
                    self._trade(day, name, code, "split", new - old, 0.0, 0.0, 0.0, 0.0,
                                f"股票分割 1 拆 {ratio:g}，{old} 股變 {new} 股")
            for o in self.state["pending_orders"]:
                if o["code"] == code and o["side"] == "sell" and o.get("shares"):
                    o["shares"] = int(round(o["shares"] * ratio))

    # ---------- 2. 成交 ----------
    def _execute(self, day):
        keep = []
        orders = sorted(self.state["pending_orders"], key=lambda o: o["side"] != "sell")
        for o in orders:
            bar = self.m.bar(o["code"], day)
            if bar is None:  # 這檔今天沒有成交（暫停交易等），留到下一個交易日
                keep.append(o)
                continue
            r = self.state["routes"][o["route"]]
            price = float(bar["open"])
            if o["side"] == "sell":
                shares = min(int(o["shares"]), int(r["positions"].get(o["code"], 0)))
                if shares <= 0:
                    continue
                px, fee, tax, got = self.costs.sell(o["code"], shares, price)
                r["cash"] += got
                left = r["positions"][o["code"]] - shares
                if left:
                    r["positions"][o["code"]] = left
                else:
                    del r["positions"][o["code"]]
                self._trade(day, o["route"], o["code"], "sell", shares, px, fee, tax, got, o["reason"])
            else:
                shares = self.costs.max_buy_shares(min(float(o["amount"]), r["cash"]), price)
                if shares <= 0:
                    continue
                px, fee, paid = self.costs.buy(shares, price)
                r["cash"] -= paid
                r["positions"][o["code"]] = r["positions"].get(o["code"], 0) + shares
                self._trade(day, o["route"], o["code"], "buy", shares, px, fee, 0.0, -paid, o["reason"])
        self.state["pending_orders"] = keep
        # 停止操作且已出清的路線，現金轉到指定路線
        for name, rcfg in self.cfg["routes"].items():
            r = self.state["routes"][name]
            target = rcfg.get("transfer_to")
            if r["status"] == "stopped" and not r["positions"] and target and r["cash"] > 0:
                amount = r["cash"]
                r["cash"] = 0.0
                self.state["routes"][target]["cash"] += amount
                self._trade(day, name, "CASH", "transfer_out", 0, 0.0, 0.0, 0.0, -amount, f"停止操作，轉入 {target}")
                self._trade(day, target, "CASH", "transfer_in", 0, 0.0, 0.0, 0.0, amount, f"來自 {name}")

    # ---------- 3. 入帳 ----------
    def _contributions(self, day):
        month = f"{day:%Y-%m}"
        first = self.state["last_processed_date"] is None
        start_month = self.state["start_date"][:7]
        if first:
            kind, key = "initial", "initial"
        elif (month > start_month and day.day >= self.cfg["capital"]["pay_day"]
              and self.state["last_contribution_month"] != month):
            kind, key = "contribution", "monthly"
        else:
            return
        for name, rcfg in self.cfg["routes"].items():
            amount = float(rcfg.get(key, 0))
            if amount <= 0:
                continue
            r = self.state["routes"][name]
            r["contributed"] += amount  # 投入額算在原路線，停止後的錢轉到 A
            dest = self._live_route(name)
            self.state["routes"][dest]["cash"] += amount
            self._trade(day, dest, "CASH", kind if dest == name else f"{kind}_from_{name}", 0, 0.0,
                        0.0, 0.0, amount, "起始資金" if first else "每月投入")
        # 起始月份以起始資金代替，當月不再另行入帳
        self.state["last_contribution_month"] = month

    # ---------- 4. 決策 ----------
    def _order(self, day, route, code, side, reason, amount=None, shares=None):
        self.state["pending_orders"].append({"route": route, "code": code, "side": side,
                                             "amount": amount, "shares": shares,
                                             "decided_on": f"{day:%Y-%m-%d}", "reason": reason})

    def _decide_dca(self, day, name, rcfg):
        r = self.state["routes"][name]
        if r["status"] != "active":
            return
        cash = r["cash"]
        if cash < rcfg.get("min_order", 0):
            return
        for code, w in rcfg["symbols"].items():
            amount = cash * float(w)
            if amount >= rcfg.get("min_order", 0) and self.m.bar(code, day) is not None:
                self._order(day, name, code, "buy", "定期定額", amount=round(amount, 2))

    def _decide_signal(self, day, name, rcfg):
        r = self.state["routes"][name]
        nav, _ = self.nav(name, day)
        codes = route_codes(rcfg)
        record = {"date": f"{day:%Y-%m-%d}", "route": name, "nav": round(nav, 2),
                  "contributed": r["contributed"], "versions": self.versions, "codes": {}}
        if r["status"] == "active" and r["contributed"] > 0 and \
                nav <= r["contributed"] * (1 - rcfg["stop_drawdown"]):
            r["status"] = "stopped"
            record["event"] = f"淨值 {nav:.0f} 低於累計投入 {r['contributed']:.0f} 的 {1 - rcfg['stop_drawdown']:.0%}，停止操作"
        if r["status"] == "stopped":
            for code, shares in list(r["positions"].items()):
                self._order(day, name, code, "sell", "停止操作，出清", shares=shares)
            self.decisions.append(record)
            return
        for code in codes:
            hist = self.m.history(code, day)
            close = self.m.last_close(code, day) or 0.0
            held = int(r["positions"].get(code, 0))
            if len(hist) < rcfg["warmup_days"] or hist.index[-1] != day:
                info = {"target": 0.0, "reason": f"歷史資料只有 {len(hist)} 天，不足 {rcfg['warmup_days']} 天，持有現金"}
                if hist.index[-1:].tolist() and hist.index[-1] != day:
                    info["reason"] = "今天沒有成交資料，維持不動"
                    record["codes"][code] = info
                    continue
                tgt = 0.0
            else:
                d = decide(hist, rcfg["committee"])
                tgt = d["target"] / len(codes)
                info = {"target": round(tgt, 4), "committee_target": round(d["target"], 4),
                        "score": round(d["score"], 4), "risk_scale": round(d["risk_scale"], 4),
                        "analysts": d["analysts"]}
            gap = tgt * nav - held * close
            if tgt == 0 and held > 0:
                self._order(day, name, code, "sell", "目標 0%，出清", shares=held)
                info["action"] = f"賣出 {held} 股"
            elif abs(gap) > rcfg["band"] * nav and abs(gap) >= rcfg["min_order"]:
                if gap > 0:
                    self._order(day, name, code, "buy", f"目標 {tgt:.0%}，加碼", amount=round(gap, 2))
                    info["action"] = f"買進約 {gap:.0f} 元"
                else:
                    n = min(held, int(-gap // close)) if close > 0 else 0
                    if n > 0:
                        self._order(day, name, code, "sell", f"目標 {tgt:.0%}，減碼", shares=n)
                        info["action"] = f"賣出 {n} 股"
            info.setdefault("action", "不動")
            observed = {"chips": self.m.chips_on(code, day), "revenue": self.m.revenue_known(code, day)}
            info["observed_only"] = {k: v for k, v in observed.items() if v}
            record["codes"][code] = info
        self.decisions.append(record)

    # ---------- 5. 淨值 ----------
    def _record_nav(self, day):
        for name, r in self.state["routes"].items():
            nav, value = self.nav(name, day)
            self.navs.append({"date": f"{day:%Y-%m-%d}", "route": name, "cash": round(r["cash"], 2),
                              "holdings_value": round(value, 2), "nav": round(nav, 2),
                              "contributed": round(r["contributed"], 2), "status": r["status"]})

    def step(self, day: pd.Timestamp) -> None:
        self._dividends(day)
        self._splits(day)
        self._execute(day)
        self._contributions(day)
        for name, rcfg in self.cfg["routes"].items():
            (self._decide_dca if rcfg["kind"] == "dca" else self._decide_signal)(day, name, rcfg)
        self._record_nav(day)
        self.state["last_processed_date"] = f"{day:%Y-%m-%d}"

    def run(self, until: pd.Timestamp | None = None) -> list[pd.Timestamp]:
        start = pd.Timestamp(self.state["start_date"])
        last = self.state["last_processed_date"]
        ready = self.m.ready_until()
        days = [d for d in self.m.calendar() if d >= start and (last is None or d > pd.Timestamp(last))
                and d <= ready and (until is None or d <= until)]
        for d in days:
            self.step(d)
        if days:
            self.state["code_versions"] = self.versions
        return days


# ---------- 檔案 ----------
class Ledger:
    """一本帳 = 一個資料夾：state.json、trades.csv、nav.csv、decisions.jsonl。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load_state(self) -> dict | None:
        p = self.path / "state.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    def existing_trade_ids(self) -> set[str]:
        p = self.path / "trades.csv"
        if not p.exists():
            return set()
        with p.open(encoding="utf-8") as f:
            return {row["trade_id"] for row in csv.DictReader(f)}

    def _append_csv(self, name, fields, rows):
        p = self.path / name
        new = not p.exists()
        tmp = p.with_suffix(".tmp")
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        with tmp.open("w", encoding="utf-8", newline="") as f:
            f.write(text)
            w = csv.DictWriter(f, fieldnames=fields)
            if new:
                w.writeheader()
            w.writerows(rows)
        return tmp, p

    def save(self, engine: Engine) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        dup = self.existing_trade_ids() & {t["trade_id"] for t in engine.trades}
        if dup:
            raise SimError(f"交易編號已存在，拒絕重複寫入：{sorted(dup)[:3]}")
        staged = [self._append_csv("trades.csv", TRADE_FIELDS, engine.trades),
                  self._append_csv("nav.csv", NAV_FIELDS, engine.navs)]
        dp = self.path / "decisions.jsonl"
        dtmp = dp.with_suffix(".tmp")
        old = dp.read_text(encoding="utf-8") if dp.exists() else ""
        dtmp.write_text(old + "".join(json.dumps(d, ensure_ascii=False) + "\n" for d in engine.decisions),
                        encoding="utf-8")
        staged.append((dtmp, dp))
        sp = self.path / "state.json"
        stmp = sp.with_suffix(".tmp")
        stmp.write_text(json.dumps(engine.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        staged.append((stmp, sp))
        for tmp, final in staged:  # 全部寫好才一起換上
            os.replace(tmp, final)
