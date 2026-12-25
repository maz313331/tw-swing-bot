"""
Telegram 互動機器人伺服器模組（24 小時運行）。

支援功能：
1. 新人註冊（pending）與管理員一鍵審核（InlineKeyboard），開通後完全靜音隔離。
2. 個人觀察清單管理：/add、/del、/list、/email。
3. 手動觸發全市場海選：/scan。
4. 單股歷史回測：/test 代號 月數 策略，或透過互動按鈕選擇 3/6 個月與策略 A/B。
"""

import asyncio
import hmac
import json
import logging
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import daily_scheduler
import market_scanner
import strategy_core
import user_store

logger = config.setup_rotating_logger(__name__, "bot_server.log")


async def _ensure_approved_or_reply(update: Update) -> bool:
    """檢查用戶是否已開通；未開通則回覆引導訊息並鎖定操作。"""
    if not update.effective_chat or not update.message:
        return False
    chat_id = str(update.effective_chat.id)
    user = user_store.get_user(chat_id)

    if user and user.get("status") == "approved":
        return True
    if user and user.get("status") == "pending":
        await update.message.reply_text(
            "您的帳號目前正在等待管理員審核開通，審核通過後即可使用所有指令。"
        )
        return False
    if user and user.get("status") == "rejected":
        await update.message.reply_text("很抱歉，您的開通申請未獲核准。")
        return False

    await update.message.reply_text(
        "歡迎使用台股雙引擎波段機器人！\n"
        "請先輸入您的基本資料以申請開通（格式：`姓名 / 稱呼 / 聯絡 Email`）：\n"
        "範例：`王小明 / 小明 / ming@gmail.com`"
    )
    return False


def _build_start_text(user: dict[str, Any]) -> str:
    """組合已開通用戶之新版 /start 歡迎說明文字。"""
    nickname = user.get("nickname", "")
    watchlist = user.get("watchlist", [])
    email = user.get("email") or "尚未設定"
    return (
        f"👋 您好 {nickname}，歡迎使用台股雙引擎波段機器人！\n"
        f"📌 目前設定：觀察清單 {len(watchlist)} 檔｜日報信箱：{email}\n"
        "⏰ 週一至週五 16:40 自動推送【行動快報 ＋ Excel 完整日報】\n\n"
        "【常用指令說明】\n"
        "• /report — 即時查看今日【台股盤後行動快報】\n"
        "• /scan — 全市場 4 模式海選（策略B / 策略A / 籌碼吸籌 / 紅燈防禦）\n"
        "• /list — 查看個人觀察清單與目前收件信箱\n"
        "• /add 代號 ｜ /del 代號 — 新增或移除觀察股票（例：/add 2330）\n"
        "• /email 信箱 — 設定每日 Excel 報表收件信箱\n"
        "• /prefs — 個人化日報表偏好（Email 開關／含海選分頁）\n"
        "• /test 代號 — 單股 3 / 6 個月策略 A / B 回測（例：/test 2330）\n\n"
        "👇 可直接點擊下方按鈕快速操作："
    )


def _build_start_keyboard() -> InlineKeyboardMarkup:
    """建立 /start 主選單互動按鈕（2x2 快捷功能）。"""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📅 今日盤後行動快報", callback_data="menu:report"
                ),
                InlineKeyboardButton(
                    "🔍 全市場 4 模式海選", callback_data="menu:scan"
                ),
            ],
            [
                InlineKeyboardButton(
                    "📋 我的觀察清單", callback_data="menu:list"
                ),
                InlineKeyboardButton(
                    "📖 策略與燈號說明", callback_data="menu:guide"
                ),
            ],
        ]
    )


def _build_back_home_keyboard() -> InlineKeyboardMarkup:
    """建立單顆返回主選單按鈕。"""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔙 返回主選單", callback_data="menu:home")]]
    )


def _build_report_keyboard() -> InlineKeyboardMarkup:
    """建立盤後行動快報下方的操作按鈕。"""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔄 重新整理快報", callback_data="menu:report"
                ),
                InlineKeyboardButton("🔙 返回主選單", callback_data="menu:home"),
            ]
        ]
    )


def _build_watchlist_text(chat_id: str) -> str:
    """組合個人觀察清單文字（含股票簡稱與收件信箱）。"""
    user = user_store.get_user(chat_id) or {}
    symbols = user.get("watchlist", [])
    email = user.get("email") or "尚未設定"
    if symbols:
        name_map = strategy_core.fetch_stock_name_map()
        formatted = [
            f"• {sym} {strategy_core.get_stock_name(sym, name_map)}".strip()
            for sym in symbols
        ]
        sym_text = "\n".join(formatted)
    else:
        sym_text = "• （目前無觀察標的）"

    return (
        f"📋 您的個人觀察清單（共 {len(symbols)} 檔）：\n"
        f"{sym_text}\n\n"
        f"📧 日報表收件信箱：{email}"
    )


