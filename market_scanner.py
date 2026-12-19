"""
全市場多模式漏斗海選與分析師體檢模組。

支援四種海選模式：
- B：底部爆量反轉（9KD < 20 爆量 2 倍 ＋ 千張大戶連 4 週增）
- A：強勢順勢起漲（站上 20 日線 ＋ 5RSI>10RSI ＋ MACD 轉強 ＋ 量 > 5 日均量）
- chip：籌碼吸籌突破（站上 20 日線且月線上彎 ＋ 大戶連增且散戶連減）
- defense：紅燈防禦（殖利率 >= 4.5% ＋ 0 < PE <= 15 ＋ 站上 60 日季線）

並為每檔通過篩選的標的附上分析師 4 項體檢標籤：
1. 位階（季線上／季線下）
2. 乖離警示（5日乖離 > 5% 或 20日乖離 > 12%）
3. 估值（本益比 PE / 殖利率 %）
4. 法人動向（最新一日三大法人淨買賣超張數）
"""

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any

import pandas as pd
import requests

import config
import strategy_core

TWSE_DAILY_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_DAILY_URL = (
    "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
)


def fetch_liquid_market_candidates(min_daily_lots: int = 1000) -> list[str]:
    """從證交所與櫃買中心 OpenAPI 取得達標台股代碼（直接帶入 .TW / .TWO 後綴）。"""
    candidates: list[str] = []

    try:
        resp = requests.get(TWSE_DAILY_URL, timeout=15)
        resp.raise_for_status()
        for item in resp.json():
            code = str(item.get("Code", "")).strip()
            vol_str = str(item.get("TradeVolume", "0")).replace(",", "")
            if len(code) == 4 and code.isdigit() and vol_str.isdigit():
                if int(vol_str) >= min_daily_lots * 1000:
                    candidates.append(f"{code}.TW")
    except Exception:
        pass

    try:
        resp = requests.get(TPEX_DAILY_URL, timeout=15)
        resp.raise_for_status()
        for item in resp.json():
            code = str(item.get("SecuritiesCompanyCode", "")).strip()
            vol_str = str(item.get("TradingShares", "0")).replace(",", "")
            if len(code) == 4 and code.isdigit() and vol_str.isdigit():
                if int(vol_str) >= min_daily_lots * 1000:
                    candidates.append(f"{code}.TWO")
    except Exception:
        pass

    if not candidates:
        return list(config.DEFAULT_ADMIN_SYMBOLS)

    return sorted(set(candidates))


def _attach_analyst_tags(
    base_item: dict[str, Any],
    df: pd.DataFrame,
    val_map: dict[str, dict[str, float | None]],
    inst_map: dict[str, int],
) -> dict[str, Any]:
    """為海選標的加上位階、乖離、估值（PE/殖利率）與三大法人體檢標籤。"""
    latest = df.iloc[-1]
    close_p = float(latest["Close"])
    ma5 = float(latest["MA5"])
    ma20 = float(latest["MA20"])
    ma60 = float(latest["MA60"]) if not pd.isna(latest["MA60"]) else None

    position = "季線上" if (ma60 is not None and close_p >= ma60) else "季線下"
    bias5 = ((close_p - ma5) / ma5 * 100.0) if ma5 else 0.0
    bias20 = ((close_p - ma20) / ma20 * 100.0) if ma20 else 0.0
    bias_warn = "⚠️乖離偏高" if (bias5 > 5.0 or bias20 > 12.0) else "正常"

    sym = base_item["symbol"]
    val_info = val_map.get(sym, {})
    base_item.update(
        {
            "position": position,
            "bias_warn": bias_warn,
            "pe": val_info.get("pe"),
            "yield_pct": val_info.get("yield_pct"),
            "inst_lots": inst_map.get(sym),
        }
    )
    return base_item


