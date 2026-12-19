"""
每日 16:40 盤後排程與雙軌推播主程式。

執行流程：
1. 評估大盤水位紅綠燈（^TWII）
2. 執行全市場策略 B 漏斗海選
3. 針對每位已開通用戶（彼此資料完全隔離）：
   - 運算個人清單各檔還原股價技術指標、2 倍 ATR 停損價與買賣訊號
   - 透過 Telegram Bot 推播精簡行動通知（僅觸發訊號標的 ＋ 海選黃金標的）
   - 產生完整 Excel 評估表並寄送至用戶設定之 Email
"""

import argparse
import asyncio
from datetime import datetime
from email.message import EmailMessage
import logging
from pathlib import Path
import smtplib
from typing import Any

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from telegram import Bot

import config
import market_scanner
import strategy_core
import user_store

logger = config.setup_rotating_logger(__name__, "daily_scheduler.log")


def _display_width(text: Any) -> int:
    """估算文字於 Excel 中的顯示寬度（全形／中文字計 2 單位，半形計 1 單位）。"""
    if text is None:
        return 0
    return sum(2 if ord(ch) > 127 else 1 for ch in str(text))


def _auto_fit_worksheet_columns(ws: Any, start_row: int = 1) -> None:
    """依各欄內容自動調整 Excel 欄寬，避免文字遭截斷。"""
    for column_cells in ws.columns:
        max_len = 8
        col_letter = column_cells[0].column_letter
        for cell in column_cells:
            if cell.row < start_row:
                continue
            max_len = max(max_len, _display_width(cell.value))
        ws.column_dimensions[col_letter].width = min(max_len + 3, 42)


_LIGHT_STYLE_MAP: dict[str, tuple[str, str]] = {
    "green": ("E2EFDA", "1E6B34"),
    "yellow": ("FFF2CC", "9C6500"),
    "red": ("FCE4D6", "9C0006"),
}
_HEADER_FILL = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")


def _apply_light_style(cell: Any, light: str) -> None:
    """為 Excel 儲存格套用綠／黃／紅燈號底色與深色粗體字型。"""
    if light in _LIGHT_STYLE_MAP:
        bg_hex, fg_hex = _LIGHT_STYLE_MAP[light]
        cell.fill = PatternFill(start_color=bg_hex, end_color=bg_hex, fill_type="solid")
        cell.font = Font(color=fg_hex, bold=True)
    else:
        cell.font = Font(color="7F7F7F")


def _market_light_badge(light_text: str) -> tuple[str, str]:
    """將大盤紅綠燈文字轉為 Excel 相容之實心圓標籤與色碼鍵。"""
    if "綠" in light_text:
        return "green", "● 綠燈"
    if "紅" in light_text:
        return "red", "● 紅燈"
    return "yellow", "● 黃燈"


