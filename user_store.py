"""
多用戶資料與權限隔離管理模組。

負責讀取與更新 users_data.json，管理用戶審核狀態（pending / approved / rejected）、
個人股票觀察清單與 Email 設定，確保多用戶資料彼此隔離。
"""

import json
import threading
from typing import Any

import config

_DATA_LOCK = threading.Lock()


def _load_data() -> dict[str, Any]:
    """讀取 users_data.json 內容，若檔案不存在則回傳預設結構。"""
    if not config.USERS_DATA_PATH.exists():
        return {"users": {}}
    with config.USERS_DATA_PATH.open("r", encoding="utf-8") as file:
        data = json.load(file)
    if "users" not in data or not isinstance(data["users"], dict):
        data["users"] = {}
    return data


def _save_data(data: dict[str, Any]) -> None:
    """將用戶資料安全寫入 users_data.json。"""
    with config.USERS_DATA_PATH.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)


def ensure_admin_user() -> None:
    """確保管理員帳號存在於 users_data.json 並預載預設 18 檔觀察池。"""
    admin_id = config.ADMIN_TELEGRAM_ID.strip()
    if not admin_id:
        return

    with _DATA_LOCK:
        data = _load_data()
        users = data["users"]
        if admin_id not in users:
            users[admin_id] = {
                "status": "approved",
                "role": "admin",
                "name": "管理員",
                "nickname": "Admin",
                "email": config.GMAIL_USER,
                "watchlist": list(config.DEFAULT_ADMIN_SYMBOLS),
            }
            _save_data(data)


def get_user(chat_id: str) -> dict[str, Any] | None:
    """依 Telegram Chat ID 取得用戶資料。"""
    with _DATA_LOCK:
        data = _load_data()
        return data["users"].get(str(chat_id))


def is_approved(chat_id: str) -> bool:
    """檢查指定用戶是否已通過管理員審核開通。"""
    user = get_user(chat_id)
    return bool(user and user.get("status") == "approved")


def register_pending_user(
    chat_id: str,
    name: str,
    nickname: str,
    email: str,
    auto_approve: bool = False,
) -> dict[str, Any]:
    """建立或更新用戶資料（支援待審核 pending 或直接開通 approved）。"""
    key = str(chat_id)
    with _DATA_LOCK:
        data = _load_data()
        existing = data["users"].get(key, {})
        user_record: dict[str, Any] = {
            "status": "approved" if auto_approve else "pending",
            "role": "user",
            "name": name.strip(),
            "nickname": nickname.strip(),
            "email": email.strip(),
            "watchlist": existing.get("watchlist", []),
            "preferences": existing.get(
                "preferences",
                {"send_email": True, "include_scan_sheets": True},
            ),
        }
        data["users"][key] = user_record
        _save_data(data)
        return user_record


def set_user_status(chat_id: str, status: str) -> dict[str, Any] | None:
    """更新用戶審核狀態（approved 或 rejected）。"""
    key = str(chat_id)
    with _DATA_LOCK:
        data = _load_data()
        user = data["users"].get(key)
        if not user:
            return None
        user["status"] = status
        _save_data(data)
        return user


def add_symbol(chat_id: str, symbol: str) -> tuple[bool, str]:
    """將股票代號加入指定用戶的個人觀察清單。"""
    key = str(chat_id)
    clean_symbol = symbol.strip().upper()
    if not clean_symbol:
        return False, "股票代號不可為空。"

    with _DATA_LOCK:
        data = _load_data()
        user = data["users"].get(key)
        if not user or user.get("status") != "approved":
            return False, "帳號尚未開通，無法操作股票清單。"
        watchlist: list[str] = user.setdefault("watchlist", [])
        if clean_symbol in watchlist:
            return False, f"{clean_symbol} 已在您的觀察清單中。"
        watchlist.append(clean_symbol)
        _save_data(data)
        return True, f"已將 {clean_symbol} 加入您的個人觀察清單。"


def remove_symbol(chat_id: str, symbol: str) -> tuple[bool, str]:
    """從指定用戶的個人觀察清單移除股票代號。"""
    key = str(chat_id)
    clean_symbol = symbol.strip().upper()
    with _DATA_LOCK:
        data = _load_data()
        user = data["users"].get(key)
        if not user or user.get("status") != "approved":
            return False, "帳號尚未開通，無法操作股票清單。"
        watchlist: list[str] = user.setdefault("watchlist", [])
        if clean_symbol not in watchlist:
            return False, f"您的清單中找不到 {clean_symbol}。"
        watchlist.remove(clean_symbol)
        _save_data(data)
        return True, f"已將 {clean_symbol} 從您的觀察清單移除。"


def list_symbols(chat_id: str) -> list[str]:
    """取得指定用戶的個人觀察清單。"""
    user = get_user(chat_id)
    if not user:
        return []
    return list(user.get("watchlist", []))


def set_email(chat_id: str, email: str) -> tuple[bool, str]:
    """更新指定用戶接收每日 Excel 報表的 Email。"""
    key = str(chat_id)
    clean_email = email.strip()
    if "@" not in clean_email or "." not in clean_email:
        return False, "Email 格式不正確，請重新確認。"

    with _DATA_LOCK:
        data = _load_data()
        user = data["users"].get(key)
        if not user or user.get("status") != "approved":
            return False, "帳號尚未開通，無法設定 Email。"
        user["email"] = clean_email
        _save_data(data)
        return True, f"已更新日報表接收信箱為：{clean_email}"


def get_all_users() -> dict[str, dict[str, Any]]:
    """取得所有已註冊用戶資料（含 pending / approved / rejected）。"""
    with _DATA_LOCK:
        data = _load_data()
        return dict(data["users"])


def get_user_preferences(chat_id: str) -> dict[str, bool]:
    """取得指定用戶的日報表與通知個人化偏好。"""
    user = get_user(chat_id) or {}
    prefs = user.get("preferences") or {}
    return {
        "send_email": bool(prefs.get("send_email", True)),
        "include_scan_sheets": bool(prefs.get("include_scan_sheets", True)),
    }


def set_user_preferences(
    chat_id: str,
    send_email: bool | None = None,
    include_scan_sheets: bool | None = None,
) -> tuple[bool, dict[str, bool]]:
    """更新指定用戶的日報表個人化偏好。"""
    key = str(chat_id)
    with _DATA_LOCK:
        data = _load_data()
        user = data["users"].get(key)
        if not user or user.get("status") != "approved":
            return False, {"send_email": True, "include_scan_sheets": True}
        prefs = user.setdefault(
            "preferences",
            {"send_email": True, "include_scan_sheets": True},
        )
        if send_email is not None:
            prefs["send_email"] = bool(send_email)
        if include_scan_sheets is not None:
            prefs["include_scan_sheets"] = bool(include_scan_sheets)
        _save_data(data)
        return True, {
            "send_email": bool(prefs.get("send_email", True)),
            "include_scan_sheets": bool(prefs.get("include_scan_sheets", True)),
        }


def get_all_approved_users() -> dict[str, dict[str, Any]]:
    """取得所有已開通（approved）用戶資料。"""
    with _DATA_LOCK:
        data = _load_data()
        return {
            cid: info
            for cid, info in data["users"].items()
            if info.get("status") == "approved"
        }
