"""
核心策略運算、多用戶管理與報表生成單元測試。
"""

from pathlib import Path

import numpy as np
import pandas as pd

import openpyxl

import bot_server
import config
import daily_scheduler
import strategy_core
import user_store


def test_config_tax_rate_and_watchlist() -> None:
    """驗證證交稅率判斷與預設 18 檔觀察池數量。"""
    assert config.get_tax_rate("0050") == 0.001
    assert config.get_tax_rate("00981A") == 0.001
    assert config.get_tax_rate("2330") == 0.003
    assert len(config.DEFAULT_ADMIN_SYMBOLS) == 18


def test_user_store_isolation(tmp_path: Path, monkeypatch) -> None:
    """驗證多用戶註冊、審核與個人清單隔離機制。"""
    temp_users_file = tmp_path / "users_data.json"
    monkeypatch.setattr(config, "USERS_DATA_PATH", temp_users_file)

    user_store.register_pending_user("1001", "王小明", "小明", "a@test.com")
    assert not user_store.is_approved("1001")

    ok, _ = user_store.add_symbol("1001", "2330")
    assert not ok  # 未開通前應鎖定操作

    user_store.set_user_status("1001", "approved")
    assert user_store.is_approved("1001")

    ok, _ = user_store.add_symbol("1001", "2330")
    assert ok
    assert user_store.list_symbols("1001") == ["2330"]

    # 確認其他用戶不會看到 1001 的清單
    user_store.register_pending_user("1002", "李小華", "小華", "b@test.com")
    user_store.set_user_status("1002", "approved")
    assert user_store.list_symbols("1002") == []


def test_indicators_and_stop_loss_cap() -> None:
    """驗證技術指標計算與 2 倍 ATR 停損 8% 天花板限制。"""
    dates = pd.date_range("2026-01-01", periods=70, freq="B")
    close = np.linspace(100.0, 120.0, 70)
    df = pd.DataFrame(
        {
            "Open": close - 0.5,
            "High": close + 1.5,
            "Low": close - 1.5,
            "Close": close,
            "Volume": np.full(70, 2_000_000.0),
            "Volume_Lots": np.full(70, 2000.0),
        },
        index=dates,
    )
    out = strategy_core.calculate_indicators(df)
    for col in ["MA5", "MA10", "MA20", "MA60", "RSI5", "RSI10", "MACD_Hist", "K", "D", "ATR14"]:
        assert col in out.columns
        assert not pd.isna(out[col].iloc[-1])

    # 測試 2 倍 ATR 超過 8% 時，停損應限制在 -8%
    assert strategy_core.compute_stop_loss_price(100.0, 10.0) == 92.0
    assert strategy_core.compute_stop_loss_price(100.0, 2.0) == 96.0


def test_tdcc_4w_increasing() -> None:
    """驗證集保千張大戶連續 4 週遞增判斷邏輯。"""
    inc_df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=5, freq="W"),
            "percent": [50.1, 50.5, 51.0, 51.4, 52.0],
        }
    )
    flat_df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=5, freq="W"),
            "percent": [50.1, 50.5, 50.4, 51.4, 52.0],
        }
    )
    assert strategy_core.is_major_holders_increasing_4w(inc_df) is True
    assert strategy_core.is_major_holders_increasing_4w(flat_df) is False


def test_chip_accumulation() -> None:
    """驗證籌碼吸籌（千張大戶連增＋散戶連減）判斷邏輯。"""
    acc_df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=4, freq="W"),
            "percent": [40.0, 41.0, 42.0, 43.0],
            "retail_pct": [25.0, 24.5, 24.0, 23.2],
        }
    )
    bad_df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=4, freq="W"),
            "percent": [40.0, 41.0, 42.0, 43.0],
            "retail_pct": [25.0, 25.5, 26.0, 26.5],
        }
    )
    assert strategy_core.is_chip_accumulation(acc_df) is True
    assert strategy_core.is_chip_accumulation(bad_df) is False


def test_stock_name_lookup() -> None:
    """驗證股名對照查詢（含自訂 map 與內建備援對照表）。"""
    assert strategy_core.get_stock_name("2330", name_map={}) == "台積電"
    assert strategy_core.get_stock_name("2330.TW", name_map={}) == "台積電"
    assert strategy_core.get_stock_name("0050", name_map={}) == "元大台灣50"
    assert strategy_core.get_stock_name(
        "9999", name_map={"9999": "測試股"}
    ) == "測試股"