def _write_guide_sheet(wb: Workbook) -> None:
    """建立『策略與燈號說明』工作表，完整記載策略 A/B 規則與燈號定義。"""
    ws = wb.create_sheet(title="策略與燈號說明")
    guide_rows: list[list[str]] = [
        ["分類", "項目／名稱", "規則條件與操作說明"],
        [
            "大盤紅綠燈",
            "● 綠燈（水位 80%～100%）",
            "加權指數收盤 >= 20日線：大盤多頭格局，策略 A、B 皆可正常試單與加碼。",
        ],
        [
            "大盤紅綠燈",
            "● 黃燈（水位 50% 以內）",
            "加權指數跌破 20日線但守住 60日季線（或季線未下彎）：僅允許第一批試單，暫停重倉加碼。",
        ],
        [
            "大盤紅綠燈",
            "● 紅燈（保留現金）",
            "加權指數跌破 60日季線且季線下彎：停止開新倉追價，專注既有部位停利停損或僅觀察高息防禦股。",
        ],
        [
            "防守燈號",
            "● 綠燈｜站上月季線",
            "收盤同時站穩 20日線與 60日季線，波段多頭結構完整，安全續抱。",
        ],
        [
            "防守燈號",
            "● 黃燈｜警戒／減碼／反彈",
            "含：剛跌破10日線(建議減碼一半)、跌破10日線守月線、季線下站上月線，或月線下短彈觀察站回月線。",
        ],
        [
            "防守燈號",
            "● 紅燈｜出清／弱勢空手",
            "含：剛跌破20日線(建議全數出清)，或持續位於月線下方走弱（空手觀望，不隨意接刀）。",
        ],
        [
            "策略 A（順勢起漲）",
            "定位與進場條件",
            "右側順勢交易：收盤站上20日線 ＋ (5RSI黃金交叉10RSI 或 5RSI>=50且>10RSI) ＋ MACD綠柱縮短或翻紅 ＋ 量>5日均量。",
        ],
        [
            "策略 A（順勢起漲）",
            "燈號判讀",
            "● 綠燈：以上條件全數達標，可試單 40%｜● 黃燈：僅動能轉強但尚未站上 20日線，列為觀察不搶進。",
        ],
        [
            "策略 A（順勢起漲）",
            "加碼與出場紀律",
            "獲利中且突破20日線或近20日高點可順勢加碼並上移保本停損；硬停損 2×ATR（上限 -8%），破10日線減半、破20日線全出。",
        ],
        [
            "策略 B（底部反轉）",
            "定位與進場條件",
            "左側轉右側抄底：近5日出現(9KD<20 且 量>5日均量2倍) ＋ 千張大戶連4週遞增 ＋ 爆量後連2日站上5日線。",
        ],
        [
            "策略 B（底部反轉）",
            "燈號判讀",
            "● 綠燈：連2日站上5日線確認止跌，可輕倉試單 20%｜● 黃燈：剛爆量且大戶增，觀察等待站上5日線。",
        ],
        [
            "策略 B（底部反轉）",
            "加碼與出場紀律",
            "試單期間破爆量日低點或觸及 2×ATR（上限 -8%）即停損；獲利站上20日線可加碼，破10日線減半、破20日線全出。",
        ],
        [
            "隔日開盤防呆",
            "買進開盤確認（A/B共用）",
            "訊號隔日若開低破前一日低點 → 取消買進；若跳空大漲 > 2.5% → 不追高，改掛前收或 5日線限價等待回測。",
        ],
        [
            "海選 4 模式",
            "全市場海選分頁",
            "本報表完整納入【策略A強勢起漲】、【策略B底部反轉】、【籌碼吸籌(大戶增散戶減)】與【紅燈防禦(高殖利率低PE)】共 4 種模式；Telegram 輸入 /scan 亦可即時查詢。",
        ],
        [
            "指標與標籤",
            "常見欄位解釋",
            "2倍ATR停損價：波動調整後硬停損參考｜乖離警示：5日乖離>5%或20日乖離>12%提醒追高風險｜三大法人：最新一日上市法人買賣超張數。",
        ],
    ]

    for row in guide_rows:
        ws.append(row)

    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = _HEADER_FILL

    for r_idx in range(2, ws.max_row + 1):
        ws.cell(row=r_idx, column=1).font = Font(bold=True)
        item_cell = ws.cell(row=r_idx, column=2)
        text = str(item_cell.value or "")
        if text.startswith("● 綠燈"):
            _apply_light_style(item_cell, "green")
        elif text.startswith("● 黃燈"):
            _apply_light_style(item_cell, "yellow")
        elif text.startswith("● 紅燈"):
            _apply_light_style(item_cell, "red")

    ws.column_dimensions["A"].width = 20
    ws.column_dimensions["B"].width = 28
    ws.column_dimensions["C"].width = 96


def _write_market_scan_sheet(
    wb: Workbook,
    title: str,
    matches: list[dict[str, Any]],
    lookup_map: dict[str, str],
) -> None:
    """建立一般海選結果工作表（策略 A、籌碼吸籌、紅燈防禦共用）。"""
    ws = wb.create_sheet(title=title)
    headers = [
        "代號",
        "股名",
        "收盤價",
        "9K",
        "9D",
        "5日均量(張)",
        "2倍ATR停損價",
        "位階",
        "乖離警示",
        "本益比(PE)",
        "殖利率(%)",
        "三大法人(張)",
    ]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = _HEADER_FILL

    if matches:
        for item in matches:
            item_name = item.get("name") or strategy_core.get_stock_name(
                item["symbol"], name_map=lookup_map
            )
            bias_val = item.get("bias_warn", "正常")
            bias_clean = "乖離偏高" if "偏高" in str(bias_val) else "正常"
            ws.append(
                [
                    item["symbol"],
                    item_name,
                    item["close"],
                    item["k"],
                    item["d"],
                    item["vol_ma5_lots"],
                    item["stop_loss_2atr"],
                    item.get("position", "-"),
                    bias_clean,
                    item.get("pe"),
                    item.get("yield_pct"),
                    item.get("inst_lots"),
                ]
            )
            if bias_clean == "乖離偏高":
                _apply_light_style(ws.cell(row=ws.max_row, column=9), "yellow")
    else:
        ws.append(["目前無符合條件標的"])

    _auto_fit_worksheet_columns(ws, start_row=1)