def _build_guide_text() -> str:
    """回傳策略 A/B 規則與大盤紅綠燈精簡說明。"""
    return (
        "📖 【台股雙引擎策略與紅綠燈說明】\n\n"
        "🚦 【大盤紅綠燈（加權指數）】\n"
        "• 🟢 綠燈（水位 80%～100%）：站穩 20日線，A/B 策略正常運作\n"
        "• 🟡 黃燈（水位 50% 以內）：破 20日線守季線，僅限輕倉試單\n"
        "• 🔴 紅燈（保留現金）：破季線且季線下彎，停止新開倉追價\n\n"
        "📈 【策略 A｜強勢順勢起漲（40% 試單）】\n"
        "• 條件：站上 20日線 ＋ RSI轉強 ＋ MACD翻紅/縮腳 ＋ 量>5日均量\n"
        "• 加碼：獲利中突破 20日線或近20日高點可順勢加碼\n\n"
        "🔥 【策略 B｜底部爆量反轉（20% 試單）】\n"
        "• 條件：近5日 9KD<20 且量>5日均量2倍 ＋ 千張大戶連4週增 ＋ 連2日站上5日線\n"
        "• 專屬停損：試單期間跌破爆量日低點即刻停損\n\n"
        "🛡️ 【共用出場與防呆紀律】\n"
        "• 開盤防呆：開低破前低取消；跳空 >2.5% 等回測不追高\n"
        "• 硬停損：進場價 - 2×ATR（最大上限 -8%）\n"
        "• 移動停利：破 10日線減半、破 20日線全數出清"
    )


def _generate_user_action_report(chat_id: str) -> str:
    """即時產生指定用戶的台股盤後行動快報文字（複用排程與快取機制）。"""
    user = user_store.get_user(chat_id) or {}
    watchlist: list[str] = user.get("watchlist", [])
    market_light = strategy_core.evaluate_market_light()
    name_map = strategy_core.fetch_stock_name_map()
    scan_b = market_scanner.scan_market(mode="B")
    scan_a = market_scanner.scan_market(mode="A")
    stock_rows = [
        strategy_core.analyze_stock(sym, include_tdcc=True, name_map=name_map)
        for sym in watchlist
    ]
    return daily_scheduler._build_telegram_summary(
        market_light,
        stock_rows,
        scan_b,
        name_map=name_map,
        scan_a_result=scan_a,
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /start 指令：已開通用戶顯示主選單與快捷按鈕，新用戶引導註冊。"""
    if not update.effective_chat or not update.message:
        return
    chat_id = str(update.effective_chat.id)
    user = user_store.get_user(chat_id)

    if user and user.get("status") == "approved":
        await update.message.reply_text(
            _build_start_text(user),
            reply_markup=_build_start_keyboard(),
        )
        return

    await _ensure_approved_or_reply(update)


async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /report 指令：即時產生並顯示今日台股盤後行動快報。"""
    if not await _ensure_approved_or_reply(update) or not update.message:
        return
    chat_id = str(update.effective_chat.id)
    status_msg = await update.message.reply_text(
        "⏳ 正在計算大盤紅綠燈、個人清單與市場快報，請稍候..."
    )
    report_text = await asyncio.to_thread(_generate_user_action_report, chat_id)
    await status_msg.edit_text(
        report_text,
        reply_markup=_build_report_keyboard(),
    )


async def handle_registration_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """處理未開通用戶送出的註冊資料（姓名 / 稱呼 / 聯絡 Email）。"""
    if not update.effective_chat or not update.message or not update.message.text:
        return
    chat_id = str(update.effective_chat.id)
    if user_store.is_approved(chat_id):
        return

    text = update.message.text.strip()
    parts = [p.strip() for p in text.split("/")]
    if len(parts) != 3 or not all(parts) or "@" not in parts[2]:
        await update.message.reply_text(
            "資料格式不正確，請依格式輸入：`姓名 / 稱呼 / 聯絡 Email`\n"
            "範例：`王小明 / 小明 / ming@gmail.com`"
        )
        return

    name, nickname, email = parts
    auto_approve = config.AUTO_APPROVE_NEW_USERS
    user_record = user_store.register_pending_user(
        chat_id,
        name,
        nickname,
        email,
        auto_approve=auto_approve,
    )
    if auto_approve:
        await update.message.reply_text(
            f"🎉 歡迎加入，{nickname}！系統目前全面開放，已自動為您開通帳號。\n\n"
            + _build_start_text(user_record),
            reply_markup=_build_start_keyboard(),
        )
        return

    await update.message.reply_text(
        "已收到您的申請資料，系統已通知管理員審核，請靜候開通通知！"
    )

    # 僅發送審核卡片至管理員 Telegram ID
    admin_id = config.ADMIN_TELEGRAM_ID.strip()
    if admin_id:
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ 同意開通", callback_data=f"approve:{chat_id}"
                    ),
                    InlineKeyboardButton(
                        "❌ 拒絕", callback_data=f"reject:{chat_id}"
                    ),
                ]
            ]
        )
        await context.bot.send_message(
            chat_id=admin_id,
            text=(
                "【新用戶開通申請】\n"
                f"Chat ID：{chat_id}\n"
                f"姓名：{name}\n"
                f"稱呼：{nickname}\n"
                f"Email：{email}"
            ),
            reply_markup=keyboard,
        )


