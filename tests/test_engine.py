import copy
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from stockagents.market_sim import simulate_market

from sim1 import __main__ as cli
from sim1.engine import Engine, Ledger, Market, SimError, load_config, new_state

ROOT = Path(__file__).resolve().parent.parent


def write_prices(data_dir: Path, code: str, df: pd.DataFrame) -> None:
    (data_dir / "prices").mkdir(parents=True, exist_ok=True)
    out = pd.DataFrame({"date": df.index.strftime("%Y-%m-%d"), "open": df["open"].round(2),
                        "high": df["high"].round(2), "low": df["low"].round(2),
                        "close": df["close"].round(2), "change": 0, "volume_shares": df["volume"].astype(int),
                        "turnover_ntd": 0, "transactions": 1, "source": "test"})
    out.to_csv(data_dir / "prices" / f"{code}.csv", index=False)


@pytest.fixture
def cfg():
    return load_config(ROOT / "config" / "sim.toml")


@pytest.fixture
def market_dir(tmp_path):
    """兩檔合成行情：0050 約 200 元、2330 約 1000 元，約 500 個交易日。"""
    d = tmp_path / "data"
    for code, scale, seed in (("0050", 2.0, 1), ("2330", 10.0, 2)):
        df = simulate_market(days=500, seed=seed)
        df.index = pd.bdate_range("2024-01-01", periods=len(df))
        for c in ("open", "high", "low", "close"):
            df[c] = df[c] * scale
        write_prices(d, code, df)
    return d


def flat_dir(tmp_path, days=40, start="2026-12-01", price=100.0, codes=("0050", "2330")):
    d = tmp_path / "flat"
    idx = pd.bdate_range(start, periods=days)
    for code in codes:
        df = pd.DataFrame({"open": price, "high": price, "low": price, "close": price, "volume": 1000.0},
                          index=idx)
        write_prices(d, code, df)
    return d, idx


def make(cfg, data_dir, start, dividends=None):
    m = Market(data_dir, ["0050", "2330"], dividends)
    return Engine(cfg, m, new_state(cfg, start), {"sim1": "test"})


