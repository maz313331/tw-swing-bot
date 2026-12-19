# 雲端部署指南（TW-Swing-Bot）

為避免本機與雲端重複執行造成 Telegram 衝突或重複推播，本機 Windows 工作排程器任務已移除，請依需求選擇以下任一雲端部署方案：

---

## 方案一：雲端 VPS ＋ Docker Compose（最推薦，資料完全同步）

適用平台：GCP（e2-micro）、AWS EC2、Oracle Cloud Free Tier、Linode、DigitalOcean、Zeabur / Railway（容器模式）。

### 優點
- `bot_server.py`（24hr 互動）與 `daily_scheduler.py`（週一至週五 16:40）共用同一份 `users_data.json`、`reports/` 快取與 `logs/`，**不會有不同步問題**。
- 已內建 `TZ=Asia/Taipei`，確保排程準時於台灣時間 16:40 執行。

### 部署步驟
1. 將專案上傳至雲端主機（排除 `.venv/`、`logs/`、`reports/`），並於主機專案根目錄準備好 `.env` 與 `users_data.json`。
2. 啟動雙服務（背景常駐且異常自動重啟）：
   ```bash
   docker compose up -d --build
   ```
3. 查看運行狀態與日誌：
   ```bash
   docker compose ps
   docker compose logs -f bot
   docker compose logs -f scheduler
   ```
4. 更新程式碼後重新部署：
   ```bash
   docker compose up -d --build
   ```

---

## 方案二：GitHub Actions（免費雲端定時排程）＋ PaaS 託管 Bot

適合不想維護 VPS 主機的情境：
- **每日 16:40 排程**：使用 [`.github/workflows/daily_schedule.yml`](../.github/workflows/daily_schedule.yml)（已設定 `cron: "40 8 * * 1-5"`，即台灣時間週一至週五 16:40，並支援手動觸發）。
- **24hr Bot**：將專案連結至 **Railway**、**Zeabur** 或 **Render**，使用根目錄的 [`Dockerfile`](../Dockerfile) 直接部署即可。

### 設定 GitHub Secrets（若使用 GitHub Actions 排程）
至 GitHub Repository 的 **Settings → Secrets and variables → Actions** 新增以下 Secrets：
- `TELEGRAM_BOT_TOKEN`
- `ADMIN_TELEGRAM_ID`
- `GMAIL_USER`
- `GMAIL_APP_PASSWORD`
- `FINMIND_API_TOKEN`（選填）
- `AUTO_APPROVE_NEW_USERS`（選填，預設 `true`）

> [!IMPORTANT]
> 若將專案推送到 GitHub，請務必使用 **Private Repository（私人儲存庫）**，且絕對不要將 `.env` 提交至版控！
> 另外，若 Bot 與 GitHub Actions 分開在不同平台執行，兩邊的 `users_data.json` 不會即時同步（GitHub Actions 僅會使用 Repo 內的 `users_data.json`）。若需多用戶清單即時同步，建議優先採用 **方案一（單一雲端 VPS + Docker Compose）**。