def test_signal_tiering_just_broke_vs_rebound_and_weak() -> None:
    """驗證『剛跌破20日線』與『月線下反彈／弱勢整理』分層訊號判讀。"""
    dates = pd.date_range("2026-01-01", periods=65, freq="B")
    # 構造前 64 天穩定走高，最後一天跳空跌破 20 日線的資料
    closes = np.concatenate([np.full(64, 100.0), [90.0]])
    df = pd.DataFrame(
        {
            "Open": closes,
            "High": closes + 1.0,
            "Low": closes - 1.0,
            "Close": closes,
            "Volume": np.full(65, 2_000_000.0),
            "Volume_Lots": np.full(65, 2000.0),
        },
        index=dates,
    )
    ind = strategy_core.calculate_indicators(df)
    pos, trigger, d_light, d_status = strategy_core._classify_ma_position_and_status(
        ind, len(ind) - 1, "2330"
    )
    assert pos == "月線與季線下整理"
    assert trigger == "🚨 剛跌破20日線(建議全數出清)"
    assert d_light == "red"
    assert d_status == "● 紅燈｜剛跌破20日線(建議全數出清)"

    # 構造早已位於 20 日線下，但今日強彈站上 5 日線的資料（如 00981A / 0050）
    rebound_closes = np.concatenate(
        [np.full(45, 120.0), np.full(14, 108.0), np.full(5, 95.0), [98.0]]
    )
    df_reb = pd.DataFrame(
        {
            "Open": rebound_closes - 0.5,
            "High": rebound_closes + 1.0,
            "Low": rebound_closes - 1.0,
            "Close": rebound_closes,
            "Volume": np.full(65, 2_000_000.0),
            "Volume_Lots": np.full(65, 2000.0),
        },
        index=dates,
    )
    ind_reb = strategy_core.calculate_indicators(df_reb)
    pos_r, trig_r, light_r, status_r = strategy_core._classify_ma_position_and_status(
        ind_reb, len(ind_reb) - 1, "0050"
    )
    assert pos_r == "月線與季線下整理"
    assert trig_r is None
    assert light_r == "yellow"
    assert status_r == "● 黃燈｜月線下反彈(觀察站回20日線)"

    # 構造持續位於 20 日線下走弱，區分一般個股與 ETF 提示語氣
    weak_closes = np.linspace(120.0, 90.0, 65)
    df_weak = pd.DataFrame(
        {
            "Open": weak_closes + 0.5,
            "High": weak_closes + 1.0,
            "Low": weak_closes - 1.0,
            "Close": weak_closes,
            "Volume": np.full(65, 2_000_000.0),
            "Volume_Lots": np.full(65, 2000.0),
        },
        index=dates,
    )
    ind_weak = strategy_core.calculate_indicators(df_weak)
    _, trig_stk, light_stk, status_stk = strategy_core._classify_ma_position_and_status(
        ind_weak, len(ind_weak) - 1, "2330"
    )
    _, trig_etf, light_etf, status_etf = strategy_core._classify_ma_position_and_status(
        ind_weak, len(ind_weak) - 1, "0050"
    )
    assert trig_stk is None
    assert trig_etf is None
    assert light_stk == "red"
    assert light_etf == "red"
    assert status_stk == "● 紅燈｜月線下弱勢(空手觀望)"
    assert status_etf == "● 紅燈｜月線下整理(ETF觀望／評估)"