def generate_daily_excel(
    chat_id: str,
    market_light: dict[str, Any],
    stock_rows: list[dict[str, Any]],
    scan_result: dict[str, Any],
    name_map: dict[str, str] | None = None,
    scan_a_result: dict[str, Any] | None = None,
    scan_chip_result: dict[str, Any] | None = None,
    scan_defense_result: dict[str, Any] | None = None,
    include_scan_sheets: bool = True,
) -> Path:
    """建立每日 Excel 報表（依用戶偏好產出完整 6 分頁或精簡 2 分頁）。"""
    config.ensure_directories()
    today_str = datetime.now().strftime("%Y%m%d")
    output_path = config.REPORTS_DIR / f"tw_swing_report_{chat_id}_{today_str}.xlsx"
    lookup_map = name_map if name_map is not None else {}

    wb = Workbook()

    # ── Sheet 1：個人清單日報（對照截圖精簡版面＋三欄燈號） ──────────────────
    ws1 = wb.active
    ws1.title = "個人清單日報"
    m_key, m_badge = _market_light_badge(str(market_light.get("light", "")))
    ws1.append(
        [
            "大盤紅綠燈",
            m_badge,
            "加權指數",
            market_light.get("close"),
            "20日線",
            market_light.get("ma20"),
            "60日線",
            market_light.get("ma60"),
            "資金水位上限",
            market_light.get("max_position_pct"),
        ]
    )
    ws1["A1"].font = Font(bold=True)
    _apply_light_style(ws1["B1"], m_key)

    ws1.append([])

    valid_dates = [str(r["date"]) for r in stock_rows if r.get("date")]
    report_date = max(valid_dates) if valid_dates else datetime.now().strftime("%Y-%m-%d")
    ws1.append(["日期", report_date])
    ws1["A3"].font = Font(bold=True)
    ws1["B3"].font = Font(bold=True)

    headers1 = [
        "代號",
        "股名",
        "防守燈號(出場/位階)",
        "策略A(順勢起漲)",
        "策略B(底部反轉)",
        "收盤價",
        "漲跌幅(%)",
        "成交量(張)",
        "均線位階",
        "5日RSI",
        "10日RSI",
        "MACD柱",
        "9K",
        "9D",
        "14日ATR",
        "ATR(%)",
        "2倍ATR停損價",
        "波動分類",
        "證交稅率(%)",
    ]
    ws1.append(headers1)
    for cell in ws1[4]:
        cell.font = Font(bold=True)
        cell.fill = _HEADER_FILL

    for row in stock_rows:
        stock_name = row.get("name") or strategy_core.get_stock_name(
            row["symbol"], name_map=lookup_map
        )
        if "error" in row:
            ws1.append([row["symbol"], stock_name, "資料異常", row["error"]])
            continue

        def_light = str(row.get("defense_light", "none"))
        def_status = str(
            row.get("defense_status")
            or row.get("status_note")
            or (" / ".join(row["signals"]) if row.get("signals") else "觀望")
        )
        a_light = str(row.get("strategy_a_light", "none"))
        a_status = str(row.get("strategy_a_status", "未觸發"))
        b_light = str(row.get("strategy_b_light", "none"))
        b_status = str(row.get("strategy_b_status", "未觸發"))

        ws1.append(
            [
                row["symbol"],
                stock_name,
                def_status,
                a_status,
                b_status,
                row["close"],
                row["change_pct"],
                row["volume_lots"],
                row.get("ma_position", "-"),
                row["rsi5"],
                row["rsi10"],
                row["macd_hist"],
                row["k"],
                row["d"],
                row["atr14"],
                row["atr_pct"],
                row["stop_loss_2atr"],
                row["volatility_tag"],
                row["tax_rate_pct"],
            ]
        )
        cur_r = ws1.max_row
        _apply_light_style(ws1.cell(row=cur_r, column=3), def_light)
        _apply_light_style(ws1.cell(row=cur_r, column=4), a_light)
        _apply_light_style(ws1.cell(row=cur_r, column=5), b_light)

    _auto_fit_worksheet_columns(ws1, start_row=1)

    # ── Sheet 2：策略與燈號說明 ─────────────────────────────────────────────
    _write_guide_sheet(wb)

    if not include_scan_sheets:
        wb.save(output_path)
        return output_path

    # ── Sheet 3：海選_策略A強勢起漲 ─────────────────────────────────────────
    _write_market_scan_sheet(
        wb,
        "海選_策略A強勢起漲",
        (scan_a_result or {}).get("matches", []),
        lookup_map,
    )

    # ── Sheet 4：海選_策略B底部反轉 ─────────────────────────────────────────
    ws4 = wb.create_sheet(title="海選_策略B底部反轉")
    headers4 = [
        "分類",
        "代號",
        "股名",
        "收盤價",
        "9K",
        "9D",
        "5日均量(張)",
        "2倍ATR停損價",
        "爆量日",
        "位階",
        "乖離警示",
        "本益比(PE)",
        "殖利率(%)",
        "三大法人(張)",
    ]
    ws4.append(headers4)
    for cell in ws4[1]:
        cell.font = Font(bold=True)
        cell.fill = _HEADER_FILL

    buy_zone = scan_result.get("buy_zone", [])
    watch_zone = scan_result.get("watch_zone", [])
    for zone_label, zone_light, zone_items in [
        ("● 綠燈｜買進區(連2日站上5日線)", "green", buy_zone),
        ("● 黃燈｜觀察區(剛爆量大戶增)", "yellow", watch_zone),
    ]:
        for item in zone_items:
            item_name = item.get("name") or strategy_core.get_stock_name(
                item["symbol"], name_map=lookup_map
            )
            bias_val = item.get("bias_warn", "正常")
            bias_clean = "乖離偏高" if "偏高" in str(bias_val) else "正常"
            ws4.append(
                [
                    zone_label,
                    item["symbol"],
                    item_name,
                    item["close"],
                    item["k"],
                    item["d"],
                    item["vol_ma5_lots"],
                    item["stop_loss_2atr"],
                    item["spike_date"],
                    item.get("position", "-"),
                    bias_clean,
                    item.get("pe"),
                    item.get("yield_pct"),
                    item.get("inst_lots"),
                ]
            )
            _apply_light_style(ws4.cell(row=ws4.max_row, column=1), zone_light)
            if bias_clean == "乖離偏高":
                _apply_light_style(ws4.cell(row=ws4.max_row, column=11), "yellow")

    if not buy_zone and not watch_zone:
        ws4.append(["目前無符合條件標的"])

    _auto_fit_worksheet_columns(ws4, start_row=1)

    # ── Sheet 5：海選_籌碼吸籌 ──────────────────────────────────────────────
    _write_market_scan_sheet(
        wb,
        "海選_籌碼吸籌",
        (scan_chip_result or {}).get("matches", []),
        lookup_map,
    )

    # ── Sheet 6：海選_紅燈防禦 ──────────────────────────────────────────────
    _write_market_scan_sheet(
        wb,
        "海選_紅燈防禦",
        (scan_defense_result or {}).get("matches", []),
        lookup_map,
    )

    wb.save(output_path)
    return output_path


