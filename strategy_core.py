"""
核心策略運算與回測引擎模組。

負責抓取台股還原股價（Adjusted Close）、集保千張大戶資料與三大法人買賣超，
計算 RSI、MACD、9 日 KD、均線與 14 日 ATR 等技術指標，並執行：
1. 大盤水位紅綠燈評估
2. 引擎 A（順勢波段）與引擎 B（底部反轉）盤後訊號掃描
3. 3 個月／6 個月單股歷史回測（含交易稅費、隔日開盤防呆、動態停損與移動停利）
"""

from datetime import datetime, timedelta
from io import StringIO
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from typing import Any

import certifi
import numpy as np
import pandas as pd
import requests


def _ensure_ascii_ca_bundle() -> None:
    """若專案路徑含非 ASCII 字元，將 CA 憑證複製至純英文暫存路徑，避免 curl_cffi 失敗。"""
    ca_path = Path(certifi.where())
    ca_str = str(ca_path)
    if ca_str.isascii():
        return

    temp_ca = Path(tempfile.gettempdir()) / "tw_swing_cacert.pem"
    if not temp_ca.exists() or temp_ca.stat().st_size != ca_path.stat().st_size:
        shutil.copy2(ca_path, temp_ca)
    os.environ.setdefault("CURL_CA_BUNDLE", str(temp_ca))
    os.environ.setdefault("SSL_CERT_FILE", str(temp_ca))


_ensure_ascii_ca_bundle()
import yfinance as yf  # noqa: E402

import config  # noqa: E402

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
_CACHE_TTL_SECONDS = 900.0  # 15 分鐘記憶體快取
_CACHE_LOCK = threading.Lock()
_OHLCV_CACHE: dict[str, tuple[float, int, pd.DataFrame]] = {}
_TDCC_CACHE: dict[str, tuple[float, int, pd.DataFrame]] = {}
_VALUATION_CACHE: tuple[float, dict[str, dict[str, float]]] | None = None
_INST_CACHE: tuple[float, dict[str, int]] | None = None
_NAME_CACHE: tuple[float, dict[str, str]] | None = None

# 常用／新型 ETF 等備援股名對照（避免 OpenAPI 未收錄或離線時空白）
_BUILTIN_STOCK_NAMES: dict[str, str] = {
    "2330": "台積電",
    "6285": "啟碁",
    "3231": "緯創",
    "2834": "臺企銀",
    "2812": "台中銀",
    "2886": "兆豐金",
    "2851": "中再保",
    "2883": "凱基金",
    "2891": "中信金",
    "2885": "元大金",
    "0050": "元大台灣50",
    "0056": "元大高股息",
    "00878": "國泰永續高股息",
    "00903": "富邦元宇宙",
    "00919": "群益台灣精選高息",
    "00929": "復華台灣科技優息",
    "00981A": "主動統一台股增長",
    "00988A": "主動統一全球創新",
}


def _resolve_yf_tickers(symbol: str) -> list[str]:
    """將台股代號轉換為 yfinance 查詢代碼清單（依序嘗試上市與上櫃）。"""
    clean = symbol.strip().upper()
    if clean.startswith("^") or clean.endswith(".TW") or clean.endswith(".TWO"):
        return [clean]
    return [f"{clean}.TW", f"{clean}.TWO"]


def _normalize_yf_df(raw_df: pd.DataFrame) -> pd.DataFrame:
    """正規化 yfinance 回傳的 DataFrame 欄位並確保成交量換算為張數。"""
    if raw_df is None or raw_df.empty:
        return pd.DataFrame()

    df = raw_df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    required_cols = ["Open", "High", "Low", "Close", "Volume"]
    if not all(col in df.columns for col in required_cols):
        return pd.DataFrame()

    df = df[required_cols].dropna().copy()
    df["Volume_Lots"] = df["Volume"] / 1000.0
    return df


def fetch_adjusted_ohlcv(symbol: str, days: int = 200) -> pd.DataFrame:
    """抓取指定標的的還原日線 OHLCV 資料，內建 15 分鐘快取、重試與備援。"""
    clean_key = symbol.strip().upper()
    now_ts = time.time()
    with _CACHE_LOCK:
        cached = _OHLCV_CACHE.get(clean_key)
        if cached and (now_ts - cached[0]) < _CACHE_TTL_SECONDS and cached[1] >= days:
            cutoff = pd.Timestamp.now() - pd.Timedelta(days=days)
            df_cached = cached[2]
            return df_cached[df_cached.index >= cutoff].copy()

    end_dt = datetime.now() + timedelta(days=1)
    start_dt = end_dt - timedelta(days=days)
    start_str = start_dt.strftime("%Y-%m-%d")
    end_str = end_dt.strftime("%Y-%m-%d")

    for ticker in _resolve_yf_tickers(symbol):
        for attempt in range(2):
            try:
                raw = yf.download(
                    ticker,
                    start=start_str,
                    end=end_str,
                    auto_adjust=True,
                    progress=False,
                    threads=False,
                )
                df = _normalize_yf_df(raw)
                if not df.empty:
                    with _CACHE_LOCK:
                        _OHLCV_CACHE[clean_key] = (time.time(), days, df.copy())
                    return df
            except Exception:
                pass

            # yf.download 失敗或回傳空時，改以 Ticker.history 備援
            try:
                hist = yf.Ticker(ticker).history(
                    start=start_str,
                    end=end_str,
                    auto_adjust=True,
                )
                df = _normalize_yf_df(hist)
                if not df.empty:
                    with _CACHE_LOCK:
                        _OHLCV_CACHE[clean_key] = (time.time(), days, df.copy())
                    return df
            except Exception:
                pass

            if attempt == 0:
                time.sleep(0.5)

    return pd.DataFrame()


