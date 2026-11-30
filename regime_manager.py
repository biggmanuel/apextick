import math
import time
import ccxt
from datetime import datetime, timezone
from config import REGIME_CONFIG
from database import execute_query, add_log
from btc_decline_signal import MARKET_STATE

# ==============================================================================
# APEXTICK: REGIME MANAGER (MACRO TREND, CHOP/SHOCK & VOLATILITY CLASSIFIER)
# ==============================================================================

def classify_btc_market_state(klines, cfg=None) -> tuple[str, float, float]:
    """
    Classifies BTC 1h candles into TREND, CHOP, or SHOCK using:
      - 4-hour absolute % move >= shock_4h_move_pct -> SHOCK
      - Kaufman Efficiency Ratio over er_lookback_candles < er_chop_threshold -> CHOP
      - Otherwise -> TREND
    Accepts either dict candles ({"c": ...}) or ccxt OHLCV rows ([t, o, h, l, c, v]).
    Returns (market_state, efficiency_ratio, pct_4h).
    """
    cfg = cfg or REGIME_CONFIG
    er_lookback = max(2, int(cfg.get("er_lookback_candles", 12)))
    er_chop = float(cfg.get("er_chop_threshold", 0.25))
    shock_4h = float(cfg.get("shock_4h_move_pct", 3.5))

    closes = []
    for k in (klines or []):
        c = k.get("c") if isinstance(k, dict) else (k[4] if len(k) > 4 else 0.0)
        try:
            c_val = float(c or 0.0)
        except Exception:
            c_val = 0.0
        if c_val > 0:
            closes.append(c_val)

    min_needed = max(er_lookback + 1, 5)
    if len(closes) < min_needed:
        return "TREND", 1.0, 0.0

    pct_4h = ((closes[-1] - closes[-5]) / closes[-5]) * 100.0
    window = closes[-(er_lookback + 1):]
    net_move = abs(window[-1] - window[0])
    path_len = sum(abs(window[i] - window[i - 1]) for i in range(1, len(window)))
    er = (net_move / path_len) if path_len > 0 else 0.0

    if abs(pct_4h) >= shock_4h:
        state = "SHOCK"
    elif er < er_chop:
        state = "CHOP"
    else:
        state = "TREND"

    return state, round(er, 3), round(pct_4h, 2)

