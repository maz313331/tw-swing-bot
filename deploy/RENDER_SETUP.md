# Render ＋ cron-job.org 部署教學（完全免綁卡・24hr 互動・16:40 準時）

本指南針對**第一次使用 Render 與 cron-job.org** 撰寫，只需照步驟設定一次即可上線運作。

---

## 第一步：將程式碼推送到 GitHub（私人 Repo）

1. 在 GitHub 建立一個 **Private Repository（私人儲存庫）**，例如 `tw-swing-bot`。
2. 確認專案中的 `.env` 與 `logs/`、`reports/` 已被 `.gitignore` 排除（**絕不可將 `.env` 推送至 GitHub**）。
3. 將程式碼推送到該 Private Repo 的 `main` 分支。

---

## 第二步：在 Render 建立免費 Web Service（免綁卡）

1. 前往 [Render](https://render.com/)，直接用 **GitHub 帳號登入**。
2. 點選右上角 **New +** → **Web Service**（或 **Blueprint**，會自動讀取根目錄的 [`render.yaml`](../render.yaml)）。
3. 選擇您的 `tw-swing-bot` 私人 Repo，基本設定如下：
   - **Runtime**：`Docker`（會自動使用專案的 [`Dockerfile`](../Dockerfile)）
   - **Instance Type**：`Free`
   - **Region**：`Singapore`（連線台股資料較快）
   - **Health Check Path**：`/health`
4. 在 **Environment Variables** 填入以下環境變數（值從您本機的 `.env` 複製）：
   - `TZ` = `Asia/Taipei`
   - `AUTO_APPROVE_NEW_USERS` = `true`
   - `TELEGRAM_BOT_TOKEN` = `（您的 Bot Token）`
   - `ADMIN_TELEGRAM_ID` = `（您的 Telegram ID）`
   - `GMAIL_USER` = `（您的 Gmail）`
   - `GMAIL_APP_PASSWORD` = `（您的 Gmail 應用程式密碼）`
   - `CRON_SECRET` = `（自訂一組長密碼，例如 32 位英數亂碼，下一步 cron-job.org 會用到）`
   - `FINMIND_API_TOKEN` = `（選填，沒有可留空）`
5. 點選 **Create Web Service**，等待約 2～3 分鐘建置完成。
6. 建置成功後，頁面左上角會顯示您的專屬網址，例如：
   `https://tw-swing-bot-xxxx.onrender.com`
7. 用瀏覽器打開 `https://tw-swing-bot-xxxx.onrender.com/health`，看到以下 JSON 就代表成功了：
   ```json
   {"status": "ok", "service": "tw-swing-bot", "daily_running": false}
   ```

---

## 第三步：在 cron-job.org 設定兩個免費任務（免綁卡）

前往 [cron-job.org](https://cron-job.org/) 免費註冊登入，建立以下 **2 個 Cronjob**：

### 任務 1：24 小時保活（防止 Render 15 分鐘休眠）
- **Title**：`TW-Swing-Bot 保活`
- **URL**：`https://您的Render網址/health`
- **Schedule**：選擇 **Every 10 minutes**（每 10 分鐘執行一次）
- **Request Method**：`GET`

### 任務 2：每日 16:40 準時盤後運算與雙軌推播
- **Title**：`TW-Swing-Bot 每日 16:40 排程`
- **URL**：`https://您的Render網址/run-daily?token=您在Render設定的CRON_SECRET`
- **Schedule**：
  - Timezone 選擇 **`Asia/Taipei`**
  - Days 勾選 **週一至週五（Mon–Fri）**
  - Time 選擇 **16:40**
- **Request Method**：`POST`（或 `GET` 皆支援）
- 儲存後，可點選 **Test run** 測試觸發：會立即收到 HTTP **202** `{"status": "started"}`，約 3 分鐘後 Telegram 與 Gmail 就會收到報表！

---

## 備案：GitHub Actions ＋ Cloudflare Workers

若未來 Render 免費方案 policy 調整，專案已備妥完整備案於：
- Workflow：[`.github/workflows/daily_schedule.yml`](../.github/workflows/daily_schedule.yml)
- Cloudflare Worker：[`deploy/cloudflare-worker/worker.js`](cloudflare-worker/worker.js)
- Worker 設定：[`deploy/cloudflare-worker/wrangler.toml`](cloudflare-worker/wrangler.toml)

切換步驟：
1. 在 GitHub Repo 的 **Settings → Secrets and variables → Actions** 填入 `TELEGRAM_BOT_TOKEN`、`ADMIN_TELEGRAM_ID`、`GMAIL_USER`、`GMAIL_APP_PASSWORD`、`FINMIND_API_TOKEN`。
2. 在 Cloudflare Workers 部署 `worker.js`（可用 `npx wrangler deploy`），並設定 Secrets：`GITHUB_TOKEN`（具 `actions:write` 權限）、`GITHUB_OWNER`、`GITHUB_REPO`。
3. Cloudflare Cron 會在週一至週五台灣時間 **16:40** 準時觸發 GitHub Actions，不會有 GitHub 排程延遲問題。