async def admin_approval_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """處理管理員點擊同意開通或拒絕的按鈕事件。"""
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    admin_id = config.ADMIN_TELEGRAM_ID.strip()
    if str(query.from_user.id) != admin_id:
        await query.edit_message_text("僅管理員可執行審核操作。")
        return

    action, target_chat_id = query.data.split(":", 1)
    if action == "approve":
        user_store.set_user_status(target_chat_id, "approved")
        await query.edit_message_text(f"已同意開通（用戶 ID：{target_chat_id}）。")
        await context.bot.send_message(
            chat_id=target_chat_id,
            text="恭喜！管理員已開通您的帳號，請輸入 /start 查看可用功能。",
        )
    elif action == "reject":
        user_store.set_user_status(target_chat_id, "rejected")
        await query.edit_message_text(f"已拒絕申請（用戶 ID：{target_chat_id}）。")
        await context.bot.send_message(
            chat_id=target_chat_id,
            text="很抱歉，您的開通申請未獲管理員核准。",
        )


async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /add 代號 指令。"""
    if not await _ensure_approved_or_reply(update) or not update.message:
        return
    if not context.args:
        await update.message.reply_text("請輸入股票代號，例如：`/add 2330`")
        return
    chat_id = str(update.effective_chat.id)
    _, msg = user_store.add_symbol(chat_id, context.args[0])
    await update.message.reply_text(msg)


async def del_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /del 代號 指令。"""
    if not await _ensure_approved_or_reply(update) or not update.message:
        return
    if not context.args:
        await update.message.reply_text("請輸入要移除的股票代號，例如：`/del 2330`")
        return
    chat_id = str(update.effective_chat.id)
    _, msg = user_store.remove_symbol(chat_id, context.args[0])
    await update.message.reply_text(msg)


async def list_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /list 指令（含股名與信箱資訊）。"""
    if not await _ensure_approved_or_reply(update) or not update.message:
        return
    chat_id = str(update.effective_chat.id)
    text = await asyncio.to_thread(_build_watchlist_text, chat_id)
    await update.message.reply_text(
        text,
        reply_markup=_build_back_home_keyboard(),
    )


async def menu_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """處理 /start 主選單與返回按鈕回呼。"""
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    chat_id = str(query.from_user.id)
    if not user_store.is_approved(chat_id):
        await query.edit_message_text("帳號尚未開通，無法使用此功能。")
        return

    _, action = query.data.split(":", 1)
    if action == "home":
        user = user_store.get_user(chat_id) or {}
        await query.edit_message_text(
            _build_start_text(user),
            reply_markup=_build_start_keyboard(),
        )
        return

    if action == "report":
        await query.edit_message_text(
            "⏳ 正在計算大盤紅綠燈、個人清單與市場快報，請稍候..."
        )
        report_text = await asyncio.to_thread(_generate_user_action_report, chat_id)
        await query.edit_message_text(
            report_text,
            reply_markup=_build_report_keyboard(),
        )
        return

    if action == "scan":
        await query.edit_message_text(
            "🔍 請選擇全市場海選模式（附帶位階、乖離、PE／殖利率與法人體檢）：",
            reply_markup=_build_scan_keyboard(),
        )
        return

    if action == "list":
        text = await asyncio.to_thread(_build_watchlist_text, chat_id)
        await query.edit_message_text(
            text,
            reply_markup=_build_back_home_keyboard(),
        )
        return

    if action == "guide":
        await query.edit_message_text(
            _build_guide_text(),
            reply_markup=_build_back_home_keyboard(),
        )


async def email_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /email 信箱 指令。"""
    if not await _ensure_approved_or_reply(update) or not update.message:
        return
    if not context.args:
        await update.message.reply_text("請輸入 Email，例如：`/email user@gmail.com`")
        return
    chat_id = str(update.effective_chat.id)
    _, msg = user_store.set_email(chat_id, context.args[0])
    await update.message.reply_text(msg)


_SCAN_MODE_LABELS: dict[str, str] = {
    "B": "🔥 策略 B｜底部爆量反轉",
    "A": "📈 策略 A｜強勢順勢起漲",
    "chip": "💎 籌碼吸籌｜大戶買散戶賣",
    "defense": "🛡️ 紅燈防禦｜高殖利率低PE",
}

