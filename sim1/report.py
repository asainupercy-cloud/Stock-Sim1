"""從帳本產生月報（Markdown）：各路線投入、淨值、報酬，以及操作型路線對照組的差距。"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

LABELS = {"A": "長期定期定額（0050）", "B": "操作型（Stock-Brainstorming 平權投票）",
          "B_risk_only": "對照組一：不擇時、只有風控",
          "B_bench": "對照組二：B 的錢全部定期定額 0050"}
MIN_MONTHS = 24


def xirr(flows: list[tuple[pd.Timestamp, float]]) -> float | None:
    """資金加權年化報酬：投入為負、期末淨值為正。用二分法解。"""
    if len(flows) < 2 or not any(v > 0 for _, v in flows) or not any(v < 0 for _, v in flows):
        return None
    t0 = flows[0][0]
    years = [((d - t0).days / 365.0, v) for d, v in flows]
    if years[-1][0] < 1 / 365:
        return None

    def npv(r):
        return sum(v / (1 + r) ** t for t, v in years)

    lo, hi = -0.99, 10.0
    if npv(lo) * npv(hi) > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def build(ledger_dir: str | Path, title: str = "模擬帳本月報") -> str:
    d = Path(ledger_dir)
    nav = pd.read_csv(d / "nav.csv", parse_dates=["date"])
    trades = pd.read_csv(d / "trades.csv", parse_dates=["date"])
    last_day = nav["date"].max()
    first_day = nav["date"].min()
    months = (last_day.year - first_day.year) * 12 + last_day.month - first_day.month
    lines = [f"# {title}", "", f"期間：{first_day:%Y-%m-%d} 至 {last_day:%Y-%m-%d}（約 {months} 個月）", "",
             "> 只記假想資產，不是真錢，也不是投資建議。", ""]
    lines += ["| 路線 | 累計投入 | 淨值 | 損益 | 資金加權年化 | 狀態 |", "|---|---:|---:|---:|---:|---|"]
    summary = {}
    for route, g in nav.groupby("route", sort=False):
        end = g.iloc[-1]
        own = trades[(trades["route"] == route) & trades["side"].isin(["initial", "contribution"])]
        moved_in = trades[(trades["route"] == route) & trades["side"].str.contains("_from_|transfer_in", regex=True)]
        moved_out = trades[(trades["route"] == route) & (trades["side"] == "transfer_out")]
        flows = [(r.date, -r.cash_flow) for r in pd.concat([own, moved_in]).itertuples()]
        flows += [(r.date, -r.cash_flow) for r in moved_out.itertuples()]
        flows.sort(key=lambda x: x[0])
        flows.append((last_day, float(end["nav"])))
        irr = xirr(flows)
        pnl = end["nav"] - end["contributed"]
        summary[route] = {"nav": end["nav"], "contributed": end["contributed"], "irr": irr}
        lines.append(f"| {LABELS.get(route, route)} | {end['contributed']:,.0f} | {end['nav']:,.0f} | "
                     f"{pnl:+,.0f} | {'—' if irr is None else f'{irr:+.1%}'} | {end['status']} |")
    if "B" in summary:
        lines.append("")
        for k, label in (("B_risk_only", "不擇時的對照組一（看擇時有沒有用）"), ("B_bench", "定期定額的對照組二（看整體值不值得）")):
            if k in summary:
                lines.append(f"- 操作型路線比{label}多 {summary['B']['nav'] - summary[k]['nav']:+,.0f} 元。")
        if months < MIN_MONTHS:
            lines.append(f"目前只有約 {months} 個月，至少 {MIN_MONTHS} 個月才下結論。")
    monthly = (nav.assign(month=nav["date"].dt.strftime("%Y-%m"))
               .sort_values("date").groupby(["month", "route"]).last()["nav"].unstack())
    lines += ["", "## 每月底淨值", "", "| 月份 | " + " | ".join(LABELS.get(c, c) for c in monthly.columns) + " |",
              "|---|" + "---:|" * len(monthly.columns)]
    for m, row in monthly.tail(36).iterrows():
        lines.append(f"| {m} | " + " | ".join(f"{v:,.0f}" for v in row) + " |")
    recent = trades[trades["side"].isin(["buy", "sell", "dividend"])].tail(15)
    if len(recent):
        lines += ["", "## 最近的交易", "", "| 日期 | 路線 | 代號 | 動作 | 股數 | 成交價 | 手續費 | 稅 | 理由 |",
                  "|---|---|---|---|---:|---:|---:|---:|---|"]
        for r in recent.itertuples():
            lines.append(f"| {r.date:%Y-%m-%d} | {r.route} | {r.code} | {r.side} | {r.shares} | "
                         f"{r.price:,.2f} | {r.fee:,.0f} | {r.tax:,.0f} | {r.reason} |")
    return "\n".join(lines) + "\n"
