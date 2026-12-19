# tw-swing-bot 開發進度表（SETUP.md）

> 最後更新：2026-12-05 09:32

---

## 專案定位

雲端全自動盤後運算 ＋ 人工隔日下單（半自動）台股雙引擎波段機器人。
- 排程：週一至週五 **16:40** 自動執行
- 資料基準：全面採用**還原股價（Adjusted Close）**
- 推播：Telegram 精簡行動通知 ＋ Gmail 完整 Excel 日報表

---

## 系統架構

```
tw-swing-bot/
├── .antigravity/
│   └── rules.md              # 專案開發語言與程式碼規範
├── .env                      # 環境變數（金鑰，不納入版控）
├── .env.example              # 環境變數範本
├── .gitignore
├── requirements.txt          # Python 套件清單
├── config.py                 # 設定中心（路徑、稅率、觀察池）
├── user_store.py             # 多用戶資料與權限隔離管理
├── strategy_core.py          # 核心策略運算與回測引擎
├── market_scanner.py         # 全市場多模式漏斗海選模組
├── bot_server.py             # Telegram 互動機器人（24hr 常駐）
├── daily_scheduler.py        # 每日 16:40 排程與雙軌推播
├── users_data.json           # 多用戶資料儲存
├── reports/                  # 每日 Excel 報表輸出目錄
└── tests/
    └── test_strategy_and_store.py  # 單元測試（6 項，全數通過）
```

---

## 開發進度

### ✅ 已完成

#### 環境建置
- [x] Python 3.15.2 虛擬環境（`.venv`）
- [x] 套件安裝（`pandas`, `numpy`, `yfinance`, `python-telegram-bot`, `APScheduler`, `openpyxl`, `requests`, `python-dotenv`, `pytest`）
- [x] `.env` 設定檔（Telegram Bot Token、管理員 ID、Gmail SMTP 帳密）
- [x] Windows 中文路徑 SSL 憑證問題修正（`curl_cffi` CA Bundle 自動偵測）

#### 核心策略引擎（`strategy_core.py`）
- [x] 還原股價抓取（`yfinance`，含重試與 `Ticker.history` 備援）
- [x] 技術指標計算：5/10 日 RSI、MACD(12,26,9)、9 日 KD、5/10/20/60 日均線、14 日 ATR
- [x] 動態硬停損：進場價 − 2×ATR，天花板 −8%
- [x] 大盤水位紅綠燈（`^TWII`，含備援）：🟢綠燈 / 🟡黃燈 / 🔴紅燈
- [x] **引擎 A** 點火訊號：5RSI 黃金交叉 10RSI ＋ MACD 轉強 ＋ 量 > 5日均量
- [x] **引擎 B** 底部反轉訊號：9KD < 20 爆量 2 倍 ＋ 千張大戶連 4 週增 ＋ 連 2 日站上 5日線
- [x] 移動停利：跌破 10日線減碼一半、跌破 20日線全出
- [x] 3/6 個月歷史回測（含交易稅費、隔日開盤防呆、加碼邏輯）
- [x] 全市場股名簡稱查詢（`fetch_stock_name_map` / `get_stock_name`）：整合 TWSE `STOCK_DAY_ALL`、`BWIBBU_ALL` 與 TPEX OpenAPI，含 15 分鐘快取與常用／ETF 備援對照表
- [x] 均線位階與分層訊號（`_classify_ma_position_and_status`）：
  - 區分「🚨 剛跌破20日線（轉折當日）」vs「🟡 月線下反彈」vs「⏸️ 月線下弱勢／ETF 整理」，避免每日誤觸出清雜訊
  - 新增 `ma_position` 均線位階欄位（站上月線與季線／季線上回檔／季線下反彈／月線與季線下整理）
- [x] 15 分鐘記憶體快取（OHLCV、集保資料、本益比、法人資料、股名對照）

#### 集保大戶資料（`strategy_core.py`）
- [x] **主要來源**：神秘金字塔（`norway.twsthr.info`）免費抓取歷史週資料
  - 解析千張大戶（`>1000張`）持股比例 `percent`
  - 解析 10 張以下散戶（`<1張`、`1~5`、`5~10`）合計持股比例 `retail_pct`
- [x] **備援來源**：FinMind API（需付費帳號；`FINMIND_API_TOKEN` 有設定才啟用）
- [x] 千張大戶連 4 週遞增判斷（`is_major_holders_increasing_4w`）
- [x] 籌碼吸籌判斷（大戶連增 ＋ 散戶連減，`is_chip_accumulation`）