_SCAN_MODE_DESCRIPTIONS: dict[str, list[str]] = {
    "B": [
        "📌 【策略說明】底部反轉偵測，適合尋找跌深主力偷買的翻揚股。",
        "✦ 9日KD < 20（超賣）＋ 當日量 > 5日均量2倍（爆量）",
        "✦ 千張大戶持股比例連續4週遞增（主力低檔吸籌）",
        "✦ 爆量後連2日站上5日線（確認有效反彈）",
        "🟢 買進區：符合進場條件，可依防呆規則試單（20%輕倉）",
        "🟡 觀察區：剛爆量大戶增，等待站上5日線確認後再進場",
        "⚠️ 候選清單，非直接買入訊號，請搭配大盤水位與個人風控。",
    ],
    "A": [
        "📌 【策略說明】主升段起漲偵測，大盤綠燈時尋找動能最強的順勢股。",
        "✦ 收盤站穩20日月線（趨勢確認）",
        "✦ 5日RSI黃金交叉10日RSI，或RSI > 50（動能轉強）",
        "✦ MACD柱狀體綠柱縮短或翻紅（趨勢加速）",
        "✦ 當日成交量 > 5日均量（量能放大佐證）",
        "⚠️ 大盤紅燈期間建議觀察，待轉黃燈／綠燈後再考慮進場。",
        "⚠️ 候選清單，非直接買入訊號。",
    ],
    "chip": [
        "📌 【策略說明】籌碼吸籌突破偵測，找出主力默默佈局、洗盤完成的潛力股。",
        "✦ 收盤站上20日月線且月線上彎（趨勢轉多）",
        "✦ 千張以上大戶持股比例連續3週遞增（主力持續買進）",
        "✦ 10張以下散戶持股比例連續3週遞減（籌碼集中洗盤完成）",
        "⚠️ 仍需等待突破前高作為正式進場確認，不宜看到即追。",
        "⚠️ 候選清單，非直接買入訊號。",
    ],
    "defense": [
        "📌 【策略說明】高殖利率防禦偵測，大盤紅燈時尋找進可攻退可守的抗跌績優股。",
        "✦ 本益比（PE）≤ 15倍（估值合理，有基本面保護）",
        "✦ 殖利率 ≥ 4.5%（現金流支撐，套牢也能領息等待）",
        "✦ 收盤仍守在60日季線之上（技術面尚未完全破底）",
        "✦ 結果依殖利率由高至低排列",
        "⚠️ 此模式為現金保留期備選，建議待大盤轉燈後分批進場。",
        "⚠️ 候選清單，非直接買入訊號。",
    ],
}


def _build_scan_keyboard() -> InlineKeyboardMarkup:
    """建立全市場海選 4 種模式切換按鈕。"""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔥 策略B｜底部反轉", callback_data="scan:B"
                ),
                InlineKeyboardButton(
                    "📈 策略A｜強勢起漲", callback_data="scan:A"
                ),
            ],
            [
                InlineKeyboardButton(
                    "💎 籌碼吸籌｜大戶增散戶減", callback_data="scan:chip"
                ),
                InlineKeyboardButton(
                    "🛡️ 紅燈防禦｜高殖利率低PE", callback_data="scan:defense"
                ),
            ],
            [
                InlineKeyboardButton(
                    "🔙 返回主選單", callback_data="menu:home"
                ),
            ],
        ]
    )


def _format_scan_item(
    item: dict[str, Any],
    name_map: dict[str, str] | None = None,
) -> str:
    """將單檔海選標的格式化為含中文股名與分析師 4 項體檢標籤的精簡文字。"""
    symbol = str(item["symbol"])
    stock_name = str(item.get("name") or "").strip()
    if not stock_name:
        stock_name = strategy_core.get_stock_name(symbol, name_map=name_map)
    label = f"{symbol} {stock_name}" if stock_name else symbol

    pe_str = f"PE:{item['pe']}" if item.get("pe") is not None else "PE:-"
    yld_str = (
        f"殖:{item['yield_pct']}%"
        if item.get("yield_pct") is not None
        else "殖:-"
    )
    inst = item.get("inst_lots")
    inst_str = f"法人:{inst:+d}張" if inst is not None else "法人:-"
    warn_str = f" {item['bias_warn']}" if item.get("bias_warn") != "正常" else ""
    return (
        f"• {label} 收 {item['close']}｜停損 {item['stop_loss_2atr']}\n"
        f"  [{item['position']}{warn_str}｜{pe_str} {yld_str}｜{inst_str}]"
    )