def send_report_email(
    to_email: str,
    subject: str,
    body: str,
    attachment_path: Path,
) -> bool:
    """透過 Gmail SMTP 寄送含 Excel 附件的每日評估報表。"""
    if not config.GMAIL_USER or not config.GMAIL_APP_PASSWORD:
        logger.warning("未設定 Gmail 帳密，略過寄信給 %s。", to_email)
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config.GMAIL_USER
    msg["To"] = to_email
    msg.set_content(body)

    with attachment_path.open("rb") as f:
        msg.add_attachment(
            f.read(),
            maintype="application",
            subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=attachment_path.name,
        )

    try:
        with smtplib.SMTP_SSL(config.SMTP_SERVER, config.SMTP_PORT) as smtp:
            smtp.login(config.GMAIL_USER, config.GMAIL_APP_PASSWORD)
            smtp.send_message(msg)
        return True
    except Exception as exc:
        logger.error("寄信給 %s 失敗：%s", to_email, exc)
        return False


def _format_symbol_label(
    symbol: str,
    name: str | None = None,
    name_map: dict[str, str] | None = None,
) -> str:
    """組合『代號 股名』顯示標籤，若查無股名則僅回傳代號。"""
    resolved = name or strategy_core.get_stock_name(
        symbol, name_map=name_map if name_map is not None else {}
    )
    return f"{symbol} {resolved}" if resolved else symbol