def compute_ema_series(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = []
    e = float(values[0])
    for x in values:
        e = float(x) * k + e * (1.0 - k)
        out.append(e)
    return out


def compute_rsi_series(values: list[float], period: int = 14) -> list[float]:
    n = len(values)
    out = [50.0] * n
    if n <= period:
        return out
    gains, losses = [], []
    for i in range(1, n):
        d = float(values[i]) - float(values[i - 1])
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
        if i >= period:
            avg_g = sum(gains[-period:]) / period
            avg_l = sum(losses[-period:]) / period
            out[i] = 100.0 if avg_l == 0.0 else (100.0 - 100.0 / (1.0 + avg_g / avg_l))
    return out


def compute_adx14(ohlcv: list, period: int = 14) -> float:
    """Wilder 14-period ADX on OHLCV rows ([t, o, h, l, c, v]) or dict candles."""
    if not ohlcv or len(ohlcv) < period * 2 + 2:
        return 0.0
    highs, lows, closes = [], [], []
    for row in ohlcv:
        if isinstance(row, dict):
            highs.append(float(row.get("h") or 0.0))
            lows.append(float(row.get("l") or 0.0))
            closes.append(float(row.get("c") or 0.0))
        else:
            highs.append(float(row[2]))
            lows.append(float(row[3]))
            closes.append(float(row[4]))

    tr_s = dm_p_s = dm_m_s = 0.0
    dxs = []
    adx_val = 0.0
    for i in range(1, len(closes)):
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        dmp = up if (up > dn and up > 0.0) else 0.0
        dmm = dn if (dn > up and dn > 0.0) else 0.0
        if i <= period:
            tr_s += tr
            dm_p_s += dmp
            dm_m_s += dmm
        else:
            tr_s = tr_s - (tr_s / period) + tr
            dm_p_s = dm_p_s - (dm_p_s / period) + dmp
            dm_m_s = dm_m_s - (dm_m_s / period) + dmm
        if i >= period and tr_s > 0.0:
            dip = 100.0 * dm_p_s / tr_s
            dim = 100.0 * dm_m_s / tr_s
            dx = (100.0 * abs(dip - dim) / (dip + dim)) if (dip + dim) > 0.0 else 0.0
            dxs.append(dx)
            if len(dxs) == period:
                adx_val = sum(dxs) / period
            elif len(dxs) > period:
                adx_val = (adx_val * (period - 1) + dx) / period
    return round(adx_val, 2)


def analyze_chart_metrics(ohlcv: list, drop_forming_live_bar: bool = True) -> dict:
    """
    Computes complete 1h chart metrics for MTF Trend Pullback & 24h Breakout engines:
      ema9, ema21, ema50, ema200, ema_spread_pct, rsi14, prev_rsi14, adx14, atr,
      high_24h, low_24h, prev_high, prev_low, prev_close, last_open, last_close, last_candle_ts.
    Accepts ccxt OHLCV rows ([t, o, h, l, c, v]) or dict candles.
    """
    empty = {
        "ema9": 0.0, "ema21": 0.0, "ema50": 0.0, "ema200": 0.0, "ema_spread_pct": 0.0,
        "rsi14": 50.0, "prev_rsi14": 50.0, "adx14": 0.0, "atr": 0.0,
        "high_24h": 0.0, "low_24h": 0.0, "prev_high": 0.0, "prev_low": 0.0,
        "prev_close": 0.0, "last_open": 0.0, "last_close": 0.0, "last_candle_ts": 0,
    }
    if not ohlcv or len(ohlcv) < 20:
        return empty

    bars = list(ohlcv)
    if drop_forming_live_bar and len(bars) >= 26:
        last_t = int(bars[-1]["t"] if isinstance(bars[-1], dict) else bars[-1][0])
        now_ms = int(time.time() * 1000)
        # Only strip the live forming candle if its timestamp is a real recent epoch (< 1h old)
        if last_t > 1_000_000_000_000 and (now_ms - last_t) < 3_600_000:
            bars = bars[:-1]

    if len(bars) < 20:
        return empty

    def _get(row, idx, key):
        return float(row.get(key) or 0.0) if isinstance(row, dict) else float(row[idx])

    opens = [_get(r, 1, "o") for r in bars]
    highs = [_get(r, 2, "h") for r in bars]
    lows = [_get(r, 3, "l") for r in bars]
    closes = [_get(r, 4, "c") for r in bars]
    last_ts = int(bars[-1]["t"] if isinstance(bars[-1], dict) else bars[-1][0])

    e9 = compute_ema_series(closes, 9)[-1]
    e21 = compute_ema_series(closes, 21)[-1]
    e50 = compute_ema_series(closes, 50)[-1]
    e200 = compute_ema_series(closes, 200)[-1] if len(closes) >= 200 else 0.0
    spread_pct = ((e50 - e200) / e200 * 100.0) if e200 > 0.0 else 0.0

    rsis = compute_rsi_series(closes, 14)
    rsi14 = round(rsis[-1], 2)
    prev_rsi14 = round(rsis[-2], 2) if len(rsis) >= 2 else rsi14
    adx14 = compute_adx14(bars, 14)

    trs = []
    for i in range(1, min(15, len(bars))):
        trs.append(max(highs[-i] - lows[-i], abs(highs[-i] - closes[-i - 1]), abs(lows[-i] - closes[-i - 1])))
    atr = (sum(trs) / len(trs)) if trs else 0.0

    # 24h prior breakout range (excludes the very last completed bar so breakout checks are clean)
    if len(bars) >= 25:
        high_24h = max(highs[-25:-1])
        low_24h = min(lows[-25:-1])
    else:
        high_24h = max(highs[:-1])
        low_24h = min(lows[:-1])

    return {
        "ema9": e9,
        "ema21": e21,
        "ema50": e50,
        "ema200": e200,
        "ema_spread_pct": round(spread_pct, 3),
        "rsi14": rsi14,
        "prev_rsi14": prev_rsi14,
        "adx14": adx14,
        "atr": atr,
        "high_24h": high_24h,
        "low_24h": low_24h,
        "prev_high": highs[-2],
        "prev_low": lows[-2],
        "prev_close": closes[-2],
        "last_open": opens[-1],
        "last_close": closes[-1],
        "last_candle_ts": last_ts,
    }


class RegimeManager:
    def __init__(self):
        self.exchange = ccxt.binance({
            'enableRateLimit': True,
            'timeout': 15000
        })
        self.tick_interval = 300 # Run statistical calculations every 5 minutes

    def get_active_pairs(self):
        """Fetch all actively tracked pairs plus BTC/USDT so the macro regime is always maintained."""
        rows = execute_query("SELECT pair FROM trading_pairs WHERE status = 'ACTIVE'", fetch_all=True)
        pairs = [r["pair"] for r in rows] if rows else []
        if "BTC/USDT" not in pairs:
            pairs.insert(0, "BTC/USDT")
        return pairs

    def fetch_klines(self, pair, timeframe='1h', limit=None):
        """Fetch recent candlestick arrays for mathematical processing."""
        fetch_limit = int(limit or REGIME_CONFIG.get("ohlcv_fetch_limit", 250))
        try:
            ohlcv = self.exchange.fetch_ohlcv(pair, timeframe=timeframe, limit=fetch_limit)
            return ohlcv
        except Exception as e:
            add_log("WARNING", "regime_manager", f"Failed to fetch klines for {pair}: {e}")
            return None

    def analyze_metrics(self, ohlcv):
        """
        Translates raw OHLCV arrays into (regime, vol_state, atr).
        Calculates Bollinger Band Width (variance) and 14-period ATR / Normalized ATR.
        """
        if not ohlcv or len(ohlcv) < 20:
            return "TRENDING", "LOW", 0.0 # Fallback failsafe

        closes = [float(x[4]) for x in ohlcv[-20:]]

        # --- 1. THE VARIANCE CHECK (RANGING VS TRENDING) ---
        sma = sum(closes) / len(closes)
        if sma <= 0:
            return "TRENDING", "LOW", 0.0
        variance = sum((x - sma) ** 2 for x in closes) / len(closes)
        std_dev = math.sqrt(variance)
        bbw_pct = ((4 * std_dev) / sma) * 100.0

        bbw_threshold = float(REGIME_CONFIG.get("bbw_ranging_threshold_pct", 2.5))
        regime = "RANGING" if bbw_pct < bbw_threshold else "TRENDING"

        # --- 2. NORMALIZED ATR (VOLATILITY SIZING) ---
        trs = []
        for i in range(1, 15):
            h = float(ohlcv[-i][2])
            l = float(ohlcv[-i][3])
            prev_close = float(ohlcv[-i - 1][4])
            trs.append(max(h - l, abs(h - prev_close), abs(l - prev_close)))

        atr = sum(trs) / len(trs)
        current_price = closes[-1]
        natr_pct = (atr / current_price) * 100.0 if current_price > 0 else 0.0

        if natr_pct >= 4.0:
            vol_state = "EXTREME"
        elif natr_pct >= 2.0:
            vol_state = "HIGH"
        else:
            vol_state = "LOW"

        return regime, vol_state, atr

    def analyze_regime_and_volatility(self, ohlcv):
        """Backwards-compatible 2-tuple wrapper returning (regime, vol_state)."""
        regime, vol_state, _ = self.analyze_metrics(ohlcv)
        return regime, vol_state

    def run_regime_cycle(self):
        """Executes a full sweep of the market to update structural states, chart indicators, and ATR."""
        pairs = self.get_active_pairs()
        if not pairs:
            return

        updated_count = 0
        now_str = datetime.now(timezone.utc).isoformat()
        fetch_limit = int(REGIME_CONFIG.get("ohlcv_fetch_limit", 250))

        for pair in pairs:
            ohlcv = self.fetch_klines(pair, timeframe='1h', limit=fetch_limit)
            if not ohlcv:
                continue

            regime, vol_state, atr = self.analyze_metrics(ohlcv)
            chart = analyze_chart_metrics(ohlcv)

            existing = execute_query("SELECT id FROM market_regimes WHERE pair = ?", (pair,), fetch_one=True)
            if existing:
                execute_query(
                    """
                    UPDATE market_regimes
                    SET regime = ?, volatility_state = ?,
                        ema9 = ?, ema21 = ?, ema50 = ?, ema200 = ?, ema_spread_pct = ?,
                        rsi14 = ?, prev_rsi14 = ?, adx14 = ?,
                        high_24h = ?, low_24h = ?, prev_high = ?, prev_low = ?, prev_close = ?,
                        last_open = ?, last_close = ?, last_candle_ts = ?, updated_at = ?
                    WHERE pair = ?
                    """,
                    (
                        regime, vol_state,
                        chart["ema9"], chart["ema21"], chart["ema50"], chart["ema200"], chart["ema_spread_pct"],
                        chart["rsi14"], chart["prev_rsi14"], chart["adx14"],
                        chart["high_24h"], chart["low_24h"], chart["prev_high"], chart["prev_low"], chart["prev_close"],
                        chart["last_open"], chart["last_close"], chart["last_candle_ts"], now_str, pair,
                    ),
                    commit=True
                )
            else:
                execute_query(
                    """
                    INSERT INTO market_regimes (
                        pair, regime, volatility_state,
                        ema9, ema21, ema50, ema200, ema_spread_pct,
                        rsi14, prev_rsi14, adx14,
                        high_24h, low_24h, prev_high, prev_low, prev_close,
                        last_open, last_close, last_candle_ts, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pair, regime, vol_state,
                        chart["ema9"], chart["ema21"], chart["ema50"], chart["ema200"], chart["ema_spread_pct"],
                        chart["rsi14"], chart["prev_rsi14"], chart["adx14"],
                        chart["high_24h"], chart["low_24h"], chart["prev_high"], chart["prev_low"], chart["prev_close"],
                        chart["last_open"], chart["last_close"], chart["last_candle_ts"], now_str,
                    ),
                    commit=True
                )

            if atr > 0:
                execute_query("UPDATE trading_pairs SET atr = ? WHERE pair = ?", (atr, pair), commit=True)

            if pair == "BTC/USDT":
                m_state, er, _ = classify_btc_market_state(ohlcv)
                MARKET_STATE["btc_market_state"] = m_state
                MARKET_STATE["btc_efficiency_ratio"] = er
                MARKET_STATE["btc_macro_spread_pct"] = chart["ema_spread_pct"]
                MARKET_STATE["btc_adx14"] = chart["adx14"]
                if chart["ema9"] > chart["ema21"] > chart["ema50"] > 0:
                    MARKET_STATE["btc_ema_stack"] = "BULLISH"
                elif 0 < chart["ema9"] < chart["ema21"] < chart["ema50"]:
                    MARKET_STATE["btc_ema_stack"] = "BEARISH"
                else:
                    MARKET_STATE["btc_ema_stack"] = "NEUTRAL"

            updated_count += 1
            time.sleep(0.1) # Anti-rate-limit spacing

        add_log("INFO", "regime_manager", f"Regime Cycle Complete. Updated Variance, Chart Indicators & ATR for {updated_count} pairs.")

    def start(self):
        """Infinite loop to continuously calculate statistical drift."""
        add_log("INFO", "regime_manager", "Quantitative Regime Brain Online. Calculating Market Variance.")
        while True:
            try:
                self.run_regime_cycle()
            except Exception as e:
                add_log("ERROR", "regime_manager", f"Critical math fault in regime loop: {e}")
            time.sleep(self.tick_interval)

if __name__ == "__main__":
    manager = RegimeManager()
    manager.start()