def _evaluate_candidate_by_mode(
    symbol: str,
    mode: str,
    val_map: dict[str, dict[str, float | None]],
    inst_map: dict[str, int],
    name_map: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """依指定模式檢查單一候選股並回傳附帶體檢標籤的結果。"""
    display_symbol = symbol.split(".", 1)[0]

    # 防禦模式可先依估值快篩，節省大量 K 線下載時間
    if mode == "defense":
        val_info = val_map.get(display_symbol)
        if not val_info:
            return None
        pe = val_info.get("pe")
        yld = val_info.get("yield_pct")
        if pe is None or yld is None or not (0.0 < pe <= 15.0 and yld >= 4.5):
            return None

    days_needed = 110 if mode == "defense" else 100
    df = strategy_core.fetch_adjusted_ohlcv(symbol, days=days_needed)
    df = strategy_core.calculate_indicators(df)
    if df.empty or len(df) < 25:
        return None

    latest = df.iloc[-1]
    prev = df.iloc[-2]
    vol_ma5 = float(latest["Vol_MA5"]) if not pd.isna(latest["Vol_MA5"]) else 0.0
    if vol_ma5 < 1000.0:
        return None

    close_p = float(latest["Close"])
    atr14 = float(latest["ATR14"]) if not pd.isna(latest["ATR14"]) else close_p * 0.03
    stop_loss = strategy_core.compute_stop_loss_price(close_p, atr14)
    idx = len(df) - 1

    item: dict[str, Any] = {
        "symbol": display_symbol,
        "name": strategy_core.get_stock_name(display_symbol, name_map=name_map),
        "close": round(close_p, 2),
        "k": round(float(latest["K"]), 2),
        "d": round(float(latest["D"]), 2),
        "vol_ma5_lots": int(round(vol_ma5)),
        "stop_loss_2atr": stop_loss,
        "zone": "match",
    }

    if mode == "B":
        spike_idx = strategy_core._find_engine_b_spike_idx(df, idx)
        if spike_idx is None:
            return None
        tdcc_df = strategy_core.fetch_tdcc_major_holders(display_symbol, weeks=8)
        if not strategy_core.is_major_holders_increasing_4w(tdcc_df):
            return None

        is_buy_zone = False
        if idx >= 2 and idx > spike_idx:
            is_buy_zone = bool(
                df.iloc[idx]["Close"] > df.iloc[idx]["MA5"]
                and df.iloc[idx - 1]["Close"] > df.iloc[idx - 1]["MA5"]
            )
        item["spike_date"] = df.index[spike_idx].strftime("%Y-%m-%d")
        item["zone"] = "buy" if is_buy_zone else "watch"
        return _attach_analyst_tags(item, df, val_map, inst_map)

    if mode == "A":
        if close_p < float(latest["MA20"]):
            return None
        if not strategy_core._check_engine_a_entry(df, idx):
            return None
        return _attach_analyst_tags(item, df, val_map, inst_map)

    if mode == "chip":
        ma20_cur = float(latest["MA20"])
        ma20_prev = float(prev["MA20"])
        if close_p < ma20_cur or ma20_cur <= ma20_prev:
            return None
        tdcc_df = strategy_core.fetch_tdcc_major_holders(display_symbol, weeks=8)
        if not strategy_core.is_chip_accumulation(tdcc_df):
            return None
        return _attach_analyst_tags(item, df, val_map, inst_map)

    if mode == "defense":
        ma60 = latest["MA60"]
        if pd.isna(ma60) or close_p < float(ma60):
            return None
        return _attach_analyst_tags(item, df, val_map, inst_map)

    return None


def scan_market(
    symbols: list[str] | None = None,
    max_workers: int = 8,
    mode: str = "B",
) -> dict[str, Any]:
    """依指定模式執行全市場海選，回傳分類結果與體檢標籤。

    結果會自動寫入當日快取檔（reports/scan_cache_{mode}_{YYYYMMDD}.json）。
    同一天第二次呼叫直接讀快取，大幅減少重複計算等待時間。
    """
    # ── 嘗試讀取當日共用快取 ────────────────────────────────────────────
    today_str = datetime.now().strftime("%Y%m%d")
    config.ensure_directories()
    cache_path = config.REPORTS_DIR / f"scan_cache_{mode}_{today_str}.json"
    if cache_path.exists():
        try:
            with cache_path.open("r", encoding="utf-8") as fh:
                cached = json.load(fh)
            cached["from_cache"] = True
            return cached
        except Exception:
            # 快取損毀時繼續正常執行
            pass

    candidates = symbols if symbols is not None else fetch_liquid_market_candidates()
    val_map = strategy_core.fetch_market_valuation_map()
    inst_map = strategy_core.fetch_market_institutional_map()
    name_map = strategy_core.fetch_stock_name_map()

    watch_zone: list[dict[str, Any]] = []
    buy_zone: list[dict[str, Any]] = []
    matches: list[dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                _evaluate_candidate_by_mode, sym, mode, val_map, inst_map, name_map
            ): sym
            for sym in candidates
        }
        for future in as_completed(futures):
            try:
                result = future.result()
                if not result:
                    continue
                if mode == "B":
                    if result["zone"] == "buy":
                        buy_zone.append(result)
                    else:
                        watch_zone.append(result)
                else:
                    matches.append(result)
            except Exception:
                continue

    buy_zone.sort(key=lambda x: x["symbol"])
    watch_zone.sort(key=lambda x: x["symbol"])
    if mode == "defense":
        matches.sort(key=lambda x: x.get("yield_pct") or 0.0, reverse=True)
    else:
        matches.sort(key=lambda x: x.get("vol_ma5_lots", 0), reverse=True)

    result: dict[str, Any] = {
        "mode": mode,
        "scanned_count": len(candidates),
        "buy_zone": buy_zone,
        "watch_zone": watch_zone,
        "matches": matches,
        "from_cache": False,
    }

    # ── 寫入當日共用快取 ─────────────────────────────────────────────────
    try:
        with cache_path.open("w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass  # 寫快取失敗不影響正常回傳

    return result