def _build_telegram_summary(
    market_light: dict[str, Any],
    stock_rows: list[dict[str, Any]],
    scan_result: dict[str, Any],
    name_map: dict[str, str] | None = None,
    scan_a_result: dict[str, Any] | None = None,
    scan_chip_result: dict[str, Any] | None = None,
    scan_defense_result: dict[str, Any] | None = None,
) -> str:
    """組合極精簡 Telegram 行動通知（含觸發訊號與 4 模式海選精選）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    lines = [
        f"📅 【{today} 台股盤後行動快報】",
        f"{market_light['emoji']} 大盤：{market_light['light']}（水位上限 {market_light['max_position_pct']}）",
        "",
        "🎯 【個人清單觸發訊號】",
    ]

    triggered = [r for r in stock_rows if r.get("signals")]
    if triggered:
        for r in triggered:
            sig_text = "、".join(r["signals"])
            label = _format_symbol_label(r["symbol"], r.get("name"), name_map)
            lines.append(
                f"• {label} 收 {r['close']}｜{sig_text}｜2ATR停損 {r['stop_loss_2atr']}"
            )
    else:
        lines.append("• 今日個人清單無新觸發買賣轉折訊號")

    lines.append("\n🔥 【全市場海選：策略 B 底部反轉】")
    buy_zone = scan_result.get("buy_zone", [])
    watch_zone = scan_result.get("watch_zone", [])
    if buy_zone:
        for item in buy_zone:
            label = _format_symbol_label(item["symbol"], item.get("name"), name_map)
            lines.append(
                f"• [買進區] {label} 收 {item['close']}｜停損 {item['stop_loss_2atr']}"
            )
    if watch_zone:
        for item in watch_zone[:5]:
            label = _format_symbol_label(item["symbol"], item.get("name"), name_map)
            lines.append(f"• [觀察區] {label} 收 {item['close']}")
    if not buy_zone and not watch_zone:
        lines.append("• 今日無符合策略 B 條件標的")

    lines.append("\n📈 【全市場海選：策略 A 強勢起漲】")
    a_matches = (scan_a_result or {}).get("matches", [])
    if a_matches:
        for item in a_matches[:5]:
            label = _format_symbol_label(item["symbol"], item.get("name"), name_map)
            lines.append(
                f"• {label} 收 {item['close']}｜停損 {item['stop_loss_2atr']}"
            )
        if len(a_matches) > 5:
            lines.append(f"  （共 {len(a_matches)} 檔，完整清單請見 Email 報表或 /scan）")
    else:
        lines.append("• 今日無符合策略 A 條件標的")

    if scan_chip_result is not None:
        lines.append("\n💎 【全市場海選：籌碼吸籌】")
        chip_matches = scan_chip_result.get("matches", [])
        if chip_matches:
            for item in chip_matches[:5]:
                label = _format_symbol_label(item["symbol"], item.get("name"), name_map)
                lines.append(
                    f"• {label} 收 {item['close']}｜停損 {item['stop_loss_2atr']}"
                )
            if len(chip_matches) > 5:
                lines.append(f"  （共 {len(chip_matches)} 檔，完整清單請見 Email 報表或 /scan）")
        else:
            lines.append("• 今日無符合籌碼吸籌條件標的")

    if scan_defense_result is not None:
        lines.append("\n🛡️ 【全市場海選：紅燈防禦（高殖利率低PE）】")
        def_matches = scan_defense_result.get("matches", [])
        if def_matches:
            for item in def_matches[:5]:
                label = _format_symbol_label(item["symbol"], item.get("name"), name_map)
                pe_txt = f"PE {item['pe']}" if item.get("pe") is not None else "PE -"
                yld_txt = (
                    f"殖利率 {item['yield_pct']}%"
                    if item.get("yield_pct") is not None
                    else "殖利率 -"
                )
                lines.append(f"• {label} 收 {item['close']}｜{pe_txt}｜{yld_txt}")
            if len(def_matches) > 5:
                lines.append(f"  （共 {len(def_matches)} 檔，完整清單請見 Email 報表或 /scan）")
        else:
            lines.append("• 今日無符合紅燈防禦條件標的")

    return "\n".join(lines)


async def _push_telegram_message(chat_id: str, text: str) -> None:
    """使用 Telegram Bot 非同步發送通知給指定用戶。"""
    if not config.TELEGRAM_BOT_TOKEN:
        logger.warning("未設定 TELEGRAM_BOT_TOKEN，略過 Telegram 推播。")
        return
    bot = Bot(token=config.TELEGRAM_BOT_TOKEN)
    await bot.send_message(chat_id=chat_id, text=text)


def run_daily_job() -> None:
    """執行每日 16:40 完整盤後分析與雙軌推播流程。"""
    logger.info("開始執行每日盤後運算排程...")
    user_store.ensure_admin_user()

    market_light = strategy_core.evaluate_market_light()
    name_map = strategy_core.fetch_stock_name_map()
    scan_result = market_scanner.scan_market(mode="B")
    scan_a_result = market_scanner.scan_market(mode="A")
    scan_chip_result = market_scanner.scan_market(mode="chip")
    scan_defense_result = market_scanner.scan_market(mode="defense")
    approved_users = user_store.get_all_approved_users()

    # 快取單股運算結果，避免多位用戶追蹤同一檔股票時重複請求 API
    stock_cache: dict[str, dict[str, Any]] = {}

    for chat_id, user_info in approved_users.items():
        watchlist: list[str] = user_info.get("watchlist", [])
        stock_rows: list[dict[str, Any]] = []
        for sym in watchlist:
            if sym not in stock_cache:
                stock_cache[sym] = strategy_core.analyze_stock(
                    sym, include_tdcc=True, name_map=name_map
                )
            stock_rows.append(stock_cache[sym])

        # 軌道 1：Telegram 精簡行動通知
        summary_text = _build_telegram_summary(
            market_light,
            stock_rows,
            scan_result,
            name_map=name_map,
            scan_a_result=scan_a_result,
            scan_chip_result=scan_chip_result,
            scan_defense_result=scan_defense_result,
        )
        try:
            asyncio.run(_push_telegram_message(chat_id, summary_text))
        except Exception as exc:
            logger.error("Telegram 推播給 %s 失敗：%s", chat_id, exc)

        # 軌道 2：完整 Excel 日報表 Email 寄送（依用戶偏好決定是否寄送與是否含海選分頁）
        prefs = user_store.get_user_preferences(chat_id)
        email_addr = str(user_info.get("email", "")).strip()
        if prefs["send_email"] and email_addr:
            include_scans = prefs["include_scan_sheets"]
            excel_path = generate_daily_excel(
                chat_id,
                market_light,
                stock_rows,
                scan_result,
                name_map=name_map,
                scan_a_result=scan_a_result,
                scan_chip_result=scan_chip_result,
                scan_defense_result=scan_defense_result,
                include_scan_sheets=include_scans,
            )
            today = datetime.now().strftime("%Y-%m-%d")
            scope_desc = (
                "個人觀察清單（含策略 A／B 獨立燈號）、策略完整說明，以及全市場 4 模式海選（策略 A／B、籌碼吸籌、紅燈防禦）"
                if include_scans
                else "個人觀察清單（含策略 A／B 獨立燈號）與策略完整說明"
            )
            send_report_email(
                to_email=email_addr,
                subject=f"[{today}] 台股波段策略完整盤後日報表",
                body=(
                    f"您好 {user_info.get('nickname', '')}：\n\n"
                    f"今日大盤紅綠燈：{market_light['emoji']} {market_light['light']}\n"
                    f"說明：{market_light['description']}\n\n"
                    f"附件為您{scope_desc} Excel 報表。"
                ),
                attachment_path=excel_path,
            )

    logger.info("每日盤後運算排程執行完畢。")


def main() -> None:
    """排程主程式進入點（支援 --now 立即執行一次或啟動 16:40 Cron 排程）。"""
    parser = argparse.ArgumentParser(description="台股波段策略每日排程主程式")
    parser.add_argument("--now", action="store_true", help="立即執行一次盤後分析任務")
    args = parser.parse_args()

    if args.now:
        run_daily_job()
        return

    scheduler = BlockingScheduler(timezone=config.TIMEZONE)
    trigger = CronTrigger(
        day_of_week="mon-fri",
        hour=config.SCHEDULE_HOUR,
        minute=config.SCHEDULE_MINUTE,
        timezone=config.TIMEZONE,
    )
    scheduler.add_job(run_daily_job, trigger=trigger, id="daily_tw_swing_job")
    logger.info(
        "每日排程已啟動，將於週一至週五 %02d:%02d（%s）自動執行。",
        config.SCHEDULE_HOUR,
        config.SCHEDULE_MINUTE,
        config.TIMEZONE,
    )
    scheduler.start()


if __name__ == "__main__":
    main()