def test_generate_daily_excel(tmp_path: Path, monkeypatch) -> None:
    """驗證每日精簡 4 分頁 Excel 報表生成（含燈號底色、日期置頂、策略 A/B 分欄）。"""
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path)
    market_light = {
        "light": "綠燈",
        "emoji": "🟢",
        "close": 23000.0,
        "ma20": 22500.0,
        "ma60": 22000.0,
        "max_position_pct": "80%～100%",
    }
    stock_rows = [
        {
            "symbol": "2330",
            "name": "台積電",
            "date": "2026-11-26",
            "close": 1000.0,
            "change_pct": 1.5,
            "volume_lots": 35000,
            "rsi5": 65.0,
            "rsi10": 58.0,
            "macd_hist": 1.2,
            "k": 72.0,
            "d": 65.0,
            "atr14": 20.0,
            "atr_pct": 2.0,
            "stop_loss_2atr": 960.0,
            "volatility_tag": "中波動波段",
            "tax_rate_pct": 0.3,
            "ma_position": "站上月線與季線",
            "defense_light": "green",
            "defense_status": "● 綠燈｜站上月季線(安全續抱)",
            "strategy_a_light": "green",
            "strategy_a_status": "● 綠燈｜買進(40%試單)",
            "strategy_b_light": "none",
            "strategy_b_status": "未觸發",
            "signals": ["引擎A買進(40%試單)"],
            "status_note": "引擎A買進(40%試單)",
        }
    ]
    scan_b = {"buy_zone": [], "watch_zone": []}
    scan_a = {"matches": []}
    scan_chip = {
        "matches": [
            {
                "symbol": "2317",
                "name": "鴻海",
                "close": 210.0,
                "k": 65.0,
                "d": 58.0,
                "vol_ma5_lots": 45000,
                "stop_loss_2atr": 198.0,
                "position": "季線上",
                "bias_warn": "正常",
                "pe": 14.2,
                "yield_pct": 3.5,
                "inst_lots": 1200,
            }
        ]
    }
    scan_defense = {
        "matches": [
            {
                "symbol": "2886",
                "name": "兆豐金",
                "close": 40.5,
                "k": 55.0,
                "d": 52.0,
                "vol_ma5_lots": 18000,
                "stop_loss_2atr": 39.0,
                "position": "季線上",
                "bias_warn": "正常",
                "pe": 12.8,
                "yield_pct": 4.9,
                "inst_lots": 800,
            }
        ]
    }
    out_path = daily_scheduler.generate_daily_excel(
        "1001",
        market_light,
        stock_rows,
        scan_b,
        scan_a_result=scan_a,
        scan_chip_result=scan_chip,
        scan_defense_result=scan_defense,
    )
    assert out_path.exists()

    wb = openpyxl.load_workbook(out_path)
    assert wb.sheetnames == [
        "個人清單日報",
        "策略與燈號說明",
        "海選_策略A強勢起漲",
        "海選_策略B底部反轉",
        "海選_籌碼吸籌",
        "海選_紅燈防禦",
    ]
    ws5 = wb["海選_籌碼吸籌"]
    assert ws5["A2"].value == "2317"
    assert ws5["B2"].value == "鴻海"
    ws6 = wb["海選_紅燈防禦"]
    assert ws6["A2"].value == "2886"
    assert ws6["K2"].value == 4.9
    ws1 = wb["個人清單日報"]
    assert ws1["B1"].value == "● 綠燈"
    assert ws1["A3"].value == "日期"
    assert ws1["B3"].value == "2026-11-26"
    headers1 = [cell.value for cell in ws1[4]]
    assert headers1[:5] == [
        "代號",
        "股名",
        "防守燈號(出場/位階)",
        "策略A(順勢起漲)",
        "策略B(底部反轉)",
    ]
    assert ws1["B5"].value == "台積電"
    assert ws1["D5"].value == "● 綠燈｜買進(40%試單)"
    assert ws1["D5"].fill.start_color.rgb.endswith("E2EFDA")


def test_bot_start_menu_and_guide() -> None:
    """驗證 /start 歡迎選單文字、4 顆快捷按鈕與策略說明產生邏輯。"""
    text = bot_server._build_start_text(
        {"nickname": "小明", "watchlist": ["2330", "0050"], "email": "a@test.com"}
    )
    assert "小明" in text
    assert "/report" in text
    assert "4 模式" in text

    kb = bot_server._build_start_keyboard()
    callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert callbacks == ["menu:report", "menu:scan", "menu:list", "menu:guide"]

    guide = bot_server._build_guide_text()
    assert "策略 A" in guide and "策略 B" in guide


def test_build_telegram_summary_with_chip_and_defense() -> None:
    """驗證 Telegram 盤後快報整合籌碼吸籌與紅燈防禦輸出。"""
    market_light = {
        "emoji": "🔴",
        "light": "紅燈",
        "max_position_pct": "保留現金",
    }
    text = daily_scheduler._build_telegram_summary(
        market_light=market_light,
        stock_rows=[],
        scan_result={"buy_zone": [], "watch_zone": []},
        scan_a_result={"matches": []},
        scan_chip_result={
            "matches": [
                {
                    "symbol": "2317",
                    "name": "鴻海",
                    "close": 210.0,
                    "stop_loss_2atr": 198.0,
                }
            ]
        },
        scan_defense_result={
            "matches": [
                {
                    "symbol": "2886",
                    "name": "兆豐金",
                    "close": 40.5,
                    "pe": 12.8,
                    "yield_pct": 4.9,
                }
            ]
        },
    )
    assert "籌碼吸籌" in text
    assert "2317 鴻海" in text
    assert "紅燈防禦" in text
    assert "2886 兆豐金" in text