#### 估值與法人資料（`strategy_core.py`）
- [x] 全市場上市本益比／殖利率／股價淨值比（TWSE `BWIBBU_ALL` OpenAPI）
- [x] 全市場上櫃本益比／殖利率（TPEX `tpex_mainboard_peratio_analysis` OpenAPI）
- [x] 全市場上市三大法人買賣超（TWSE `T86` 即時資料，換算為張）

#### 多用戶管理（`user_store.py`）
- [x] 新人 `pending` 狀態鎖定指令
- [x] 管理員 Telegram 一鍵審核（InlineKeyboard 開通／拒絕按鈕）
- [x] 開通後完全靜音隔離（對方操作不干擾管理員）
- [x] 每位用戶獨立股票清單、Email 設定

#### 全市場海選（`market_scanner.py`）
- [x] 四種模式（`/scan` 按鈕選單）：
  | 按鈕 | 說明 |
  |------|------|
  | 🔥 策略 B｜底部爆量反轉 | 9KD<20 爆量2倍 ＋ 千張大戶連4週增 ＋ 連2日站上5日線 |
  | 📈 策略 A｜強勢順勢起漲 | 站上20日線 ＋ RSI黃金交叉 ＋ MACD轉強 ＋ 量>均量 |
  | 💎 籌碼吸籌｜大戶增散戶減 | 站上20日線且月線上彎 ＋ 大戶增加且散戶同步減少 |
  | 🛡️ 紅燈防禦｜高殖利率低PE | PE ≤ 15 ＋ 殖利率 ≥ 4.5% ＋ 守在60日季線之上 |
- [x] 每檔結果附上分析師 4 項體檢標籤：
  - 位階（季線上／季線下）
  - 乖離警示（5日乖離 > 5% 或 20日乖離 > 12% 顯示 ⚠️）
  - 估值（本益比 PE、殖利率 %）
  - 法人動向（最新一日三大法人淨買賣超張數）
- [x] 策略 B 區分「🟢 買進區」與「🟡 觀察區」
- [x] 策略 B 標的附上爆量日期參考
- [x] 防呆設計：上市帶 `.TW` / 上櫃帶 `.TWO` 後綴，避免錯誤重試

#### Telegram 機器人（`bot_server.py`）
- [x] `/start`：未開通用戶引導填寫資料；已開通顯示完整指令指南與 2×2 互動快捷按鈕（`今日盤後行動快報`、`全市場 4 模式海選`、`我的觀察清單`、`策略與燈號說明`）
- [x] `/report` 與快報按鈕：即時產生【台股盤後行動快報】（含大盤紅綠燈、個人清單觸發訊號、策略 B/A 海選精選），並複用當日快取加速回應
- [x] 新人填資料後，僅管理員收到審核卡片（其他用戶完全靜音）
- [x] `/add` / `/del` / `/list`：個人清單管理（`/list` 同步顯示股票簡稱）
- [x] `/email`：設定每日 Excel 收件信箱
- [x] `/scan`：顯示 4 種海選模式按鈕選單（含返回主選單），點選後 `⏳ 抓取中...` → 完成更新為報告並保留切換按鈕
- [x] `/test 代號`：回測按鈕選單；`/test 代號 月數 策略`：直接執行
  - 顯示流程：`⏳ 抓取中...` → 完整報告 → 保留 4 顆切換按鈕
  - 報告含：當前策略四項核心規則說明（進場點火、開盤防呆、動態停損、移動停利）
  - 無交易時附上「近 N 個月未出現符合條件買點」說明

#### 每日排程與雙軌推播（`daily_scheduler.py`）
- [x] 週一至週五 16:40 自動執行（`APScheduler` CronTrigger，Asia/Taipei）
- [x] 支援 `--now` 參數立即執行（測試用）
- [x] 個人清單啟用 `include_tdcc=True` 千張大戶連 4 週增檢查
- [x] Telegram 精簡行動通知：個人清單觸發訊號（含股名與轉折／買點）＋ 全市場 4 模式海選（策略 B、策略 A、籌碼吸籌、紅燈防禦）
- [x] Gmail 完整每日 6 分頁 Excel 日報表：
  1. `個人清單日報`：獨立 `日期` 列、`代號｜股名｜防守燈號｜策略A｜策略B` 前置排版，使用實心圓 `●` ＋儲存格綠／黃／紅底色燈號（完全相容 Windows Excel）
  2. `策略與燈號說明`：大盤紅綠燈、防守燈號、策略 A/B 完整規則與指標白話說明
  3. `海選_策略A強勢起漲`（含股名、乖離警示黃底與分析師體檢標籤）
  4. `海選_策略B底部反轉`（含股名、買進區綠底／觀察區黃底與體檢標籤）
  5. `海選_籌碼吸籌`（大戶增散戶減且站上月線上彎）
  6. `海選_紅燈防禦`（高殖利率低本益比守季線）
