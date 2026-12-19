"""
專案核心設定模組。

負責管理環境變數、檔案路徑（使用 pathlib）、交易稅費常數、
每日排程時間，以及管理員預設的 18 檔核心觀察池。
"""

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from dotenv import load_dotenv

# 專案根目錄與常用路徑
BASE_DIR: Path = Path(__file__).resolve().parent
ENV_PATH: Path = BASE_DIR / ".env"
USERS_DATA_PATH: Path = BASE_DIR / "users_data.json"
REPORTS_DIR: Path = BASE_DIR / "reports"
LOGS_DIR: Path = BASE_DIR / "logs"

# 載入 .env 環境變數（若存在）
load_dotenv(dotenv_path=ENV_PATH)

# Telegram Bot 與管理員設定
TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
ADMIN_TELEGRAM_ID: str = os.getenv("ADMIN_TELEGRAM_ID", "")
# 全面開放開關（True 時新用戶填寫資料後自動開通，不需管理員審核）
AUTO_APPROVE_NEW_USERS: bool = os.getenv("AUTO_APPROVE_NEW_USERS", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# 雲端保活與外部排程觸發設定（Render + cron-job.org）
HEALTH_PORT: int = int(os.getenv("PORT", "0") or "0")
CRON_SECRET: str = os.getenv("CRON_SECRET", "").strip()

# Gmail SMTP 寄信設定
GMAIL_USER: str = os.getenv("GMAIL_USER", "")
GMAIL_APP_PASSWORD: str = os.getenv("GMAIL_APP_PASSWORD", "")
SMTP_SERVER: str = "smtp.gmail.com"
SMTP_PORT: int = 465

# FinMind API 設定（選填）
FINMIND_API_TOKEN: str = os.getenv("FINMIND_API_TOKEN", "")

# 每日盤後排程設定（週一至週五 16:40）
SCHEDULE_HOUR: int = 16
SCHEDULE_MINUTE: int = 40
TIMEZONE: str = "Asia/Taipei"

# 交易成本與稅率常數
FEE_RATE: float = 0.001425
FEE_DISCOUNT: float = float(os.getenv("FEE_DISCOUNT", "0.6"))
MIN_FEE: int = 20
TAX_RATE_ETF: float = 0.001
TAX_RATE_STOCK: float = 0.003

# 管理員預設 18 檔核心觀察池
DEFAULT_ADMIN_WATCHLIST: dict[str, list[str]] = {
    "電子／科技": ["2330", "6285", "3231"],
    "金融／產險": ["2834", "2812", "2886", "2851", "2883", "2891", "2885"],
    "ETF": [
        "0050",
        "00878",
        "00919",
        "00929",
        "0056",
        "00981A",
        "00988A",
        "00903",
    ],
}

# 扁平化預設觀察清單（共 18 檔）
DEFAULT_ADMIN_SYMBOLS: list[str] = [
    symbol
    for symbols in DEFAULT_ADMIN_WATCHLIST.values()
    for symbol in symbols
]


def get_tax_rate(symbol: str) -> float:
    """依據股票代號判斷賣出證券交易稅率（00 開頭 ETF 為 0.1%，一般個股為 0.3%）。"""
    clean_symbol = symbol.strip().upper()
    if clean_symbol.startswith("00"):
        return TAX_RATE_ETF
    return TAX_RATE_STOCK


def ensure_directories() -> None:
    """確保專案所需輸出目錄存在。"""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)


def setup_rotating_logger(
    name: str,
    log_filename: str,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
) -> logging.Logger:
    """建立含日誌輪替（RotatingFileHandler）與終端機輸出之 Logger。"""
    ensure_directories()
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )
    file_handler = RotatingFileHandler(
        LOGS_DIR / log_filename,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    return logger