def _format_scan_report(
    mode: str,
    light: dict[str, Any],
    scan_res: dict[str, Any],
    from_cache: bool = False,
) -> str:
    """將海選結果與大盤紅綠燈格式化為 Telegram 報告（含中文股名與策略說明）。"""
    label = _SCAN_MODE_LABELS.get(mode, mode)
    cache_note = "⚡ 快取結果" if from_cache else ""
    lines = [
        f"🔍 【{label}】{cache_note}",
        f"{light['emoji']} 大盤：{light['light']}（水位上限 {light['max_position_pct']}）",
        f"掃描流動性標的：{scan_res['scanned_count']} 檔",
        "",
    ]

    # 若快取或資料中缺少股名，統一先抓一次對照表避免重複查詢
    all_items = (
        list(scan_res.get("buy_zone", []))
        + list(scan_res.get("watch_zone", []))
        + list(scan_res.get("matches", []))
    )
    name_map: dict[str, str] | None = None
    if any(not str(i.get("name") or "").strip() for i in all_items):
        name_map = strategy_core.fetch_stock_name_map()

    for desc_line in _SCAN_MODE_DESCRIPTIONS.get(mode, []):
        lines.append(desc_line)
    lines.append("")

    if mode == "B":
        lines.append("🟢 【買進區：已連 2 日站上 5 日線】")
        if scan_res["buy_zone"]:
            for item in scan_res["buy_zone"][:10]:
                lines.append(_format_scan_item(item, name_map=name_map))
        else:
            lines.append("• 目前無符合標的")

        lines.append("\n🟡 【觀察區：剛爆量大戶增】")
        if scan_res["watch_zone"]:
            for item in scan_res["watch_zone"][:10]:
                lines.append(_format_scan_item(item, name_map=name_map))
        else:
            lines.append("• 目前無符合標的")
    else:
        matches = scan_res.get("matches", [])
        lines.append(f"🎯 【符合條件標的】（共 {len(matches)} 檔，顯示前 12 檔）")
        if matches:
            for item in matches[:12]:
                lines.append(_format_scan_item(item, name_map=name_map))
        else:
            lines.append("• 目前無符合條件標的")

    return "\n".join(lines)