def _fetch_finmind_dataset(
    dataset: str,
    symbol: str,
    start_date: str,
) -> pd.DataFrame:
    """向 FinMind API 請求指定資料集。"""
    params: dict[str, str] = {
        "dataset": dataset,
        "data_id": symbol.strip().upper(),
        "start_date": start_date,
    }
    if config.FINMIND_API_TOKEN:
        params["token"] = config.FINMIND_API_TOKEN

    try:
        resp = requests.get(FINMIND_URL, params=params, timeout=12)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("status") == 200 and payload.get("data"):
            return pd.DataFrame(payload["data"])
    except Exception:
        pass
    return pd.DataFrame()


def _fetch_tdcc_from_twsthr(symbol: str, weeks: int) -> pd.DataFrame:
    """從神秘金字塔（norway.twsthr.info）免費抓取歷史千張大戶與散戶持股比例。"""
    url = f"https://norway.twsthr.info/StockHolders.aspx?stock={symbol}"
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        resp.raise_for_status()
        tables = pd.read_html(StringIO(resp.text))
    except Exception:
        return pd.DataFrame()

    # 優先解析含散戶各級距與 1000張 以上百分比的詳細表格
    for tbl in tables:
        if tbl.empty or len(tbl) < 3:
            continue
        header_row = [str(v).strip() for v in tbl.iloc[0].tolist()]
        if "資料日期" not in header_row or "1000張 以上" not in header_row:
            continue

        date_col = header_row.index("資料日期")
        major_col = header_row.index("1000張 以上")
        retail_cols = [
            header_row.index(col)
            for col in ("小於 1張", "1 ~5", "5 ~10")
            if col in header_row
        ]
        retail_series = (
            sum(
                pd.to_numeric(tbl.iloc[1:, c], errors="coerce").fillna(0.0)
                for c in retail_cols
            )
            if retail_cols
            else pd.Series(np.nan, index=tbl.index[1:])
        )
        parsed = pd.DataFrame(
            {
                "date": pd.to_datetime(
                    tbl.iloc[1:, date_col].astype(str).str.strip(),
                    format="%Y%m%d",
                    errors="coerce",
                ),
                "percent": pd.to_numeric(
                    tbl.iloc[1:, major_col], errors="coerce"
                ),
                "retail_pct": retail_series.values,
            }
        ).dropna(subset=["date", "percent"])
        if not parsed.empty:
            return parsed.sort_values("date").tail(weeks).reset_index(drop=True)

    # 備援：解析僅含 >1000張大股東 持有百分比的總表
    for tbl in tables:
        if tbl.empty or len(tbl) < 3:
            continue
        header_row = [str(v).strip() for v in tbl.iloc[0].tolist()]
        date_col = None
        pct_col = None
        for idx, col_name in enumerate(header_row):
            if col_name == "資料日期":
                date_col = idx
            elif ">1000張" in col_name and "百分比" in col_name:
                pct_col = idx

        if date_col is None or pct_col is None:
            continue

        parsed = pd.DataFrame(
            {
                "date": pd.to_datetime(
                    tbl.iloc[1:, date_col].astype(str).str.strip(),
                    format="%Y%m%d",
                    errors="coerce",
                ),
                "percent": pd.to_numeric(
                    tbl.iloc[1:, pct_col], errors="coerce"
                ),
                "retail_pct": np.nan,
            }
        ).dropna(subset=["date", "percent"])
        if not parsed.empty:
            return parsed.sort_values("date").tail(weeks).reset_index(drop=True)

    return pd.DataFrame()


def fetch_tdcc_major_holders(symbol: str, weeks: int = 8) -> pd.DataFrame:
    """抓取集保戶股權分散表之千張以上大戶持股比例（含 15 分鐘快取）。"""
    clean_key = symbol.strip().upper().split(".", 1)[0]
    now_ts = time.time()
    with _CACHE_LOCK:
        cached = _TDCC_CACHE.get(clean_key)
        if cached and (now_ts - cached[0]) < _CACHE_TTL_SECONDS and cached[1] >= weeks:
            return cached[2].tail(weeks).reset_index(drop=True).copy()

    result = pd.DataFrame()

    # 若有設定 FinMind Token 才先嘗試 FinMind，否則直接使用免費神秘金字塔來源
    if config.FINMIND_API_TOKEN:
        start_date = (datetime.now() - timedelta(weeks=weeks + 2)).strftime("%Y-%m-%d")
        df = _fetch_finmind_dataset(
            "TaiwanStockHoldingSharesPer", clean_key, start_date
        )
        if not df.empty and "HoldingSharesLevel" in df.columns:
            mask = df["HoldingSharesLevel"].astype(str).str.contains(
                "1,000,001|1000001"
            )
            major_df = df[mask].copy()
            if not major_df.empty:
                major_df["date"] = pd.to_datetime(major_df["date"])
                major_df["percent"] = pd.to_numeric(
                    major_df["percent"], errors="coerce"
                )
                major_df = major_df.dropna(subset=["percent"]).sort_values("date")
                result = (
                    major_df[["date", "percent"]]
                    .tail(weeks)
                    .reset_index(drop=True)
                )

    if result.empty:
        result = _fetch_tdcc_from_twsthr(clean_key, weeks)

    if not result.empty:
        with _CACHE_LOCK:
            _TDCC_CACHE[clean_key] = (time.time(), weeks, result.copy())
    return result


def is_major_holders_increasing_4w(tdcc_df: pd.DataFrame) -> bool:
    """判斷千張大戶持股比例是否連續 4 週遞增。"""
    if tdcc_df.empty or len(tdcc_df) < 5:
        return False

    recent = tdcc_df["percent"].iloc[-5:].tolist()
    return all(recent[idx] < recent[idx + 1] for idx in range(4))


