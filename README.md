# Stock-Sim1：虛擬社會新鮮人的模擬帳本

一位虛擬的社會新鮮人「小陳」照 [Stock-Brainstorming](https://github.com/asainupercy-cloud/Stock-Brainstorming) 的訊號投資，這個 repo 是他的狀態機，每天記下假想資產，用來驗證那套程式碼。

> 只記假想資產，不動真錢、不下單，也不是投資建議。

最新月報：[reports/latest.md](reports/latest.md)

## 小陳的設定（[config/sim.toml](config/sim.toml)）

月薪約 3.5 萬，緊急預備金 6 萬另外存、不投資。一開始有 9 萬元可投資，每月 6 日（遇休市就是下一個交易日）再投入 6,000 元。

| 路線 | 起始 | 每月 | 規則 |
|---|---:|---:|---|
| A 長期 | 70,000 | 5,000 | 只買 0050 零股，定期定額，不看訊號，配息再投入 |
| B 操作型 | 20,000 | 1,000 | 0050、2330 各占 B 的一半額度，依平權投票的目標比例調整；差距超過 B 淨值 10% 且至少 1,000 元才下單；淨值跌破累計投入的 70% 就停止操作並出清，之後每月的錢改投入 A |
| B 對照組一 | 20,000 | 1,000 | 和 B 一樣的錢、風控、成本與停損，但永遠中立、不擇時。B 贏過它才代表擇時有用 |
| B 對照組二 | 20,000 | 1,000 | B 的同一筆錢、同一時間，全部定期定額買 0050，看整體值不值得 |

成本：手續費 0.1425% 打 6 折、零股最低 1 元；賣出證交稅股票 0.3%、ETF 0.1%；零股滑價 0.2%。
三大法人與月營收先只記錄，不拿來下單，累積 12 個月以上的資料後再回測決定。

## 驗證方式

- **正式帳**：`ledger/`，從 2026-12-24 收盤開始逐日記錄。規則在這之前凍結，只有這本算數。
- **歷史重播**：`replay/`，用同一套引擎重播歷史，只當參考，因為規則是看過歷史之後才定的。
- **怎麼算成功**：B 扣掉所有成本後要贏過對照組一，才算擇時有用；還要贏過對照組二，才值得這樣操作。月報每月更新，但至少滿 24 個月才下結論，而且要用 Stock-Brainstorming 的區塊重抽信賴區間判斷，區間不能包含 0。
- 每筆決策都記下兩個 repo 的 commit，看得出哪一版程式下了哪筆單。改規則或升級程式就另開一本帳重新起算。

## 每天怎麼更新

GitHub Actions（[.github/workflows/daily.yml](.github/workflows/daily.yml)）在平日台北時間 19:00 執行，晚於 [Stock-Toolkits](https://github.com/asainupercy-cloud/Stock-Toolkits) 17:30 的資料更新：

1. 讀 Stock-Toolkits 的 `data/prices/<代號>.csv`（證交所原始價格）。
2. 對每個還沒處理過的交易日：登記除息、用開盤價成交前一天的掛單（先賣後買）、發薪日入帳、收盤後決定明天的掛單、用收盤價算淨值。
3. 有變更才 commit `ledger/` 和 `reports/`。

處理過的日期不會再處理，同一天重跑不會重複交易；整段算完才一次寫入，出錯就什麼都不寫。資料超過 3 個平日沒更新，排程會標成失敗，GitHub 會寄信通知。

## 檔案

| 檔案 | 內容 |
|---|---|
| `ledger/state.json` | 各路線現金、持股、累計投入、狀態、未成交掛單、應收股利、程式版本 |
| `ledger/trades.csv` | 每筆入帳、買賣、股利、轉帳（`trade_id` 不可重複） |
| `ledger/nav.csv` | 每天各路線的淨值 |
| `ledger/decisions.jsonl` | B 每天的決策：各分析師分數、目標比例、動作與理由 |
| `config/dividends.csv` | 補充或覆蓋的現金股利表（代號、除息日、每股股利、發放日） |
| `replay/` | 歷史重播結果與四種合議的比較（參考用） |

## 指令

```bash
pip install -r requirements.txt
git clone https://github.com/asainupercy-cloud/Stock-Toolkits toolkits
python -m sim1 run                                   # 處理正式帳到最新資料
python -m sim1 replay --start 2016-01-04 --out replay/2016   # 歷史重播
python -m sim1 report                                # 產生 reports/latest.md
pytest
```

## 目前的限制

- 股利與分割來自 Stock-Toolkits 的 `data/dividends`、`data/splits`；資料沒有發放日，假設除息後 30 天入帳。`config/dividends.csv` 可補充或覆蓋。
- 零股以一般盤開盤價加 0.2% 滑價近似成交，實際的盤中零股價格可能不同。
- B 停止操作後，之後每月的 1,000 元改投入 A，但仍記在 B 的「累計投入」裡；出清後的現金留在 B。
