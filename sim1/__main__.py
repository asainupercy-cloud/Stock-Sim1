"""命令列：
python -m sim1 run      逐日處理正式帳（ledger/）到最新資料
python -m sim1 replay   用同一套規則重播歷史（另存，不算正式結果）
python -m sim1 report   產生月報 Markdown
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from .engine import Engine, Ledger, Market, SimError, all_codes, code_versions, load_config, new_state
from .report import build

ROOT = Path(__file__).resolve().parent.parent


def business_days_between(a: pd.Timestamp, b: pd.Timestamp) -> int:
    return int(np.busday_count(a.date(), b.date()))


def open_market(cfg, data_dir):
    return Market(data_dir or cfg["ledger"]["data_dir"], all_codes(cfg),
                  cfg["ledger"].get("dividends"), cfg["ledger"].get("dividend_pay_lag_days", 30))


def cmd_run(args) -> int:
    cfg = load_config(args.config)
    market = open_market(cfg, args.data)
    ledger = Ledger(args.ledger)
    state = ledger.load_state() or new_state(cfg, args.start or cfg["ledger"]["start_date"])
    engine = Engine(cfg, market, state, code_versions(ROOT))
    days = engine.run(pd.Timestamp(args.until) if args.until else None)
    if days:
        ledger.save(engine)
        print(f"處理 {len(days)} 個交易日：{days[0]:%Y-%m-%d} 至 {days[-1]:%Y-%m-%d}，"
              f"{len([t for t in engine.trades if t['side'] in ('buy', 'sell')])} 筆買賣")
    else:
        print(f"沒有新的交易日（最後處理到 {state['last_processed_date']}）")
    if args.check_stale:
        latest = max(market.calendar())
        today = pd.Timestamp(dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date())
        lag = business_days_between(latest, today)
        if lag > cfg["ledger"]["stale_business_days"]:
            print(f"資料最後一天是 {latest:%Y-%m-%d}，已經 {lag} 個平日沒更新", file=sys.stderr)
            return 2
    return 0


def cmd_replay(args) -> int:
    cfg = load_config(args.config)
    market = open_market(cfg, args.data)
    out = Path(args.out)
    if (out / "state.json").exists():
        print(f"{out} 已經有帳本；重播請換一個空資料夾", file=sys.stderr)
        return 1
    engine = Engine(cfg, market, new_state(cfg, args.start), code_versions(ROOT))
    days = engine.run(pd.Timestamp(args.until) if args.until else None)
    if not days:
        print("這段期間沒有資料", file=sys.stderr)
        return 1
    Ledger(out).save(engine)
    (out / "REPORT.md").write_text(build(out, f"歷史重播（{args.start} 起，參考用）"), encoding="utf-8")
    print(f"重播 {len(days)} 個交易日，結果在 {out}")
    return 0


def cmd_report(args) -> int:
    text = build(args.ledger)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="sim1", description="虛擬新鮮人模擬帳本")
    p.add_argument("--config", default=str(ROOT / "config" / "sim.toml"))
    p.add_argument("--data", help="Stock-Toolkits 的 data 資料夾（預設看設定檔）")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--ledger", default=str(ROOT / "ledger"))
    r.add_argument("--start", help="只在帳本還不存在時使用，預設看設定檔")
    r.add_argument("--until")
    r.add_argument("--check-stale", action="store_true")
    r.set_defaults(func=cmd_run)
    rp = sub.add_parser("replay")
    rp.add_argument("--start", required=True)
    rp.add_argument("--until")
    rp.add_argument("--out", required=True)
    rp.set_defaults(func=cmd_replay)
    rr = sub.add_parser("report")
    rr.add_argument("--ledger", default=str(ROOT / "ledger"))
    rr.add_argument("--out", default=str(ROOT / "reports" / "latest.md"))
    rr.set_defaults(func=cmd_report)
    args = p.parse_args(argv)
    try:
        return args.func(args)
    except SimError as e:
        print(f"錯誤：{e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