def is_chip_accumulation(tdcc_df: pd.DataFrame) -> bool:
    """判斷近 3 週是否符合「千張大戶連增 ＋ 10張以下散戶連減」。"""
    if tdcc_df.empty or len(tdcc_df) < 4:
        return False
    if "retail_pct" not in tdcc_df.columns or tdcc_df["retail_pct"].isna().any():
        return False

    majors = tdcc_df["percent"].iloc[-4:].tolist()
    retails = tdcc_df["retail_pct"].iloc[-4:].tolist()
    major_up = all(majors[i] < majors[i + 1] for i in range(3))
    retail_down = all(retails[i] > retails[i + 1] for i in range(3))
    return major_up and retail_down


def _parse_float(val: Any) -> float | None:
    """安全轉換數字字串，無效值回傳 None。"""
    try:
        text = str(val).replace(",", "").strip()
        if not text or text in ("-", "N/A", "nan"):
            return None
        return float(text)
    except Exception:
        return None


def fetch_market_valuation_map() -> dict[str, dict[str, float | None]]:
    """取得全市場上市與上櫃最新本益比（PE）、殖利率（%）與股價淨值比（PB）。"""
    global _VALUATION_CACHE
    now_ts = time.time()
    with _CACHE_LOCK:
        if _VALUATION_CACHE and (now_ts - _VALUATION_CACHE[0]) < _CACHE_TTL_SECONDS:
            return _VALUATION_CACHE[1]

    val_map: dict[str, dict[str, float | None]] = {}
    sources = [
        (
            "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL",
            "Code",
            "PEratio",
            "DividendYield",
            "PBratio",
        ),
        (
            "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis",
            "SecuritiesCompanyCode",
            "PriceEarningRatio",
            "YieldRatio",
            "PriceBookRatio",
        ),
    ]
    for url, code_k, pe_k, yield_k, pb_k in sources:
        try:
            resp = requests.get(url, timeout=12)
            resp.raise_for_status()
            for item in resp.json():
                code = str(item.get(code_k, "")).strip()
                if code:
                    val_map[code] = {
                        "pe": _parse_float(item.get(pe_k)),
                        "yield_pct": _parse_float(item.get(yield_k)),
                        "pb": _parse_float(item.get(pb_k)),
                    }
        except Exception:
            continue

    if val_map:
        with _CACHE_LOCK:
            _VALUATION_CACHE = (time.time(), val_map)
    return val_map


def fetch_market_institutional_map() -> dict[str, int]:
    """取得上市全市場最新一日三大法人買賣超合計（單位：張）。"""
    global _INST_CACHE
    now_ts = time.time()
    with _CACHE_LOCK:
        if _INST_CACHE and (now_ts - _INST_CACHE[0]) < _CACHE_TTL_SECONDS:
            return _INST_CACHE[1]

    inst_map: dict[str, int] = {}
    url = (
        "https://www.twse.com.tw/rwd/zh/fund/T86"
        "?response=json&selectType=ALLBUT0999"
    )
    try:
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
        resp.raise_for_status()
        payload = resp.json()
        for row in payload.get("data", []):
            if len(row) < 2:
                continue
            code = str(row[0]).strip()
            net_shares = _parse_float(row[-1])
            if code and net_shares is not None:
                inst_map[code] = int(round(net_shares / 1000.0))
    except Exception:
        pass

    if inst_map:
        with _CACHE_LOCK:
            _INST_CACHE = (time.time(), inst_map)
    return inst_map


def fetch_stock_name_map() -> dict[str, str]:
    """從證交所與櫃買中心 OpenAPI 取得全市場股票與 ETF 簡稱對照表（含快取）。"""
    global _NAME_CACHE
    now_ts = time.time()
    with _CACHE_LOCK:
        if _NAME_CACHE and (now_ts - _NAME_CACHE[0]) < _CACHE_TTL_SECONDS:
            return _NAME_CACHE[1]

    name_map: dict[str, str] = dict(_BUILTIN_STOCK_NAMES)
    sources = [
        (
            "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
            "Code",
            "Name",
        ),
        (
            "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL",
            "Code",
            "Name",
        ),
        (
            "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
            "SecuritiesCompanyCode",
            "CompanyName",
        ),
    ]
    for url, code_k, name_k in sources:
        try:
            resp = requests.get(url, timeout=12)
            resp.raise_for_status()
            for item in resp.json():
                code = str(item.get(code_k, "")).strip().upper()
                name = str(item.get(name_k, "")).strip()
                if code and name:
                    name_map[code] = name
        except Exception:
            continue

    with _CACHE_LOCK:
        _NAME_CACHE = (time.time(), name_map)
    return name_map


def get_stock_name(
    symbol: str,
    name_map: dict[str, str] | None = None,
) -> str:
    """依股票代號查詢常用簡稱（優先查快取或 OpenAPI 對照表）。"""
    clean_key = symbol.strip().upper().split(".", 1)[0]
    lookup = name_map if name_map is not None else fetch_stock_name_map()
    return lookup.get(clean_key) or _BUILTIN_STOCK_NAMES.get(clean_key, "")


def fetch_institutional_net_buy(symbol: str, days: int = 14) -> pd.DataFrame:
    """抓取三大法人每日買賣超合計（單位：張）。"""
    start_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    df = _fetch_finmind_dataset(
        "TaiwanStockInstitutionalInvestorsBuySell", symbol, start_date
    )
    if df.empty:
        return pd.DataFrame()

    df["buy"] = pd.to_numeric(df["buy"], errors="coerce").fillna(0)
    df["sell"] = pd.to_numeric(df["sell"], errors="coerce").fillna(0)
    df["net_lots"] = (df["buy"] - df["sell"]) / 1000.0
    grouped = df.groupby("date", as_index=False)["net_lots"].sum()
    grouped["date"] = pd.to_datetime(grouped["date"])
    return grouped.sort_values("date").reset_index(drop=True)