async def scan_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /scan 指令：顯示四種全市場海選模式按鈕供點選。"""
    if not await _ensure_approved_or_reply(update) or not update.message:
        return
    await update.message.reply_text(
        "🔍 請選擇全市場海選模式（附帶位階、乖離、PE／殖利率與法人體檢）：",
        reply_markup=_build_scan_keyboard(),
    )


async def scan_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """處理海選模式按鈕回呼，先顯示抓取中，完成後更新為報告並保留按鈕。"""
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    chat_id = str(query.from_user.id)
    if not user_store.is_approved(chat_id):
        await query.edit_message_text("帳號尚未開通，無法執行全市場海選。")
        return

    _, mode = query.data.split(":", 1)
    label = _SCAN_MODE_LABELS.get(mode, mode)
    await query.edit_message_text(
        f"⏳ 正在執行【{label}】全市場掃描與體檢，請稍候..."
    )

    light = await asyncio.to_thread(strategy_core.evaluate_market_light)
    scan_res = await asyncio.to_thread(market_scanner.scan_market, None, 8, mode)
    from_cache = scan_res.get("from_cache", False)
    await query.edit_message_text(
        _format_scan_report(mode, light, scan_res, from_cache=from_cache),
        reply_markup=_build_scan_keyboard(),
    )


def _build_strategy_rules_lines(strategy: str) -> list[str]:
    """依據當前所選策略（A 或 B）回傳簡易四項核心規則說明。"""
    if strategy == "A":
        entry_rule = (
            "1️⃣ 進場點火（策略A）：5RSI>10RSI(交叉或>50) ＋ "
            "MACD轉強 ＋ 量>5日均量"
        )
        stop_rule = "3️⃣ 動態停損：進場價 - 2×ATR（最大上限 -8%，加碼後上移保本）"
    else:
        entry_rule = (
            "1️⃣ 進場點火（策略B）：9KD<20爆量2倍 ＋ "
            "千張大戶連4週增 ＋ 連2日站上5日線"
        )
        stop_rule = (
            "3️⃣ 動態停損：進場價 - 2×ATR（上限 -8%，試單破爆量低點即停損）"
        )

    return [
        "\n📌 【策略核心四規則】",
        entry_rule,
        "2️⃣ 開盤防呆：開低破前低取消；跳空>2.5%改等回測前收/5日線不追高",
        stop_rule,
        "4️⃣ 移動停利：收盤破10日線減碼一半、破20日線全數出清",
    ]


def _format_backtest_report(res: dict[str, Any]) -> str:
    """將回測結果字典格式化為精簡可讀的 Telegram 文字報告（含簡易四規則）。"""
    if "error" in res:
        return f"❌ 回測失敗：{res['error']}"

    strategy = res["strategy"]
    months = res["months"]
    lines = [
        f"📊 【{res['symbol']}】{months} 個月 策略 {strategy} 回測報告 {res.get('note', '')}",
        f"• 總交易次數：{res['total_trades']} 次",
        f"• 勝率：{res['win_rate_pct']}%",
        f"• 累積總報酬率：{res['total_return_pct']}%",
        f"• 單筆最大虧損：{res['max_single_loss_pct']}%",
    ]
    trades = res.get("trades", [])
    if trades:
        lines.append("\n📝 交易明細（最近 8 筆）：")
        for idx, t in enumerate(trades[-8:], start=1):
            lines.append(
                f"{idx}. {t['entry_date']}({t['entry_price']}) ➔ "
                f"{t['exit_date']}({t['exit_price']})｜"
                f"{t['return_pct']}% [{t['reason']}]"
            )
    else:
        lines.append(
            f"\n💡 近 {months} 個月未出現同時符合策略 {strategy} 條件之買點。"
        )

    lines.extend(_build_strategy_rules_lines(strategy))
    return "\n".join(lines)


def _build_backtest_keyboard(symbol: str) -> InlineKeyboardMarkup:
    """建立單股回測期間與策略切換按鈕。"""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "3 個月｜策略 A", callback_data=f"bt:{symbol}:3:A"
                ),
                InlineKeyboardButton(
                    "6 個月｜策略 A", callback_data=f"bt:{symbol}:6:A"
                ),
            ],
            [
                InlineKeyboardButton(
                    "3 個月｜策略 B", callback_data=f"bt:{symbol}:3:B"
                ),
                InlineKeyboardButton(
                    "6 個月｜策略 B", callback_data=f"bt:{symbol}:6:B"
                ),
            ],
        ]
    )


async def test_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /test 指令，支援直接參數或按鈕互動選擇。"""
    if not await _ensure_approved_or_reply(update) or not update.message:
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "請輸入股票代號，例如：\n"
            "`/test 2330`（顯示選項按鈕）\n"
            "或 `/test 2330 3 A`、`/test 6285 6 B`"
        )
        return

    symbol = args[0].strip().upper()
    if len(args) >= 3:
        try:
            months = int(args[1])
            strategy = args[2].strip().upper()
        except ValueError:
            await update.message.reply_text("月數請輸入 3 或 6，策略請輸入 A 或 B。")
            return

        status_msg = await update.message.reply_text(
            f"⏳ 【{symbol}】資料抓取與運算中（{months} 個月／策略 {strategy}），請稍候..."
        )
        res = await asyncio.to_thread(
            strategy_core.run_backtest, symbol, months, strategy
        )
        await status_msg.edit_text(
            _format_backtest_report(res),
            reply_markup=_build_backtest_keyboard(symbol),
        )
        return

    # 僅提供代號時，顯示互動按鈕選擇月數與策略
    await update.message.reply_text(
        f"請選擇【{symbol}】的回測期間與策略：",
        reply_markup=_build_backtest_keyboard(symbol),
    )


async def backtest_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """處理回測 InlineKeyboard 按鈕回呼，並保留切換按鈕方便快速比較。"""
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    chat_id = str(query.from_user.id)
    if not user_store.is_approved(chat_id):
        await query.edit_message_text("帳號尚未開通，無法執行回測。")
        return

    _, symbol, months_str, strategy = query.data.split(":", 3)
    months = int(months_str)
    await query.edit_message_text(
        f"⏳ 【{symbol}】資料抓取與運算中（{months} 個月／策略 {strategy}），請稍候..."
    )
    res = await asyncio.to_thread(
        strategy_core.run_backtest, symbol, months, strategy
    )
    await query.edit_message_text(
        _format_backtest_report(res),
        reply_markup=_build_backtest_keyboard(symbol),
    )


def _build_prefs_panel(chat_id: str) -> tuple[str, InlineKeyboardMarkup]:
    """建立個人化日報表偏好文字與互動切換按鈕。"""
    prefs = user_store.get_user_preferences(chat_id)
    email_flag = "✅ 開啟" if prefs["send_email"] else "⏸️ 關閉"
    scan_flag = "✅ 完整 6 分頁（含全市場 4 模式海選）" if prefs["include_scan_sheets"] else "📄 精簡 2 分頁（僅個人清單＋說明）"
    text = (
        "⚙️ 【個人化日報表偏好設定】\n\n"
        f"• 每日 Email 寄送：{email_flag}\n"
        f"• Excel 報表內容：{scan_flag}\n\n"
        "點擊下方按鈕即可即時切換設定："
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"Email 寄送：{'關閉' if prefs['send_email'] else '開啟'}",
                    callback_data="prefs:toggle_email",
                )
            ],
            [
                InlineKeyboardButton(
                    f"切換 Excel：{'精簡2分頁' if prefs['include_scan_sheets'] else '完整6分頁'}",
                    callback_data="prefs:toggle_scan",
                )
            ],
            [InlineKeyboardButton("🔙 返回主選單", callback_data="menu:home")],
        ]
    )
    return text, keyboard