def test_idempotent_rerun(cfg, market_dir, tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    e = make(cfg, market_dir, "2025-03-03")
    days = e.run()
    ledger.save(e)
    again = Engine(cfg, Market(market_dir, ["0050", "2330"], None), ledger.load_state())
    assert days and again.run() == []
    with pytest.raises(SimError):
        ledger.save(e)  # 同一批交易不能再寫一次


def test_incremental_equals_one_shot(cfg, market_dir, tmp_path):
    one = make(cfg, market_dir, "2025-03-03")
    one.run()
    Ledger(tmp_path / "a").save(one)
    step = make(cfg, market_dir, "2025-03-03")
    step.run(until=pd.Timestamp("2025-06-30"))
    Ledger(tmp_path / "b").save(step)
    rest = Engine(cfg, Market(market_dir, ["0050", "2330"], None), Ledger(tmp_path / "b").load_state(),
                  {"sim1": "test"})
    rest.run()
    Ledger(tmp_path / "b").save(rest)
    for name in ("nav.csv", "trades.csv"):
        assert (tmp_path / "a" / name).read_text() == (tmp_path / "b" / name).read_text()


def test_dca_buys_next_open_with_costs(cfg, tmp_path):
    d, idx = flat_dir(tmp_path)
    e = make(cfg, d, f"{idx[0]:%Y-%m-%d}")
    e.run(until=idx[1])
    buys = [t for t in e.trades if t["side"] == "buy" and t["route"] == "A"]
    assert len(buys) == 1 and buys[0]["date"] == f"{idx[1]:%Y-%m-%d}"
    t = buys[0]
    assert t["price"] == pytest.approx(100 * 1.002)
    assert t["fee"] == np.floor(t["shares"] * t["price"] * 0.001425 * 0.6)
    assert e.state["routes"]["A"]["cash"] >= 0


def test_monthly_contribution_on_pay_day(cfg, tmp_path):
    d, idx = flat_dir(tmp_path, days=45, start="2026-12-01")
    e = make(cfg, d, "2026-12-01")
    e.run()
    contrib = [t for t in e.trades if t["side"] == "contribution"]
    # 12 月是起始月不另入帳；2027-01-06 是週三，當天入帳
    assert {t["date"] for t in contrib} == {"2027-01-06"}
    assert e.state["routes"]["A"]["contributed"] == 75000


def test_pay_day_on_holiday_moves_to_next_trading_day(cfg, tmp_path):
    d, idx = flat_dir(tmp_path, days=45, start="2026-12-01")
    for code in ("0050", "2330"):
        p = d / "prices" / f"{code}.csv"
        df = pd.read_csv(p)
        df[df["date"] != "2027-01-06"].to_csv(p, index=False)
    e = make(cfg, d, "2026-12-01")
    e.run()
    assert {t["date"] for t in e.trades if t["side"] == "contribution"} == {"2027-01-07"}


def test_split_multiplies_holdings(cfg, tmp_path):
    d, idx = flat_dir(tmp_path, days=10, start="2025-06-10", price=200.0)
    p = d / "prices" / "0050.csv"
    df = pd.read_csv(p)
    df.loc[df["date"] >= f"{idx[6]:%Y-%m-%d}", ["open", "high", "low", "close"]] = 50.0
    df.to_csv(p, index=False)
    (d / "splits").mkdir()
    (d / "splits" / "0050.csv").write_text(f"date,type,before_price,after_price,ratio,source\n{idx[6]:%Y-%m-%d},分割,200,50,4,t\n")
    e = make(cfg, d, f"{idx[0]:%Y-%m-%d}")
    e.run(until=idx[5])
    before, nav_before = e.state["routes"]["A"]["positions"]["0050"], e.nav("A", idx[5])[0]
    e.run(until=idx[6])
    assert e.state["routes"]["A"]["positions"]["0050"] == before * 4
    assert e.nav("A", idx[6])[0] == pytest.approx(nav_before)
    hist = e.m.history("0050", idx[6])
    assert hist["close"].nunique() == 1  # 還原後沒有假的 75% 下跌


def test_dividend_entitlement_and_payment(cfg, tmp_path):
    d, idx = flat_dir(tmp_path)
    dv = tmp_path / "div.csv"
    dv.write_text(f"code,ex_date,cash_dividend,pay_date\n0050,{idx[5]:%Y-%m-%d},1.5,{idx[10]:%Y-%m-%d}\n")
    e = make(cfg, d, f"{idx[0]:%Y-%m-%d}", dv)
    e.run(until=idx[9])
    held = e.state["routes"]["A"]["positions"]["0050"]
    assert e.state["receivables"] and not [t for t in e.trades if t["side"] == "dividend"]
    e.run(until=idx[10])
    paid = [t for t in e.trades if t["side"] == "dividend" and t["route"] == "A"]
    assert paid and paid[0]["cash_flow"] == pytest.approx(held * 1.5)


def test_signal_route_waits_for_warmup(cfg, tmp_path):
    d, idx = flat_dir(tmp_path)
    e = make(cfg, d, f"{idx[0]:%Y-%m-%d}")
    e.run()
    assert not [t for t in e.trades if t["route"] == "B" and t["side"] in ("buy", "sell")]
    assert all("不足" in rec["codes"]["2330"]["reason"] for rec in e.decisions if rec["route"] == "B")


def test_signal_route_trades_after_warmup(cfg, market_dir):
    e = make(cfg, market_dir, "2025-03-03")
    e.run()
    b = [t for t in e.trades if t["route"] == "B" and t["side"] in ("buy", "sell")]
    assert b, "暖身期過後操作型路線應該會交易"
    rec = [r for r in e.decisions if r["route"] == "B"][-1]
    assert {"analysts", "committee_target"} <= set(rec["codes"]["0050"])
    for name, r in e.state["routes"].items():
        assert r["cash"] >= -1e-6 and all(v > 0 for v in r["positions"].values())


def test_stop_drawdown_liquidates_and_transfers(tmp_path, monkeypatch):
    import sim1.engine as eng
    # 讓委員會永遠全看多，確定會滿手持股再遇到崩跌
    monkeypatch.setattr(eng, "decide", lambda df, c: {"target": 1.0, "score": 1.0, "risk_scale": 1.0, "analysts": {}})
    cfg = load_config(ROOT / "config" / "sim.toml")
    cfg = copy.deepcopy(cfg)
    cfg["routes"]["B"]["warmup_days"] = 5
    idx = pd.bdate_range("2026-01-01", periods=60)
    d = tmp_path / "crash"
    for code in ("0050", "2330"):
        px = np.concatenate([np.full(10, 100.0), np.linspace(100, 20, 50)])  # 買進後崩跌
        df = pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": 1000.0}, index=idx)
        write_prices(d, code, df)
    e = Engine(cfg, Market(d, ["0050", "2330"], None), new_state(cfg, "2026-01-01"), {})
    e.run()
    b = e.state["routes"]["B"]
    assert [t for t in e.trades if t["route"] == "B" and t["side"] == "buy"]
    assert b["status"] == "stopped" and not b["positions"] and b["cash"] > 0
    stop_day = next(r["date"] for r in e.decisions if r["route"] == "B" and "event" in r)
    assert all(t["date"] <= stop_day for t in e.trades if t["route"] == "B" and t["side"] == "buy")


def test_cli_run_report_and_stale(cfg, market_dir, tmp_path, monkeypatch):
    ledger = tmp_path / "ledger"
    assert cli.main(["--data", str(market_dir), "run", "--ledger", str(ledger), "--start", "2025-03-03"]) == 0
    assert cli.main(["--data", str(market_dir), "run", "--ledger", str(ledger)]) == 0  # 無新資料
    out = tmp_path / "r.md"
    assert cli.main(["report", "--ledger", str(ledger), "--out", str(out)]) == 0
    assert "對照組" in out.read_text()
    # 合成資料在 2025 年就結束，相對今天一定過期
    assert cli.main(["--data", str(market_dir), "run", "--ledger", str(ledger), "--check-stale"]) == 2
    state = json.loads((ledger / "state.json").read_text())
    assert state["last_processed_date"] >= "2025-03-03"


def test_replay_refuses_existing_ledger(cfg, market_dir, tmp_path):
    out = tmp_path / "replay"
    assert cli.main(["--data", str(market_dir), "replay", "--start", "2025-03-03", "--out", str(out)]) == 0
    assert (out / "REPORT.md").exists()
    assert cli.main(["--data", str(market_dir), "replay", "--start", "2025-03-03", "--out", str(out)]) == 1


def test_orders_skip_market_holiday(cfg, tmp_path):
    """12/25 休市：資料沒有這天，12/24 收盤的掛單要在 12/28 開盤成交。"""
    d, idx = flat_dir(tmp_path, days=6, start="2026-12-23")
    for code in ("0050", "2330"):
        p = d / "prices" / f"{code}.csv"
        df = pd.read_csv(p)
        df[df["date"] != "2026-12-25"].to_csv(p, index=False)
    e = make(cfg, d, "2026-12-24")
    e.run()
    buys = {t["date"] for t in e.trades if t["side"] == "buy"}
    assert buys == {"2026-12-28"}


def test_waits_until_all_codes_have_data(cfg, tmp_path):
    d, idx = flat_dir(tmp_path, days=5, start="2026-12-21")
    p = d / "prices" / "2330.csv"
    df = pd.read_csv(p)
    df.iloc[:-1].to_csv(p, index=False)  # 2330 最後一天還沒到
    e = make(cfg, d, "2026-12-21")
    days = e.run()
    assert days[-1] == idx[-2]


def test_chips_and_revenue_recorded_without_lookahead(cfg, tmp_path):
    d, idx = flat_dir(tmp_path, days=30, start="2026-12-01")
    (d / "institutional").mkdir()
    (d / "institutional" / "2330.csv").write_text(
        f"date,foreign_net,trust_net,dealer_net,total_net,source\n{idx[3]:%Y-%m-%d},10,-2,1,9,twse\n")
    (d / "revenue").mkdir()
    (d / "revenue" / "2330.csv").write_text(
        "month,revenue_k,revenue_last_year_k,yoy_pct,mom_pct,source\n"
        "2026-10,100,,,,x\n2026-11,120,,,,x\n2026-12,130,,,,x\n")
    e = make(cfg, d, "2026-12-01")
    e.run()
    recs = {r["date"]: r["codes"]["2330"]["observed_only"] for r in e.decisions if r["route"] == "B"}
    assert recs[f"{idx[3]:%Y-%m-%d}"]["chips"]["total_net"] == 9
    assert recs["2026-12-09"]["revenue"]["month"] == "2026-10"   # 11 月營收 12/10 才算公布
    assert recs["2026-12-10"]["revenue"]["month"] == "2026-11"
    assert all(v.get("revenue", {}).get("month") != "2026-12" for k, v in recs.items() if k < "2027-01-10")