def _compute_rsi(series: pd.Series, period: int) -> pd.Series:
    """以 Wilder 平滑法計算指定週期的 RSI 指標。"""
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.fillna(50.0)


def calculate_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """計算全套策略所需技術指標（MA、均量、RSI、MACD、9 日 KD、14 日 ATR）。"""
    if df.empty:
        return df

    out = df.copy()
    close = out["Close"]
    high = out["High"]
    low = out["Low"]

    # 均線與均量
    out["MA5"] = close.rolling(window=5).mean()
    out["MA10"] = close.rolling(window=10).mean()
    out["MA20"] = close.rolling(window=20).mean()
    out["MA60"] = close.rolling(window=60).mean()
    out["Vol_MA5"] = out["Volume_Lots"].rolling(window=5).mean()

    # 5 日與 10 日 RSI
    out["RSI5"] = _compute_rsi(close, 5)
    out["RSI10"] = _compute_rsi(close, 10)

    # MACD (12, 26, 9)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    out["DIF"] = ema12 - ema26
    out["MACD_Signal"] = out["DIF"].ewm(span=9, adjust=False).mean()
    out["MACD_Hist"] = out["DIF"] - out["MACD_Signal"]

    # 9 日 KD
    low_9 = low.rolling(window=9).min()
    high_9 = high.rolling(window=9).max()
    denom = (high_9 - low_9).replace(0.0, np.nan)
    rsv = ((close - low_9) / denom * 100.0).fillna(50.0)

    k_vals: list[float] = []
    d_vals: list[float] = []
    prev_k = 50.0
    prev_d = 50.0
    for val in rsv:
        cur_k = (2.0 / 3.0) * prev_k + (1.0 / 3.0) * float(val)
        cur_d = (2.0 / 3.0) * prev_d + (1.0 / 3.0) * cur_k
        k_vals.append(cur_k)
        d_vals.append(cur_d)
        prev_k = cur_k
        prev_d = cur_d
    out["K"] = k_vals
    out["D"] = d_vals

    # 14 日 ATR 與 2 倍 ATR 停損價（最大虧損上限 8%）
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["ATR14"] = tr.rolling(window=14).mean()
    out["ATR_Pct"] = (out["ATR14"] / close) * 100.0
    out["Stop_Loss_2ATR"] = np.maximum(
        close - 2.0 * out["ATR14"], close * 0.92
    )

    return out


def compute_stop_loss_price(entry_price: float, atr14: float) -> float:
    """計算動態硬停損價：進場價 - 2*ATR，且最大跌幅不超過 8%。"""
    atr_stop = entry_price - 2.0 * atr14
    cap_stop = entry_price * 0.92
    return round(max(atr_stop, cap_stop), 2)


def _classify_market_light_at(df: pd.DataFrame, idx: int) -> tuple[str, str, str, str]:
    """依指定列之加權指數與均線計算大盤紅綠燈（綠燈/黃燈/紅燈）。"""
    latest = df.iloc[idx]
    prev = df.iloc[idx - 1]
    close = float(latest["Close"])
    ma20 = float(latest["MA20"])
    ma60 = float(latest["MA60"])
    ma60_slope_down = ma60 < float(prev["MA60"])

    if close >= ma20:
        return (
            "綠燈",
            "🟢",
            "80%～100%",
            "指數站穩 20 日線之上，引擎 A、B 皆可正常試單與加碼。",
        )
    if close >= ma60:
        return (
            "黃燈",
            "🟡",
            "50% 以內",
            "指數跌破 20 日線但守住季線，僅允許第一批試單，暫停重倉加碼。",
        )
    if ma60_slope_down:
        return (
            "紅燈",
            "🔴",
            "保留現金",
            "指數跌破 60 日季線且季線下彎，全面停止新買進，專心停利停損。",
        )
    return (
        "黃燈",
        "🟡",
        "50% 以內",
        "指數跌破季線但季線尚未下彎，嚴格控管水位並僅限輕倉試單。",
    )


def evaluate_market_light() -> dict[str, Any]:
    """評估加權指數（^TWII）大盤水位紅綠燈狀態。"""
    df = fetch_adjusted_ohlcv("^TWII", days=150)
    df = calculate_indicators(df)
    if df.empty or len(df) < 62:
        return {
            "light": "黃燈",
            "emoji": "🟡",
            "close": None,
            "ma20": None,
            "ma60": None,
            "max_position_pct": "50% 以內",
            "description": "無法取得完整大盤資料，保守採黃燈控管。",
        }

    latest = df.iloc[-1]
    close = float(latest["Close"])
    ma20 = float(latest["MA20"])
    ma60 = float(latest["MA60"])
    light, emoji, max_pos, desc = _classify_market_light_at(df, len(df) - 1)

    return {
        "light": light,
        "emoji": emoji,
        "close": round(close, 2),
        "ma20": round(ma20, 2),
        "ma60": round(ma60, 2),
        "max_position_pct": max_pos,
        "description": desc,
    }


def _check_engine_a_entry(df: pd.DataFrame, idx: int) -> bool:
    """檢查指定列是否符合【引擎 A：順勢波段】第一批進場條件。"""
    if idx < 1:
        return False
    cur = df.iloc[idx]
    prev = df.iloc[idx - 1]

    # 1. 動能交叉：5日 RSI 黃金交叉 10日 RSI，或 5日 RSI >= 50 且 > 10日 RSI
    rsi_cross = prev["RSI5"] <= prev["RSI10"] and cur["RSI5"] > cur["RSI10"]
    rsi_strong = cur["RSI5"] >= 50.0 and cur["RSI5"] > cur["RSI10"]
    if not (rsi_cross or rsi_strong):
        return False

    # 2. 趨勢濾網：MACD 柱狀體綠柱縮短或剛翻紅
    hist_shrink = cur["MACD_Hist"] < 0 and cur["MACD_Hist"] > prev["MACD_Hist"]
    hist_turn_red = prev["MACD_Hist"] < 0 and cur["MACD_Hist"] >= 0
    if not (hist_shrink or hist_turn_red):
        return False

    # 3. 量能確認：當日成交量 > 5日均量
    return bool(cur["Volume_Lots"] > cur["Vol_MA5"])