async def prefs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /prefs 指令，設定每日 Email 與 Excel 分頁個人化偏好。"""
    if not await _ensure_approved_or_reply(update) or not update.message:
        return
    chat_id = str(update.effective_chat.id)
    text, kb = _build_prefs_panel(chat_id)
    await update.message.reply_text(text, reply_markup=kb)


async def prefs_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """處理 /prefs 互動切換按鈕。"""
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    chat_id = str(query.from_user.id)
    if not user_store.is_approved(chat_id):
        await query.edit_message_text("帳號尚未開通，無法變更偏好。")
        return

    cur = user_store.get_user_preferences(chat_id)
    if query.data == "prefs:toggle_email":
        user_store.set_user_preferences(chat_id, send_email=not cur["send_email"])
    elif query.data == "prefs:toggle_scan":
        user_store.set_user_preferences(
            chat_id, include_scan_sheets=not cur["include_scan_sheets"]
        )

    text, kb = _build_prefs_panel(chat_id)
    await query.edit_message_text(text, reply_markup=kb)


def _is_admin(chat_id: str) -> bool:
    """檢查是否為管理員 Telegram ID。"""
    admin_id = config.ADMIN_TELEGRAM_ID.strip()
    return bool(admin_id and str(chat_id) == admin_id)


def _build_admin_panel() -> tuple[str, InlineKeyboardMarkup]:
    """建立管理員控制面板（不含待審核開通作業，目前採全面開放）。"""
    all_users = user_store.get_all_users()
    approved_cnt = sum(1 for u in all_users.values() if u.get("status") == "approved")
    pending_cnt = sum(1 for u in all_users.values() if u.get("status") == "pending")
    today_str = datetime.now().strftime("%Y%m%d")
    cache_files = list(config.REPORTS_DIR.glob(f"scan_cache_*_{today_str}.json"))

    lines = [
        "🛠️ 【管理員控制面板】",
        f"• 註冊總數：{len(all_users)} 人（已開通 {approved_cnt}／待審核 {pending_cnt}）",
        f"• 今日海選快取：{len(cache_files)} 份",
        f"• 新用戶註冊模式：{'全面開放自動開通' if config.AUTO_APPROVE_NEW_USERS else '需管理員審核'}",
        "",
        "👇 請選擇管理操作：",
    ]
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("👥 查看所有用戶清單", callback_data="admin:users"),
            ],
            [
                InlineKeyboardButton("⚡ 立即執行盤後排程", callback_data="admin:run_daily"),
                InlineKeyboardButton("🧹 清除今日海選快取", callback_data="admin:clear_cache"),
            ],
            [InlineKeyboardButton("🔙 返回主選單", callback_data="menu:home")],
        ]
    )
    return "\n".join(lines), keyboard


def _format_admin_users_list() -> str:
    """格式化所有用戶狀態與偏好清單。"""
    all_users = user_store.get_all_users()
    if not all_users:
        return "目前尚無任何註冊用戶。"

    lines = [f"👥 【全用戶狀態清單】（共 {len(all_users)} 人）"]
    for cid, u in all_users.items():
        prefs = u.get("preferences") or {}
        email_on = "寄信ON" if prefs.get("send_email", True) else "寄信OFF"
        sheet_mode = "6分頁" if prefs.get("include_scan_sheets", True) else "2分頁"
        watch_cnt = len(u.get("watchlist", []))
        lines.append(
            f"• {u.get('nickname') or u.get('name') or cid} (`{cid}`)\n"
            f"  狀態：{u.get('status')}｜追蹤：{watch_cnt} 檔｜{email_on}／{sheet_mode}\n"
            f"  信箱：{u.get('email') or '未設定'}"
        )
    return "\n".join(lines)


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /admin 管理員指令。"""
    if not update.effective_chat or not update.message:
        return
    if not _is_admin(str(update.effective_chat.id)):
        await update.message.reply_text("⛔ 此指令僅限管理員使用。")
        return

    text, kb = _build_admin_panel()
    await update.message.reply_text(text, reply_markup=kb)


