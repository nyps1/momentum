# 台股強勢股動能策略篩選與出場監控系統（Momentum Screener）

完整實作 [docs/strong_stock_momentum_strategy.md](docs/strong_stock_momentum_strategy.md) 的台股強勢股動能策略（策略一、策略二、策略三與雙時段出場監控），並依據 [docs/twse_2027_trading_days.md](docs/twse_2027_trading_days.md)（2027 年共 242 個官方開盤日）於交易日自動執行。

## 核心架構與每日雙時段流程

- **盤中 `12:30`（`--session intraday_1230`）**
  - 先檢核是否為 TWSE 開盤日（休市日零 API 呼叫直接略過）。
  - 透過永豐 **Shioaji API（`simulation=True`，唯讀行情）** 查詢持股現價、盤中最低價與 `api.punish()` 處置股，判定 `-15%` 硬停損與「12:30 破 10 日線（無紅黑 K 限制）」。
  - 寫入本地 SQLite（`intraday_1230_checks`）→ 備份同步 `market_cache.sqlite` 至 Google Drive → 更新線上 Google Sheets `持股出場檢查` 與 `歷史篩選紀錄`（不產出 `.xlsx`）。
- **盤後 `21:00`（`--session postmarket_2100`）**
  - 更新當日全上市普通股與上市台股 ETF 日 K、加權指數日 K 與處置股清單（TWSE 官方端點 + Shioaji 驗證；若 12:30 未執行則以 Shioaji 1 分 K 自動回補 12:30 價位）。
  - 計算策略一／策略二／策略三大盤多均線收腳解鎖狀態機、RS 動能選股（條件 A / B）與完整持股出場判定（含處置股豁免與持倉滿 2 個交易日檢核）。
  - 產出當日唯一一份 `.xlsx` 報表（`momentum_screener_YYYYMMDD.xlsx`，含 7 張工作表），依月份自動歸檔至 Google Drive `策略數據/{M}月/`（同日重跑原地更新不留重複檔），並同步更新 Google Sheets（不覆寫 `持股清單`）與 `market_cache.sqlite`。

## 安裝與使用

```bash
pip install -e ".[dev]"
```

### 常用指令

```bash
# 檢查環境、Shioaji 配額、SQLite 與 Google Drive/Sheets 狀態
momentum-screener status

# 首次或補齊歷史資料（近 270 交易日全市場日 K + 66 個月加權指數）
momentum-screener backfill

# 自 Google Drive 還原最新 SQLite 快取
momentum-screener restore-db

# 盤中 12:30 出場檢查
momentum-screener run --session intraday_1230

# 盤後 21:00 全市場選股、出場總檢與月度 Excel 歸檔
momentum-screener run --session postmarket_2100
```

## 設定與資安說明

- 策略與快取保留參數位於 `config/strategy.yaml`（`stock_daily` 滾動保留 400 個交易日，`taiex_daily` 完整保留確保 `1200MA` 連貫）。
- Google Drive 月份資料夾對照表位於 `config/drive_folders.json`。
- Shioaji 金鑰可透過環境變數（`SJ_API_KEY` / `SJ_SEC_KEY`）、本機 `.env` 或由系統自動自 Google Drive 下載至 `.secrets/APIKEY.txt`（權限 `0600`）；所有金鑰、資料庫、暫存檔與輸出報表均已列於 `.gitignore`，不會提交至版本庫。

## 執行測試

```bash
pytest -v tests/
```