def _find_engine_b_spike_idx(df: pd.DataFrame, idx: int) -> int | None:
    """檢查過去 5 個交易日內是否符合引擎 B 底部爆量特徵，並回傳爆量日索引。"""
    start = max(0, idx - 5)
    for j in range(idx, start - 1, -1):
        row = df.iloc[j]
        if pd.isna(row["Vol_MA5"]) or row["Vol_MA5"] <= 0:
            continue
        kd_oversold = row["K"] < 20.0 and row["D"] < 20.0
        vol_spike = row["Volume_Lots"] > row["Vol_MA5"] * 2.0
        if kd_oversold and vol_spike:
            return j
    return None


def _classify_ma_position_and_status(
    df: pd.DataFrame,
    idx: int,
    clean_symbol: str,
) -> tuple[str, str | None, str, str]:
    """依均線位階與轉折狀態，判定均線位階、防守燈號與當日轉折出場訊號。

    回傳：(ma_position, exit_trigger, defense_light, defense_status)
    - ma_position: 均線多空位階說明
    - exit_trigger: 僅當「昨日線上、今日剛跌破」才回傳供 Telegram 推播的出場觸發
    - defense_light: "green" / "yellow" / "red"
    - defense_status: Excel 防守燈號欄顯示文字（使用實心圓 ● 避免字型缺字）
    """
    cur = df.iloc[idx]
    prev = df.iloc[idx - 1]
    close = float(cur["Close"])
    prev_close = float(prev["Close"])

    ma5 = float(cur["MA5"]) if not pd.isna(cur["MA5"]) else None
    ma10 = float(cur["MA10"]) if not pd.isna(cur["MA10"]) else None
    ma20 = float(cur["MA20"]) if not pd.isna(cur["MA20"]) else None
    ma60 = float(cur["MA60"]) if not pd.isna(cur["MA60"]) else None
    prev_ma10 = float(prev["MA10"]) if not pd.isna(prev["MA10"]) else None
    prev_ma20 = float(prev["MA20"]) if not pd.isna(prev["MA20"]) else None

    # 1. 均線位階判定
    if ma20 is None:
        ma_position = "資料不足"
    elif ma60 is not None:
        if close >= ma20 and close >= ma60:
            ma_position = "站上月線與季線"
        elif close >= ma20 and close < ma60:
            ma_position = "季線下反彈(站上月線)"
        elif close < ma20 and close >= ma60:
            ma_position = "季線上回檔(跌破月線)"
        else:
            ma_position = "月線與季線下整理"
    else:
        ma_position = "站上20日線" if close >= ma20 else "跌破20日線"

    # 2. 防守燈號與轉折出場判定
    is_etf = clean_symbol.startswith("00")
    exit_trigger: str | None = None

    if ma20 is not None and close < ma20:
        just_broke_ma20 = prev_ma20 is not None and prev_close >= prev_ma20
        if just_broke_ma20:
            exit_trigger = "🚨 剛跌破20日線(建議全數出清)"
            defense_light = "red"
            defense_status = "● 紅燈｜剛跌破20日線(建議全數出清)"
        else:
            chg_pct = ((close - prev_close) / prev_close) * 100.0 if prev_close else 0.0
            is_rebounding = (
                (ma5 is not None and close > ma5)
                or (float(cur["RSI5"]) > float(cur["RSI10"]) and chg_pct > 0.0)
            )
            if is_rebounding:
                defense_light = "yellow"
                defense_status = "● 黃燈｜月線下反彈(觀察站回20日線)"
            elif is_etf:
                defense_light = "red"
                defense_status = "● 紅燈｜月線下整理(ETF觀望／評估)"
            else:
                defense_light = "red"
                defense_status = "● 紅燈｜月線下弱勢(空手觀望)"
    elif ma10 is not None and close < ma10:
        just_broke_ma10 = prev_ma10 is not None and prev_close >= prev_ma10
        if just_broke_ma10:
            exit_trigger = "⚠️ 剛跌破10日線(建議減碼一半)"
            defense_light = "yellow"
            defense_status = "● 黃燈｜剛跌破10日線(建議減碼一半)"
        else:
            defense_light = "yellow"
            defense_status = "● 黃燈｜跌破10日線守月線(續抱觀察)"
    elif ma60 is not None and close < ma60:
        defense_light = "yellow"
        defense_status = "● 黃燈｜季線下反彈(站上月線)"
    elif ma60 is not None:
        defense_light = "green"
        defense_status = "● 綠燈｜站上月季線(安全續抱)"
    else:
        defense_light = "green"
        defense_status = "● 綠燈｜站上月線(續抱觀察)"

    return ma_position, exit_trigger, defense_light, defense_status