async def admin_panel_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """處理 /admin 控制面板互動按鈕。"""
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    if not _is_admin(str(query.from_user.id)):
        await query.edit_message_text("⛔ 僅限管理員操作。")
        return

    action = query.data.split(":", 1)[1]
    if action == "users":
        _, kb = _build_admin_panel()
        await query.edit_message_text(_format_admin_users_list(), reply_markup=kb)
        return
    if action == "clear_cache":
        today_str = datetime.now().strftime("%Y%m%d")
        removed = 0
        for p in config.REPORTS_DIR.glob(f"scan_cache_*_{today_str}.json"):
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        panel_text, kb = _build_admin_panel()
        await query.edit_message_text(
            f"🧹 已清除今日 {removed} 份海選快取。\n\n{panel_text}",
            reply_markup=kb,
        )
        return
    if action == "run_daily":
        await query.edit_message_text("⏳ 正在執行盤後運算與雙軌推播，請稍候...")
        await asyncio.to_thread(daily_scheduler.run_daily_job)
        panel_text, kb = _build_admin_panel()
        await query.edit_message_text(
            f"✅ 每日盤後運算與推播執行完畢！\n\n{panel_text}",
            reply_markup=kb,
        )


_DAILY_JOB_LOCK = threading.Lock()


def _trigger_daily_job_async() -> bool:
    """於背景執行緒啟動盤後排程；若正在執行中則回傳 False。"""
    if not _DAILY_JOB_LOCK.acquire(blocking=False):
        return False

    def _runner() -> None:
        try:
            logger.info("收到外部排程觸發，開始執行每日盤後運算...")
            daily_scheduler.run_daily_job()
        except Exception as exc:
            logger.error("外部觸發盤後運算失敗：%s", exc)
        finally:
            _DAILY_JOB_LOCK.release()

    threading.Thread(target=_runner, name="daily-job-runner", daemon=True).start()
    return True


def _create_health_handler() -> type[BaseHTTPRequestHandler]:
    """建立輕量 HTTP Handler（支援 /health 保活與 /run-daily 排程觸發）。"""

    class HealthHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _extract_token(self, parsed_query: str) -> str:
            auth_header = self.headers.get("Authorization", "")
            if auth_header.lower().startswith("bearer "):
                return auth_header[7:].strip()
            params = parse_qs(parsed_query)
            return params.get("token", [""])[0].strip()

        def _handle_request(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/health"):
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "tw-swing-bot",
                        "daily_running": _DAILY_JOB_LOCK.locked(),
                    },
                )
                return

            if parsed.path == "/run-daily":
                expected = config.CRON_SECRET
                provided = self._extract_token(parsed.query)
                if not expected or not hmac.compare_digest(provided, expected):
                    self._send_json(403, {"status": "forbidden"})
                    return
                started = _trigger_daily_job_async()
                self._send_json(
                    202,
                    {"status": "started" if started else "already_running"},
                )
                return

            self._send_json(404, {"status": "not_found"})

        def do_GET(self) -> None:  # noqa: N802
            self._handle_request()

        def do_POST(self) -> None:  # noqa: N802
            self._handle_request()

        def log_message(self, format: str, *args: Any) -> None:
            # 略過每 10 分鐘健康檢查的存取日誌，避免洗版
            return

    return HealthHandler


def start_health_server(port: int) -> ThreadingHTTPServer:
    """啟動背景 HTTP 伺服器以支援 Render 健康檢查與 cron-job.org 保活／排程觸發。"""
    server = ThreadingHTTPServer(("0.0.0.0", port), _create_health_handler())
    threading.Thread(
        target=server.serve_forever,
        name="health-http-server",
        daemon=True,
    ).start()
    logger.info("已啟動 HTTP 保活與排程觸發端點：0.0.0.0:%d", port)
    return server


def main() -> None:
    """啟動 Telegram Bot 伺服器。"""
    if not config.TELEGRAM_BOT_TOKEN:
        raise ValueError("請先於 .env 設定 TELEGRAM_BOT_TOKEN。")

    user_store.ensure_admin_user()
    if config.HEALTH_PORT > 0:
        start_health_server(config.HEALTH_PORT)
    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("report", report_command))
    app.add_handler(CommandHandler("add", add_command))
    app.add_handler(CommandHandler("del", del_command))
    app.add_handler(CommandHandler("list", list_command))
    app.add_handler(CommandHandler("email", email_command))
    app.add_handler(CommandHandler("prefs", prefs_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("scan", scan_command))
    app.add_handler(CommandHandler("test", test_command))
    app.add_handler(
        CallbackQueryHandler(admin_approval_callback, pattern=r"^(approve|reject):")
    )
    app.add_handler(CallbackQueryHandler(prefs_callback, pattern=r"^prefs:"))
    app.add_handler(CallbackQueryHandler(admin_panel_callback, pattern=r"^admin:"))
    app.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^menu:"))
    app.add_handler(CallbackQueryHandler(scan_callback, pattern=r"^scan:"))
    app.add_handler(CallbackQueryHandler(backtest_callback, pattern=r"^bt:"))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_registration_text)
    )

    logger.info("Telegram Bot 伺服器已啟動，開始監聽訊息...")
    app.run_polling()


if __name__ == "__main__":
    main()