def test_run_backtest_odd_lot_and_market_filter(monkeypatch) -> None:
    """驗證高價股零股備援與大盤紅燈過濾、策略 A 月線濾網。"""
    dates = pd.bdate_range("2026-01-01", periods=140)
    # 先盤整壓低，再轉強起漲觸發策略 A，最後跌破 20 日線出場
    closes = np.concatenate(
        [
            np.full(85, 1500.0),
            np.linspace(1500.0, 1400.0, 15),
            np.linspace(1410.0, 1560.0, 10),
            np.linspace(1560.0, 1650.0, 10),
            np.linspace(1640.0, 1420.0, 20),
        ]
    )
    vols = np.linspace(1_500_000.0, 6_000_000.0, 140)
    stock_df = pd.DataFrame(
        {
            "Open": closes - 2.0,
            "High": closes + 10.0,
            "Low": closes - 10.0,
            "Close": closes,
            "Volume": vols,
            "Volume_Lots": vols / 1000.0,
        },
        index=dates,
    )

    # 綠燈大盤（穩步上揚）
    mkt_green = pd.DataFrame(
        {
            "Open": np.linspace(20000.0, 23000.0, 140),
            "High": np.linspace(20050.0, 23050.0, 140),
            "Low": np.linspace(19950.0, 22950.0, 140),
            "Close": np.linspace(20000.0, 23000.0, 140),
            "Volume": np.full(140, 3_000_000.0),
            "Volume_Lots": np.full(140, 3000.0),
        },
        index=dates,
    )
    # 紅燈大盤（持續下跌破季線且季線下彎）
    mkt_red = pd.DataFrame(
        {
            "Open": np.linspace(23000.0, 18000.0, 140),
            "High": np.linspace(23050.0, 18050.0, 140),
            "Low": np.linspace(22950.0, 17950.0, 140),
            "Close": np.linspace(23000.0, 18000.0, 140),
            "Volume": np.full(140, 3_000_000.0),
            "Volume_Lots": np.full(140, 3000.0),
        },
        index=dates,
    )

    monkeypatch.setattr(
        strategy_core,
        "fetch_adjusted_ohlcv",
        lambda sym, days=180: mkt_green.copy() if sym == "^TWII" else stock_df.copy(),
    )
    res_green = strategy_core.run_backtest("2330", months=3, strategy="A")
    assert "error" not in res_green
    assert res_green["odd_lot_used"] is True
    assert res_green["market_filter_applied"] is True
    assert res_green["total_trades"] >= 1
    assert "零股" in res_green["note"]

    # 切換大盤為紅燈，應完全禁止新開倉
    monkeypatch.setattr(
        strategy_core,
        "fetch_adjusted_ohlcv",
        lambda sym, days=180: mkt_red.copy() if sym == "^TWII" else stock_df.copy(),
    )
    res_red = strategy_core.run_backtest("2330", months=3, strategy="A")
    assert "error" not in res_red
    assert res_red["total_trades"] == 0


def test_user_preferences_and_auto_approve(tmp_path: Path, monkeypatch) -> None:
    """驗證全面開放自動開通與個人化日報表偏好設定。"""
    monkeypatch.setattr(config, "USERS_DATA_PATH", tmp_path / "users.json")
    rec = user_store.register_pending_user(
        "9001", "王大明", "大明", "daming@test.com", auto_approve=True
    )
    assert rec["status"] == "approved"
    assert user_store.is_approved("9001") is True

    prefs = user_store.get_user_preferences("9001")
    assert prefs == {"send_email": True, "include_scan_sheets": True}

    ok, updated = user_store.set_user_preferences(
        "9001", send_email=False, include_scan_sheets=False
    )
    assert ok is True
    assert updated == {"send_email": False, "include_scan_sheets": False}
    assert "9001" in user_store.get_all_users()