- [x] **策略 A / B 回測引擎（`run_backtest`）優化**：對齊策略 A 月線濾網、大盤紅綠燈過濾（紅燈不開新倉、黃燈不加碼）、三段式加減碼邏輯，以及高價股金額不足 1 張時自動改採零股模擬
- [x] 實測雙軌推播成功（Telegram 收到 ✅、Gmail 收到 Excel 附件 ✅）

#### 測試
- [x] `pytest -v`：14 項單元測試全數通過
  - 證交稅率與預設 18 檔觀察池驗證
  - 多用戶隔離（pending → approved → 操作清單）
  - 技術指標計算與 2 倍 ATR 停損 −8% 天花板
  - 千張大戶連 4 週遞增判斷
  - 籌碼吸籌（大戶增 ＋ 散戶減）判斷
  - 全市場／備援股名對照查詢驗證
  - 剛跌破 20 日線 vs 月線下反彈／弱勢整理（個股與 ETF 區隔）分層邏輯驗證
  - Excel 日報表產出（含燈號底色、日期置頂、策略 A/B/籌碼吸籌/紅燈防禦 6 分頁結構）
  - `/start` 歡迎選單文字、4 顆快捷按鈕與策略說明驗證
  - Telegram 快報整合籌碼吸籌與紅燈防禦輸出驗證
  - 回測引擎高價股零股備援、大盤紅燈過濾與策略 A 月線濾網驗證
  - 全面開放自動開通與用戶 `/prefs` 偏好設定（2 分頁 vs 6 分頁、Email 開關）驗證
  - 管理員 `/admin` 控制面板（不含待審核開通作業）驗證

- [x] 每日共用 JSON 快取（`reports/scan_cache_{mode}_{YYYYMMDD}.json`）：
  - 同天第二次呼叫直接讀快取，秒回並顯示 `⚡ 快取結果`
  - 快取損毀自動 fallback 重算；寫入失敗不影響結果回傳
- [x] `scan_callback` 傳遞 `from_cache` 至格式化函式

---

## ⏳ 待討論 / 待實作

### 🟡 已規劃，待實作
- [x] 管理員 `/admin` 指令（查看全用戶清單、立即執行盤後運算、清除今日海選快取；待審核用戶處理保留暫不實作，目前全面開放）
- [x] 多用戶 Email 日報表個人化（`/prefs` 切換每日寄信開關與完整 6 分頁 / 精簡 2 分頁）
- [x] 生產環境部署（已改採雲端部署：`Dockerfile`、`docker-compose.yml`、`.github/workflows/daily_schedule.yml` 與 `deploy/CLOUD_DEPLOY.md`，本機 Windows 排程已移除）
- [ ] 待審核用戶重新發送或快速處理開通（保留，待未來關閉全面開放後視需求啟用）

---

## 啟動指令

```powershell
# 啟動 24 小時 Telegram Bot
.\.venv\Scripts\python.exe bot_server.py

# 立即執行一次盤後分析與雙軌推播
.\.venv\Scripts\python.exe daily_scheduler.py --now

# 啟動每日 16:40 自動排程
.\.venv\Scripts\python.exe daily_scheduler.py

# 執行單元測試
.\.venv\Scripts\python.exe -m pytest -v

# 雲端 Docker Compose 一鍵啟動（24hr Bot ＋ 每日 16:40 排程）
docker compose up -d --build
```

---

## 資料來源

| 資料類型 | 來源 | 說明 |
|---------|------|------|
| 還原股價 K 線 | Yahoo Finance (`yfinance`) | 含重試與備援機制 |
| 集保千張大戶歷史 | 神秘金字塔 (`norway.twsthr.info`) | 免費，含散戶比例 |
| 集保資料備援 | FinMind API | 需付費帳號 |
| 全市場上市本益比／殖利率 | TWSE OpenAPI `BWIBBU_ALL` | 免費 |
| 全市場上櫃本益比／殖利率 | TPEX OpenAPI | 免費 |
| 三大法人買賣超 | TWSE `T86` | 免費 |
| 上市當日成交量 | TWSE OpenAPI `STOCK_DAY_ALL` | 免費 |
| 上櫃當日成交量 | TPEX OpenAPI | 免費 |