def analyze_stock(
    symbol: str,
    include_tdcc: bool = True,
    name_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """針對單一股票執行盤後指標計算與雙引擎訊號評估。"""
    clean_symbol = symbol.strip().upper()
    stock_name = get_stock_name(clean_symbol, name_map=name_map)
    df = fetch_adjusted_ohlcv(clean_symbol, days=180)
    df = calculate_indicators(df)
    if df.empty or len(df) < 30:
        return {
            "symbol": clean_symbol,
            "name": stock_name,
            "error": "無法取得足夠的還原股價歷史資料。",
        }

    idx = len(df) - 1
    cur = df.iloc[idx]
    prev = df.iloc[idx - 1]
    close = float(cur["Close"])
    prev_close = float(prev["Close"])
    chg_pct = ((close - prev_close) / prev_close) * 100.0
    atr14 = float(cur["ATR14"]) if not pd.isna(cur["ATR14"]) else close * 0.03
    atr_pct = float(cur["ATR_Pct"]) if not pd.isna(cur["ATR_Pct"]) else 3.0

    # 波動度屬性分類
    if atr_pct < 2.0:
        volatility_tag = "低波動穩健"
    elif atr_pct < 4.0:
        volatility_tag = "中波動波段"
    else:
        volatility_tag = "高波動積極"

    # 引擎 A 進場訊號（需同時站上 20 日線才亮綠燈買進；未站月線僅動能轉強亮黃燈）
    engine_a_momentum = _check_engine_a_entry(df, idx)
    above_ma20 = not pd.isna(cur["MA20"]) and close >= float(cur["MA20"])
    engine_a_buy = bool(engine_a_momentum and above_ma20)
    if engine_a_buy:
        strategy_a_light = "green"
        strategy_a_status = "● 綠燈｜買進(40%試單)"
    elif engine_a_momentum:
        strategy_a_light = "yellow"
        strategy_a_status = "● 黃燈｜動能轉強(未站20日線)"
    else:
        strategy_a_light = "none"
        strategy_a_status = "未觸發"

    # 引擎 B 觀察與進場訊號
    spike_idx = _find_engine_b_spike_idx(df, idx)
    tdcc_ok = False
    if include_tdcc and spike_idx is not None:
        tdcc_df = fetch_tdcc_major_holders(clean_symbol, weeks=8)
        tdcc_ok = is_major_holders_increasing_4w(tdcc_df)

    engine_b_watch = spike_idx is not None and (not include_tdcc or tdcc_ok)
    engine_b_buy = False
    if engine_b_watch and idx >= 2 and spike_idx is not None and idx > spike_idx:
        above_ma5_2d = (
            df.iloc[idx]["Close"] > df.iloc[idx]["MA5"]
            and df.iloc[idx - 1]["Close"] > df.iloc[idx - 1]["MA5"]
        )
        engine_b_buy = bool(above_ma5_2d)

    if engine_b_buy:
        strategy_b_light = "green"
        strategy_b_status = "● 綠燈｜買進(20%試單)"
    elif engine_b_watch:
        strategy_b_light = "yellow"
        strategy_b_status = "● 黃燈｜觀察(底部爆量／待站5日線)"
    else:
        strategy_b_light = "none"
        strategy_b_status = "未觸發"

    # 均線位階與防守燈號
    ma_position, exit_trigger, defense_light, defense_status = (
        _classify_ma_position_and_status(df, idx, clean_symbol)
    )
    stop_loss = compute_stop_loss_price(close, atr14)

    signals: list[str] = []
    if engine_a_buy:
        signals.append("引擎A買進(40%試單)")
    if engine_b_buy:
        signals.append("引擎B買進(20%試單)")
    elif engine_b_watch:
        signals.append("引擎B觀察(底部爆量)")
    if exit_trigger:
        signals.append(exit_trigger)

    status_note = " / ".join(signals) if signals else defense_status

    return {
        "symbol": clean_symbol,
        "name": stock_name,
        "date": df.index[-1].strftime("%Y-%m-%d"),
        "close": round(close, 2),
        "change_pct": round(chg_pct, 2),
        "volume_lots": int(round(float(cur["Volume_Lots"]))),
        "rsi5": round(float(cur["RSI5"]), 2),
        "rsi10": round(float(cur["RSI10"]), 2),
        "macd_hist": round(float(cur["MACD_Hist"]), 3),
        "k": round(float(cur["K"]), 2),
        "d": round(float(cur["D"]), 2),
        "ma5": round(float(cur["MA5"]), 2),
        "ma10": round(float(cur["MA10"]), 2),
        "ma20": round(float(cur["MA20"]), 2),
        "atr14": round(atr14, 2),
        "atr_pct": round(atr_pct, 2),
        "stop_loss_2atr": stop_loss,
        "volatility_tag": volatility_tag,
        "tax_rate_pct": round(config.get_tax_rate(clean_symbol) * 100.0, 2),
        "ma_position": ma_position,
        "defense_light": defense_light,
        "defense_status": defense_status,
        "strategy_a_light": strategy_a_light,
        "strategy_a_status": strategy_a_status,
        "strategy_b_light": strategy_b_light,
        "strategy_b_status": strategy_b_status,
        "signals": signals,
        "status_note": status_note,
        "engine_a_buy": engine_a_buy,
        "engine_b_watch": engine_b_watch,
        "engine_b_buy": engine_b_buy,
    }


def _calc_trade_cost(price: float, shares: int, is_sell: bool, tax_rate: float) -> float:
    """計算單筆買進或賣出之手續費與證交稅。"""
    amount = price * shares
    fee = max(amount * config.FEE_RATE * config.FEE_DISCOUNT, float(config.MIN_FEE))
    tax = amount * tax_rate if is_sell else 0.0
    return fee + tax


def _calc_affordable_shares(
    budget: float,
    price: float,
    allow_odd_lot: bool = True,
) -> tuple[int, bool]:
    """依預算與股價計算可買股數；不足 1 張時可自動改採零股。"""
    if budget <= 0 or price <= 0:
        return 0, False
    board_shares = int(budget // (price * 1000)) * 1000
    if board_shares >= 1000:
        return board_shares, False
    if allow_odd_lot:
        odd_shares = int(budget // price)
        if odd_shares > 0:
            return odd_shares, True
    return 0, False


def _get_market_light_for_date(market_df: pd.DataFrame, target_date: Any) -> str:
    """查詢指定交易日對應之大盤紅綠燈；資料不足時回傳綠燈避免阻斷回測。"""
    if market_df.empty or len(market_df) < 62:
        return "綠燈"
    pos = int(market_df.index.searchsorted(target_date, side="right")) - 1
    if pos < 60 or pd.isna(market_df.iloc[pos]["MA60"]):
        return "綠燈"
    light, _, _, _ = _classify_market_light_at(market_df, pos)
    return light


def run_backtest(
    symbol: str,
    months: int = 3,
    strategy: str = "A",
    use_market_filter: bool = True,
) -> dict[str, Any]:
    """執行單股 3 個月或 6 個月歷史回測，完整模擬雙引擎、大盤紅綠燈、加減碼與稅費。"""
    clean_symbol = symbol.strip().upper()
    strat = strategy.strip().upper()
    if months not in (3, 6):
        return {"error": "回測月數僅支援 3 或 6 個月。"}
    if strat not in ("A", "B"):
        return {"error": "回測策略僅支援 A 或 B。"}

    # 外加 1 個月暖機期，並多抓緩衝天數確保 MA60 與指標完整
    total_cal_days = (months + 2) * 32 + 40
    df = fetch_adjusted_ohlcv(clean_symbol, days=total_cal_days)
    df = calculate_indicators(df)
    if df.empty or len(df) < 40:
        return {"error": f"{clean_symbol} 歷史資料不足，無法執行回測。"}

    market_df = pd.DataFrame()
    market_filter_applied = False
    if use_market_filter and clean_symbol != "^TWII":
        raw_mkt = fetch_adjusted_ohlcv("^TWII", days=total_cal_days + 40)
        if not raw_mkt.empty:
            market_df = calculate_indicators(raw_mkt)
            market_filter_applied = len(market_df) >= 62

    eval_bars = months * 21
    start_idx = max(26, len(df) - eval_bars)
    tax_rate = config.get_tax_rate(clean_symbol)

    # 策略 B 檢查集保大戶週資料（若無資料則標註並僅依量價結構模擬）
    tdcc_df = pd.DataFrame()
    notes: list[str] = []
    if strat == "B":
        tdcc_df = fetch_tdcc_major_holders(clean_symbol, weeks=months * 4 + 8)
        if tdcc_df.empty:
            notes.append("查無歷史集保大戶資料，僅依量價結構模擬")

    capital = 1_000_000.0
    initial_capital = capital
    position_shares = 0
    avg_cost = 0.0
    entry_date = ""
    entry_idx = -1
    stop_loss = 0.0
    spike_low = 0.0
    stage = 0  # 0: 空手, 1: 試單, 2: 第一次加碼, 3: 第二次加碼
    pending_buy = False
    pending_spike_low = 0.0
    odd_lot_used = False
    trades: list[dict[str, Any]] = []

    for i in range(start_idx, len(df)):
        cur = df.iloc[i]
        prev = df.iloc[i - 1]
        date_str = df.index[i].strftime("%Y-%m-%d")
        open_p = float(cur["Open"])
        high_p = float(cur["High"])
        low_p = float(cur["Low"])
        close_p = float(cur["Close"])
        prev_close = float(prev["Close"])
        prev_low = float(prev["Low"])
        mkt_light = (
            _get_market_light_for_date(market_df, df.index[i])
            if market_filter_applied
            else "綠燈"
        )

        # 處理隔日開盤第一批試單（含防呆機制與大盤紅燈禁止新買進）
        if pending_buy and position_shares == 0:
            pending_buy = False
            if mkt_light == "紅燈":
                continue

            gap_pct = (open_p - prev_close) / prev_close
            buy_price: float | None = None

            if open_p < prev_low:
                buy_price = None  # 跳空開低破前日低點，取消買進
            elif gap_pct > 0.025:
                # 跳空大漲 > 2.5%，改掛前收或 MA5 限價單測試是否成交
                limit_p = max(prev_close, float(prev["MA5"]))
                if low_p <= limit_p:
                    buy_price = limit_p
            elif gap_pct <= 0.015 or open_p >= prev_low:
                buy_price = open_p

            if buy_price and buy_price > 0:
                alloc_pct = 0.40 if strat == "A" else 0.20
                budget = capital * alloc_pct
                shares, used_odd = _calc_affordable_shares(budget, buy_price, allow_odd_lot=True)
                # 若預估加上手續費超過可用現金，微調股數
                while shares > 0 and (
                    buy_price * shares + _calc_trade_cost(buy_price, shares, False, tax_rate)
                    > capital
                ):
                    shares -= 1 if used_odd else 1000
                if shares > 0:
                    cost = _calc_trade_cost(buy_price, shares, False, tax_rate)
                    capital -= buy_price * shares + cost
                    position_shares = shares
                    avg_cost = (buy_price * shares + cost) / shares
                    entry_date = date_str
                    entry_idx = i
                    atr14 = float(prev["ATR14"]) if not pd.isna(prev["ATR14"]) else buy_price * 0.03
                    stop_loss = compute_stop_loss_price(buy_price, atr14)
                    spike_low = pending_spike_low
                    stage = 1
                    if used_odd:
                        odd_lot_used = True
            continue

        # 持倉管理：停損、停利與順勢加碼
        if position_shares > 0:
            exit_reason = ""
            sell_price = close_p
            sell_ratio = 0.0

            # 硬停損檢查（2 倍 ATR / 8% 天花板，或引擎 B 跌破爆量低點）
            if low_p <= stop_loss:
                sell_price = min(open_p, stop_loss) if open_p < stop_loss else stop_loss
                sell_ratio = 1.0
                exit_reason = "觸及動態停損"
            elif strat == "B" and stage == 1 and close_p < spike_low:
                sell_ratio = 1.0
                exit_reason = "跌破爆量日低點"
            elif close_p < float(cur["MA20"]):
                sell_ratio = 1.0
                exit_reason = "跌破20日線出清"
            elif close_p < float(cur["MA10"]) and stage >= 1:
                sell_ratio = 0.5
                exit_reason = "跌破10日線減碼"

            if sell_ratio > 0:
                if sell_ratio >= 1.0:
                    sell_shares = position_shares
                elif position_shares >= 2000 and position_shares % 1000 == 0:
                    sell_shares = int((position_shares * sell_ratio) // 1000) * 1000
                else:
                    sell_shares = max(1, int(position_shares * sell_ratio))
                if sell_shares <= 0 or sell_shares > position_shares:
                    sell_shares = position_shares

                proceeds = sell_price * sell_shares
                cost = _calc_trade_cost(sell_price, sell_shares, True, tax_rate)
                net_proceeds = proceeds - cost
                capital += net_proceeds

                pnl_pct = ((net_proceeds / sell_shares) - avg_cost) / avg_cost * 100.0
                trades.append(
                    {
                        "entry_date": entry_date,
                        "entry_price": round(avg_cost, 2),
                        "exit_date": date_str,
                        "exit_price": round(sell_price, 2),
                        "shares": sell_shares,
                        "return_pct": round(pnl_pct, 2),
                        "reason": exit_reason,
                    }
                )
                position_shares -= sell_shares
                if position_shares == 0:
                    stage = 0
                    entry_idx = -1
                continue

            # 順勢加碼（前提：部位獲利且大盤為綠燈）
            if close_p > avg_cost and mkt_light == "綠燈":
                total_equity = capital + position_shares * close_p
                vol_ok = bool(
                    not pd.isna(cur["Vol_MA5"]) and cur["Volume_Lots"] > cur["Vol_MA5"]
                )
                prev_high_20 = float(df["High"].iloc[max(0, i - 20) : i].max())

                add_budget = 0.0
                next_stage = stage
                if strat == "A" and stage == 1:
                    within_window = 2 <= (i - entry_idx) <= 4
                    if (
                        within_window
                        and vol_ok
                        and (close_p > float(cur["MA20"]) or close_p > prev_high_20)
                    ):
                        add_budget = capital * 0.98
                        next_stage = 2
                elif strat == "B":
                    if stage == 1 and close_p > float(cur["MA20"]):
                        add_budget = min(capital * 0.98, total_equity * 0.30)
                        next_stage = 2
                    elif (
                        stage == 2
                        and close_p >= float(cur["MA10"])
                        and vol_ok
                        and close_p > prev_high_20
                    ):
                        add_budget = min(capital * 0.98, total_equity * 0.35)
                        next_stage = 3

                if add_budget > 0 and next_stage > stage:
                    add_shares, used_odd = _calc_affordable_shares(
                        add_budget, close_p, allow_odd_lot=True
                    )
                    while add_shares > 0 and (
                        close_p * add_shares + _calc_trade_cost(close_p, add_shares, False, tax_rate)
                        > capital
                    ):
                        add_shares -= 1 if used_odd else 1000
                    if add_shares > 0:
                        c = _calc_trade_cost(close_p, add_shares, False, tax_rate)
                        capital -= close_p * add_shares + c
                        total_cost = avg_cost * position_shares + close_p * add_shares + c
                        position_shares += add_shares
                        avg_cost = total_cost / position_shares
                        stop_loss = max(stop_loss, round(avg_cost, 2))
                        stage = next_stage
                        if used_odd:
                            odd_lot_used = True
            continue

        # 空手時檢查進場點火訊號（紅燈全面停止新買進）
        if mkt_light == "紅燈":
            continue

        if strat == "A":
            above_ma20 = not pd.isna(cur["MA20"]) and close_p >= float(cur["MA20"])
            if above_ma20 and _check_engine_a_entry(df, i):
                pending_buy = True
        elif strat == "B":
            spike_idx = _find_engine_b_spike_idx(df, i)
            if spike_idx is not None and i > spike_idx:
                above_ma5_2d = (
                    cur["Close"] > cur["MA5"] and prev["Close"] > prev["MA5"]
                )
                tdcc_ok = True
                if not tdcc_df.empty:
                    sub_tdcc = tdcc_df[tdcc_df["date"] <= df.index[i]]
                    if len(sub_tdcc) >= 5:
                        tdcc_ok = is_major_holders_increasing_4w(sub_tdcc)
                if above_ma5_2d and tdcc_ok:
                    pending_buy = True
                    pending_spike_low = float(df.iloc[spike_idx]["Low"])

    # 若回測結束仍有持倉，以最後收盤價結算市值
    final_equity = capital
    if position_shares > 0:
        last_close = float(df.iloc[-1]["Close"])
        sell_cost = _calc_trade_cost(last_close, position_shares, True, tax_rate)
        final_equity += last_close * position_shares - sell_cost

    total_return_pct = (final_equity - initial_capital) / initial_capital * 100.0
    total_trades = len(trades)
    wins = sum(1 for t in trades if t["return_pct"] > 0)
    win_rate = (wins / total_trades * 100.0) if total_trades > 0 else 0.0
    max_loss = min((t["return_pct"] for t in trades), default=0.0)
    if odd_lot_used:
        notes.append("高價股試單金額不足 1 張，已自動改採零股模擬")

    return {
        "symbol": clean_symbol,
        "months": months,
        "strategy": strat,
        "total_trades": total_trades,
        "win_rate_pct": round(win_rate, 2),
        "total_return_pct": round(total_return_pct, 2),
        "max_single_loss_pct": round(max_loss, 2),
        "initial_capital": round(initial_capital, 0),
        "final_equity": round(final_equity, 0),
        "odd_lot_used": odd_lot_used,
        "market_filter_applied": market_filter_applied,
        "trades": trades,
        "note": f"（註：{'；'.join(notes)}）" if notes else "",
    }