def test_generate_daily_excel_without_scan_sheets(tmp_path: Path, monkeypatch) -> None:
    """驗證關閉海選分頁偏好時僅產出 2 分頁 Excel 報表。"""
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path)
    market_light = {"light": "綠燈", "close": 23000.0, "ma20": 22500.0, "ma60": 22000.0, "max_position_pct": "100%"}
    out_path = daily_scheduler.generate_daily_excel(
        "1002",
        market_light,
        [],
        {"buy_zone": [], "watch_zone": []},
        include_scan_sheets=False,
    )
    wb = openpyxl.load_workbook(out_path)
    assert wb.sheetnames == ["個人清單日報", "策略與燈號說明"]


def test_admin_panel_and_prefs_helpers(tmp_path: Path, monkeypatch) -> None:
    """驗證 /admin 控制面板（不含審核操作）與 /prefs 介面產生邏輯。"""
    monkeypatch.setattr(config, "USERS_DATA_PATH", tmp_path / "users.json")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(config, "ADMIN_TELEGRAM_ID", "777")
    user_store.register_pending_user(
        "777", "管理員", "Admin", "admin@test.com", auto_approve=True
    )

    assert bot_server._is_admin("777") is True
    assert bot_server._is_admin("888") is False

    admin_text, admin_kb = bot_server._build_admin_panel()
    assert "管理員控制面板" in admin_text
    callbacks = [btn.callback_data for row in admin_kb.inline_keyboard for btn in row]
    assert callbacks == ["admin:users", "admin:run_daily", "admin:clear_cache", "menu:home"]

    users_text = bot_server._format_admin_users_list()
    assert "Admin" in users_text

    prefs_text, prefs_kb = bot_server._build_prefs_panel("777")
    assert "個人化日報表偏好" in prefs_text
    pref_cbs = [btn.callback_data for row in prefs_kb.inline_keyboard for btn in row]
    assert "prefs:toggle_email" in pref_cbs
    assert "prefs:toggle_scan" in pref_cbs


def test_health_server_and_run_daily_auth(monkeypatch) -> None:
    """驗證 Render /health 保活與 /run-daily Token 驗證及背景觸發。"""
    import json
    import urllib.error
    import urllib.request

    triggered = []
    monkeypatch.setattr(config, "CRON_SECRET", "test-secret-123")
    monkeypatch.setattr(
        daily_scheduler,
        "run_daily_job",
        lambda: triggered.append(True),
    )

    server = bot_server.start_health_server(0)
    port = server.server_address[1]
    try:
        # 1. /health 回傳 200
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["status"] == "ok"

        # 2. 無 token 或錯誤 token 回傳 403
        for url in (
            f"http://127.0.0.1:{port}/run-daily",
            f"http://127.0.0.1:{port}/run-daily?token=wrong",
        ):
            try:
                urllib.request.urlopen(url, timeout=5)
                assert False, "預期應回傳 403 Forbidden"
            except urllib.error.HTTPError as err:
                assert err.code == 403

        # 3. 正確 token 回傳 202 並於背景執行
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/run-daily?token=test-secret-123", timeout=5
        ) as resp:
            assert resp.status == 202
            data = json.loads(resp.read().decode("utf-8"))
            assert data["status"] in ("started", "already_running")
    finally:
        server.shutdown()
        server.server_close()

    assert triggered == [True]


def test_format_scan_report_includes_stock_name(monkeypatch) -> None:
    """驗證 /scan 海選報告顯示慣用中文股名（含舊快取缺少 name 欄位時自動補查）。"""
    monkeypatch.setattr(
        strategy_core,
        "fetch_stock_name_map",
        lambda: {"2618": "長榮航", "2454": "聯發科"},
    )
    light = {"emoji": "🟢", "light": "綠燈", "max_position_pct": "80%～100%"}
    scan_res = {
        "scanned_count": 500,
        "buy_zone": [],
        "watch_zone": [],
        "matches": [
            {
                "symbol": "2618",
                "name": "長榮航",
                "close": 47.65,
                "stop_loss_2atr": 43.84,
                "position": "季線上",
                "bias_warn": "⚠️乖離偏高",
                "pe": 9.16,
                "yield_pct": 4.44,
                "inst_lots": 8246,
            },
            {
                "symbol": "2454",
                "close": 1350.0,
                "stop_loss_2atr": 1242.0,
                "position": "季線下",
                "bias_warn": "正常",
                "pe": 20.0,
                "yield_pct": 3.0,
                "inst_lots": 100,
            },
        ],
    }
    text = bot_server._format_scan_report("A", light, scan_res, from_cache=True)
    assert "2618 長榮航 收 47.65" in text
    assert "2454 聯發科 收 1350.0" in text
