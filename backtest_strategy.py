"""
ApexTick Historical Strategy Backtester (Zero-Lookahead Portfolio Simulator)

Verifies the upgraded MTF Trend/Breakout Futures + Macro-Gated Spot strategies
directly from Binance historical OHLCV candles (via data-api.binance.vision)
using the exact indicator functions in regime_manager.py and parameters in config.py.

Usage:
    python3 backtest_strategy.py --days 180
    python3 backtest_strategy.py --days 60 --spread 1.8 --adx 25
"""
import argparse
import json
import time
import urllib.request
from pathlib import Path

from config import FUTURES_CONFIG, SPOT_CONFIG, REGIME_CONFIG
from regime_manager import compute_ema_series, compute_rsi_series

DEFAULT_SYMBOLS = [
    "SOLUSDT", "XRPUSDT", "DOGEUSDT", "SUIUSDT", "ADAUSDT", "NEARUSDT", "LDOUSDT",
    "LINKUSDT", "AVAXUSDT", "UNIUSDT", "AAVEUSDT", "ARBUSDT", "INJUSDT", "ZECUSDT",
]
CACHE_DIR = Path("/tmp/apextick_backtest_cache")


def fetch_klines(symbol: str, interval: str, days: int) -> list:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"{symbol}_{interval}_{days}d.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text())

    end_ms = int(time.time() * 1000)
    start_ms = end_ms - days * 86400 * 1000
    rows = []
    cur = start_ms
    while cur < end_ms:
        url = (
            f"https://data-api.binance.vision/api/v3/klines"
            f"?symbol={symbol}&interval={interval}&startTime={cur}&endTime={end_ms}&limit=1000"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "ApexTick-Backtest/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            batch = json.loads(resp.read().decode())
        if not batch:
            break
        for k in batch:
            rows.append([int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])])
        last_ts = int(batch[-1][0])
        if last_ts <= cur or len(batch) < 1000:
            break
        cur = last_ts + 1
        time.sleep(0.05)

    cache_file.write_text(json.dumps(rows))
    return rows


def _atr_series(k: list, n: int = 14) -> list[float]:
    out = [0.0] * len(k)
    tr = []
    for i in range(1, len(k)):
        tr.append(max(k[i][2] - k[i][3], abs(k[i][2] - k[i - 1][4]), abs(k[i][3] - k[i - 1][4])))
        if i >= n:
            out[i] = sum(tr[-n:]) / n
    return out


def _adx_series(k: list, n: int = 14) -> list[float]:
    out = [0.0] * len(k)
    if len(k) < n * 2 + 2:
        return out
    tr_s = dm_p_s = dm_m_s = 0.0
    dxs = []
    for i in range(1, len(k)):
        tr = max(k[i][2] - k[i][3], abs(k[i][2] - k[i - 1][4]), abs(k[i][3] - k[i - 1][4]))
        up = k[i][2] - k[i - 1][2]
        dn = k[i - 1][3] - k[i][3]
        dmp = up if (up > dn and up > 0.0) else 0.0
        dmm = dn if (dn > up and dn > 0.0) else 0.0
        if i <= n:
            tr_s += tr
            dm_p_s += dmp
            dm_m_s += dmm
        else:
            tr_s = tr_s - tr_s / n + tr
            dm_p_s = dm_p_s - dm_p_s / n + dmp
            dm_m_s = dm_m_s - dm_m_s / n + dmm
        if i >= n and tr_s > 0.0:
            dip = 100.0 * dm_p_s / tr_s
            dim = 100.0 * dm_m_s / tr_s
            dx = (100.0 * abs(dip - dim) / (dip + dim)) if (dip + dim) > 0.0 else 0.0
            dxs.append(dx)
            if len(dxs) == n:
                out[i] = sum(dxs) / n
            elif len(dxs) > n:
                out[i] = (out[i - 1] * (n - 1) + dx) / n
    return out


def _structure_edge_at_price(
    klines: list,
    i: int,
    direction: str,
    price: float,
    min_stop_pct: float = 1.5,
    max_stop_pct: float = 5.5,
    min_gap: float = 0.002,
    max_ob_lookback: int = 10,
) -> float | None:
    """
    Zero-lookahead OB/FVG edge at `price` using only candles that closed before bar i.
    Same gap/OB rules as smart_money_concepts.map_structure (1h proxy; live uses 15m).
    Returns the narrowest valid zone-edge stop, or None.
    """
    if i < 5 or price <= 0:
        return None
    zone_dir = "BULLISH" if direction == "LONG" else "BEARISH"
    # Formation uses candles through i-1 so the signal bar cannot invent structure.
    end = i  # exclusive upper bound for formation index in map_structure terms
    candidates = []
    for idx in range(2, end - 1):
        c1_high, c1_low = klines[idx - 2][2], klines[idx - 2][3]
        c2_open, c2_close = klines[idx - 1][1], klines[idx - 1][4]
        c3_high, c3_low = klines[idx][2], klines[idx][3]
        zones = []
        if c1_high < c3_low and c2_close > c2_open:
            if (c3_low - c1_high) / c1_high >= min_gap:
                zones.append(("BULLISH", c3_low, c1_high, idx))
                for j in range(idx - 2, max(idx - 2 - max_ob_lookback, -1), -1):
                    if klines[j][4] < klines[j][1]:
                        zones.append(("BULLISH", klines[j][2], klines[j][3], idx))
                        break
        elif c1_low > c3_high and c2_close < c2_open:
            if (c1_low - c3_high) / c3_high >= min_gap:
                zones.append(("BEARISH", c1_low, c3_high, idx))
                for j in range(idx - 2, max(idx - 2 - max_ob_lookback, -1), -1):
                    if klines[j][4] > klines[j][1]:
                        zones.append(("BEARISH", klines[j][2], klines[j][3], idx))
                        break
        for zdir, top, bottom, form_i in zones:
            if zdir != zone_dir or top <= bottom:
                continue
            # Invalidate / mitigate against later closed candles before the signal bar.
            dead = False
            tapped = False
            for c in klines[form_i + 1 : i]:
                high, low = c[2], c[3]
                if zdir == "BULLISH":
                    if low < bottom:
                        dead = True
                        break
                    if low <= top:
                        tapped = True
                else:
                    if high > top:
                        dead = True
                        break
                    if high >= bottom:
                        tapped = True
            if dead:
                continue
            # Live accepts PENDING or MITIGATED; require at least a tap or price inside now.
            buffer = price * 0.002
            if not (bottom <= price + buffer and top >= price - buffer):
                continue
            edge = bottom if direction == "LONG" else top
            if (direction == "LONG" and price < edge) or (direction == "SHORT" and price > edge):
                continue
            stop_pct = abs(price - edge) / price * 100.0
            if stop_pct < min_stop_pct or stop_pct > max_stop_pct:
                continue
            candidates.append((top - bottom, edge, tapped))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])  # narrowest zone first
    return candidates[0][1]


def run_backtest(
    btc_klines: list,
    alt_klines: dict[str, list],
    spread_min: float | None = None,
    adx_min: float | None = None,
    pause_on_btc_chop: bool | None = None,
    throttle_on_btc_chop: bool | None = None,
    require_market_structure: bool | None = None,
    structure_stop_preferred: bool | None = None,
) -> dict:
    """Runs zero-lookahead portfolio backtests for both Futures and Spot on preloaded 1h candles.

    Futures now mirrors live chop handling:
      - pause_on_btc_chop: hard-skip new entries while Kaufman ER labels BTC as CHOP
      - throttle_on_btc_chop: when pause is off, CHOP uses CAUTION risk/slots
      - require_market_structure: MTF signals also need an OB/FVG at price (1h proxy)
    """
    spread_min = float(FUTURES_CONFIG["min_btc_macro_spread_pct"] if spread_min is None else spread_min)
    adx_min = float(FUTURES_CONFIG["min_adx"] if adx_min is None else adx_min)
    pause_chop = bool(FUTURES_CONFIG.get("pause_on_btc_chop", True) if pause_on_btc_chop is None else pause_on_btc_chop)
    throttle_chop = bool(FUTURES_CONFIG.get("throttle_on_btc_chop", True) if throttle_on_btc_chop is None else throttle_on_btc_chop)
    req_structure = bool(
        FUTURES_CONFIG.get("require_market_structure", True)
        if require_market_structure is None
        else require_market_structure
    )
    struct_stop = bool(
        FUTURES_CONFIG.get("structure_stop_preferred", True)
        if structure_stop_preferred is None
        else structure_stop_preferred
    )
    min_stop_pct = float(FUTURES_CONFIG.get("min_stop_pct", 1.5))
    max_stop_pct = float(FUTURES_CONFIG.get("max_stop_pct", 5.5))

    bc = [x[4] for x in btc_klines]
    be9 = compute_ema_series(bc, 9)
    be21 = compute_ema_series(bc, 21)
    be50 = compute_ema_series(bc, 50)
    be200 = compute_ema_series(bc, 200)
    badx = _adx_series(btc_klines, 14)

    # Precompute BTC market state per bar (same rules as classify_btc_market_state, O(n)).
    er_lookback = max(2, int(REGIME_CONFIG.get("er_lookback_candles", 12)))
    er_chop = float(REGIME_CONFIG.get("er_chop_threshold", 0.25))
    shock_4h = float(REGIME_CONFIG.get("shock_4h_move_pct", 3.5))
    btc_state = ["TREND"] * len(btc_klines)
    chop_hours = trend_hours = shock_hours = 0
    for i in range(max(210, er_lookback), len(btc_klines)):
        c_now = bc[i]
        c_4h = bc[i - 4] if i >= 4 else bc[0]
        pct_4h = ((c_now - c_4h) / c_4h) * 100.0 if c_4h > 0 else 0.0
        window = bc[i - er_lookback : i + 1]
        net_move = abs(window[-1] - window[0])
        path_len = sum(abs(window[j] - window[j - 1]) for j in range(1, len(window)))
        er = (net_move / path_len) if path_len > 0 else 0.0
        if abs(pct_4h) >= shock_4h:
            state = "SHOCK"
        elif er < er_chop:
            state = "CHOP"
        else:
            state = "TREND"
        btc_state[i] = state
        if i < len(btc_klines) - 1:  # match eval loop range stats
            if state == "CHOP":
                chop_hours += 1
            elif state == "SHOCK":
                shock_hours += 1
            else:
                trend_hours += 1

    data = {}
    for sym, k in alt_klines.items():
        if len(k) < 220:
            continue
        c = [x[4] for x in k]
        data[sym] = {
            "k": k,
            "e9": compute_ema_series(c, 9),
            "e21": compute_ema_series(c, 21),
            "e50": compute_ema_series(c, 50),
            "e200": compute_ema_series(c, 200),
            "rsi": compute_rsi_series(c, 14),
            "atr": _atr_series(k, 14),
            "adx": _adx_series(k, 14),
        }

    # --- 1. FUTURES PORTFOLIO ---
    f_fee = float(FUTURES_CONFIG["fee_pct"]) / 100.0
    f_slip = float(FUTURES_CONFIG["paper_slippage_pct"]) / 100.0
    lev = int(FUTURES_CONFIG["leverage"])
    f_max_pos_normal = int(FUTURES_CONFIG["max_open_positions"])
    f_max_pos_caution = max(1, min(int(FUTURES_CONFIG.get("caution_max_positions", 2)), f_max_pos_normal))
    f_risk_pct_normal = float(FUTURES_CONFIG["risk_per_trade_pct"]) / 100.0
    f_risk_pct_caution = f_risk_pct_normal * float(FUTURES_CONFIG.get("caution_risk_multiplier", 0.50))
    f_eq = float(FUTURES_CONFIG["capital_cap_usdt"])
    f_start = f_eq
    f_peak = f_eq
    f_max_dd = 0.0
    f_pos = {}
    f_cd = {}
    f_trades = []
    entries_total = 0
    entries_in_chop = 0
    entries_blocked_by_pause = 0
    entries_blocked_by_structure = 0
    entries_with_structure = 0
    macro_on_hours = 0
    macro_on_but_chop_hours = 0

    for i in range(210, len(btc_klines) - 1):
        b_spread = (be50[i] - be200[i]) / be200[i] * 100.0 if be200[i] > 0 else 0.0
        btc_bull = b_spread >= spread_min and be9[i] > be21[i] > be50[i] and badx[i] >= adx_min
        btc_bear = b_spread <= -spread_min and be9[i] < be21[i] < be50[i] and badx[i] >= adx_min
        m_state = btc_state[i]
        in_chop = m_state == "CHOP"
        if btc_bull or btc_bear:
            macro_on_hours += 1
            if in_chop:
                macro_on_but_chop_hours += 1

        # CAUTION throttle when pause is off and BTC is CHOP/SHOCK
        caution = (in_chop and throttle_chop) or (m_state == "SHOCK" and bool(FUTURES_CONFIG.get("throttle_on_btc_shock", True)))
        f_max_pos = f_max_pos_caution if caution else f_max_pos_normal
        f_risk_pct = f_risk_pct_caution if caution else f_risk_pct_normal

        for sym in list(f_pos.keys()):
            pos = f_pos[sym]
            d = data[sym]
            if i >= len(d["k"]):
                continue
            _, _, h, l, c, _ = d["k"][i]
            dr, ep, sl, hsl, tp1, tp2 = pos["dir"], pos["ep"], pos["sl"], pos["hsl"], pos["tp1"], pos["tp2"]
            pos["wm"] = max(pos["wm"], h) if dr == "LONG" else min(pos["wm"], l)
            closed, reason, px = False, "", c
            if not pos["tp1_hit"]:
                if dr == "LONG":
                    if l <= hsl:
                        closed, reason, px = True, "HARD_SL", hsl
                    elif c <= sl:
                        closed, reason, px = True, "CANDLE_SL", c
                else:
                    if h >= hsl:
                        closed, reason, px = True, "HARD_SL", hsl
                    elif c >= sl:
                        closed, reason, px = True, "CANDLE_SL", c
            if not closed and pos["tp1_hit"]:
                tr_px = pos["wm"] - d["atr"][i] * float(FUTURES_CONFIG["trailing_atr_multiplier"]) if dr == "LONG" else pos["wm"] + d["atr"][i] * float(FUTURES_CONFIG["trailing_atr_multiplier"])
                if (dr == "LONG" and c <= tr_px and tr_px > ep) or (dr == "SHORT" and c >= tr_px and tr_px < ep):
                    closed, reason, px = True, "TRAIL", c
                elif (dr == "LONG" and l <= ep) or (dr == "SHORT" and h >= ep):
                    closed, reason, px = True, "BE", ep
            if not closed and not pos["tp1_hit"]:
                if (dr == "LONG" and h >= tp1) or (dr == "SHORT" and l <= tp1):
                    cm = pos["orig"] * float(FUTURES_CONFIG["tp1_close_ratio"])
                    fill = tp1 * (1.0 - f_slip) if dr == "LONG" else tp1 * (1.0 + f_slip)
                    ret = ((fill - ep) / ep if dr == "LONG" else (ep - fill) / ep) * lev
                    p = cm * ret - cm * lev * f_fee
                    pos["banked"] += p
                    f_eq += p
                    pos["rem"] -= cm
                    pos["tp1_hit"] = True
                    pos["sl"] = ep
            if not closed and pos["tp1_hit"] and not pos["tp2_hit"]:
                if (dr == "LONG" and h >= tp2) or (dr == "SHORT" and l <= tp2):
                    cm = pos["orig"] * float(FUTURES_CONFIG["tp2_close_ratio"])
                    fill = tp2 * (1.0 - f_slip) if dr == "LONG" else tp2 * (1.0 + f_slip)
                    ret = ((fill - ep) / ep if dr == "LONG" else (ep - fill) / ep) * lev
                    p = cm * ret - cm * lev * f_fee
                    pos["banked"] += p
                    f_eq += p
                    pos["rem"] -= cm
                    pos["tp2_hit"] = True
            if not closed and (i - pos["bar"]) >= int(FUTURES_CONFIG["max_hold_hours"]):
                closed, reason, px = True, "TIME", c
            if closed:
                if pos["rem"] > 1e-6:
                    fill = px * (1.0 - f_slip) if dr == "LONG" else px * (1.0 + f_slip)
                    ret = ((fill - ep) / ep if dr == "LONG" else (ep - fill) / ep) * lev
                    p = pos["rem"] * ret - pos["rem"] * lev * f_fee
                    pos["banked"] += p
                    f_eq += p
                f_trades.append(pos["banked"])
                del f_pos[sym]
                f_cd[sym] = i + (4 if "SL" in reason else 1)
                f_peak = max(f_peak, f_eq)
                f_max_dd = min(f_max_dd, (f_eq - f_peak) / f_peak * 100.0)

        if pause_chop and in_chop:
            if btc_bull or btc_bear:
                entries_blocked_by_pause += 1
            continue
        if len(f_pos) >= f_max_pos or (not btc_bull and not btc_bear):
            continue
        cands = []
        for sym, d in data.items():
            if sym in f_pos or i < f_cd.get(sym, 0) or i >= len(d["k"]) or d["atr"][i] <= 0:
                continue
            _, o, h, l, c, _ = d["k"][i]
            e9, e21, e50, e200, a, ca = d["e9"][i], d["e21"][i], d["e50"][i], d["e200"][i], d["atr"][i], d["adx"][i]
            c_spread = (e50 - e200) / e200 * 100.0 if e200 > 0 else 0.0
            ext21 = (c / e21 - 1.0) * 100.0
            hi24 = max(d["k"][j][2] for j in range(i - 24, i))
            lo24 = min(d["k"][j][3] for j in range(i - 24, i))
            sig = None
            if btc_bull and c_spread >= spread_min and e9 > e21 > e50 and ca >= adx_min and -2.0 <= ext21 <= 1.2 and c > o and c > d["k"][i - 1][2] and 42 <= d["rsi"][i - 1] <= 62:
                dist = max(c * 0.015, 1.8 * a)
                if dist / c <= 0.05:
                    sig = ("LONG", c - dist, c - dist * 1.6, c + dist * 2.2, c + dist * 4.5, ca + c_spread)
            elif btc_bear and c_spread <= -spread_min and e9 < e21 < e50 and ca >= adx_min and -1.2 <= ext21 <= 2.0 and c < o and c < d["k"][i - 1][3] and 38 <= d["rsi"][i - 1] <= 58:
                dist = max(c * 0.015, 1.8 * a)
                if dist / c <= 0.05:
                    sig = ("SHORT", c + dist, c + dist * 1.6, c - dist * 2.2, c - dist * 4.5, ca + abs(c_spread))
            if sig is None:
                if btc_bull and c_spread >= spread_min and e21 > e50 and ca >= adx_min and c > hi24:
                    dist = max(c * 0.018, 2.0 * a)
                    if dist / c <= 0.055:
                        sig = ("LONG", c - dist, c - dist * 1.6, c + dist * 2.5, c + dist * 5.0, ca + c_spread)
                elif btc_bear and c_spread <= -spread_min and e21 < e50 and ca >= adx_min and c < lo24:
                    dist = max(c * 0.018, 2.0 * a)
                    if dist / c <= 0.055:
                        sig = ("SHORT", c + dist, c + dist * 1.6, c - dist * 2.5, c - dist * 5.0, ca + abs(c_spread))
            if sig:
                dr0 = sig[0]
                edge = _structure_edge_at_price(
                    d["k"], i, dr0, c, min_stop_pct=min_stop_pct, max_stop_pct=max_stop_pct
                )
                if req_structure and edge is None:
                    entries_blocked_by_structure += 1
                    continue
                score = sig[5] + (5.0 if edge is not None else 0.0)
                cands.append((score, sym, c, sig, edge))
        cands.sort(reverse=True)
        for _, sym, c, sig, edge in cands:
            if len(f_pos) >= f_max_pos:
                break
            dr, sl, hsl, tp1, tp2, _ = sig
            if edge is not None and struct_stop:
                dist = abs(c - edge)
                orig_risk = abs(c - sl) if abs(c - sl) > 1e-12 else dist
                tp1_mult = abs(tp1 - c) / orig_risk if orig_risk > 0 else 2.2
                tp2_mult = abs(tp2 - c) / orig_risk if orig_risk > 0 else 4.5
                sl = edge
                hsl = c - dist * 1.6 if dr == "LONG" else c + dist * 1.6
                tp1 = c + dist * tp1_mult if dr == "LONG" else c - dist * tp1_mult
                tp2 = c + dist * tp2_mult if dr == "LONG" else c - dist * tp2_mult
            ep = c * (1.0 + f_slip) if dr == "LONG" else c * (1.0 - f_slip)
            eff = abs(ep - sl) / ep + 2.0 * f_fee + 2.0 * f_slip
            margin = min((f_eq * f_risk_pct) / (lev * max(eff, 1e-6)), f_eq * 0.10)
            ef = margin * lev * f_fee
            f_eq -= ef
            f_pos[sym] = {
                "dir": dr, "ep": ep, "sl": sl, "hsl": hsl, "tp1": tp1, "tp2": tp2,
                "orig": margin, "rem": margin, "banked": -ef, "tp1_hit": False, "tp2_hit": False, "wm": ep, "bar": i,
            }
            entries_total += 1
            if edge is not None:
                entries_with_structure += 1
            if in_chop:
                entries_in_chop += 1

    # --- 2. SPOT PORTFOLIO ---
    s_fee = float(SPOT_CONFIG["fee_pct"]) / 100.0
    s_slip = 0.0003
    s_max_pos = int(SPOT_CONFIG["max_open_positions"])
    s_cash = float(SPOT_CONFIG["capital_cap_usdt"])
    s_start = s_cash
    s_peak = s_cash
    s_max_dd = 0.0
    s_pos = {}
    s_cd = {}
    s_trades = []

    for i in range(210, len(btc_klines) - 1):
        b_spread = (be50[i] - be200[i]) / be200[i] * 100.0 if be200[i] > 0 else 0.0
        btc_bull = b_spread >= spread_min and be21[i] > be50[i] and badx[i] >= adx_min
        btc_exit = (
            bool(SPOT_CONFIG.get("macro_bear_exit_enabled", False))
            and b_spread < float(SPOT_CONFIG["macro_flip_exit_spread_pct"])
            and be21[i] < be50[i]
        )

        for sym in list(s_pos.keys()):
            pos = s_pos[sym]
            d = data[sym]
            if i >= len(d["k"]):
                continue
            _, _, h, l, c, _ = d["k"][i]
            ep = pos["ep"]
            pos["wm"] = max(pos["wm"], h)
            closed, px = False, c
            if not pos["tp1"]:
                if l <= pos["hsl"]:
                    closed, px = True, pos["hsl"]
                elif c <= pos["sl"]:
                    closed, px = True, c
                elif h >= pos["tp1_px"]:
                    cm = pos["orig"] * float(SPOT_CONFIG["tp1_close_ratio"])
                    fill = pos["tp1_px"] * (1.0 - s_slip)
                    proceeds = cm * (fill / ep) * (1.0 - s_fee)
                    s_cash += proceeds
                    pos["banked"] += proceeds - cm
                    pos["rem"] -= cm
                    pos["tp1"] = True
                    pos["sl"] = ep * 1.003
            else:
                tr_px = pos["wm"] - d["atr"][i] * float(SPOT_CONFIG["trailing_atr_multiplier"])
                if c <= tr_px and tr_px > ep:
                    closed, px = True, c
                elif c <= pos["sl"]:
                    closed, px = True, c
            if not closed and btc_exit:
                closed, px = True, c
            if closed:
                if pos["rem"] > 1e-6:
                    fill = px * (1.0 - s_slip)
                    proceeds = pos["rem"] * (fill / ep) * (1.0 - s_fee)
                    s_cash += proceeds
                    pos["banked"] += proceeds - pos["rem"]
                s_trades.append(pos["banked"])
                del s_pos[sym]
                s_cd[sym] = i + 4
                eq = s_cash + sum(p["rem"] for p in s_pos.values())
                s_peak = max(s_peak, eq)
                s_max_dd = min(s_max_dd, (eq - s_peak) / s_peak * 100.0)

        if len(s_pos) >= s_max_pos or not btc_bull:
            continue
        cands = []
        for sym, d in data.items():
            if sym in s_pos or i < s_cd.get(sym, 0) or i >= len(d["k"]) or d["atr"][i] <= 0:
                continue
            _, _, _, _, c, _ = d["k"][i]
            e21, e50, e200, a, ca = d["e21"][i], d["e50"][i], d["e200"][i], d["atr"][i], d["adx"][i]
            c_spread = (e50 - e200) / e200 * 100.0 if e200 > 0 else 0.0
            hi24 = max(d["k"][j][2] for j in range(i - 24, i))
            if c_spread >= spread_min and e21 > e50 and ca >= adx_min and c > hi24:
                dist = max(c * 0.025, 2.5 * a)
                if dist / c <= 0.07:
                    cands.append((ca + c_spread, sym, c, dist))
        cands.sort(reverse=True)
        for _, sym, c, dist in cands:
            if len(s_pos) >= s_max_pos:
                break
            eq = s_cash + sum(p["rem"] for p in s_pos.values())
            pos_usd = min(eq * 0.15, float(SPOT_CONFIG["max_trade_usdt"]), s_cash / (1.0 + s_fee))
            if pos_usd < float(SPOT_CONFIG["min_trade_usdt"]):
                continue
            ep = c * (1.0 + s_slip)
            s_cash -= pos_usd * (1.0 + s_fee)
            s_pos[sym] = {
                "ep": ep, "sl": ep - dist, "hsl": ep - dist * 1.5, "tp1_px": ep + dist * 2.0,
                "orig": pos_usd, "rem": pos_usd, "banked": -pos_usd * s_fee, "tp1": False, "wm": ep,
            }

    s_eq = s_cash + sum(p["rem"] * (data[sym]["k"][-1][4] / p["ep"]) for sym, p in s_pos.items())

    def _stats(trades, start_eq, end_eq, mdd):
        w = [p for p in trades if p > 0]
        l = [p for p in trades if p <= 0]
        pf = (sum(w) / abs(sum(l))) if sum(l) < 0 else (99.0 if w else 0.0)
        return {
            "trades": len(trades),
            "win_rate_pct": round(len(w) / max(len(trades), 1) * 100.0, 1),
            "start_equity": round(start_eq, 2),
            "end_equity": round(end_eq, 2),
            "return_pct": round((end_eq - start_eq) / start_eq * 100.0, 2),
            "profit_factor": round(pf, 2),
            "max_dd_pct": round(mdd, 2),
        }

    regime_hours = max(chop_hours + trend_hours + shock_hours, 1)
    return {
        "futures": _stats(f_trades, f_start, f_eq, f_max_dd),
        "spot": _stats(s_trades, s_start, s_eq, s_max_dd),
        "combined_return_pct": round(((f_eq + s_eq) - (f_start + s_start)) / (f_start + s_start) * 100.0, 2),
        "settings": {
            "spread_min": spread_min,
            "adx_min": adx_min,
            "pause_on_btc_chop": pause_chop,
            "throttle_on_btc_chop": throttle_chop,
            "require_market_structure": req_structure,
            "structure_stop_preferred": struct_stop,
        },
        "regime": {
            "chop_hours": chop_hours,
            "trend_hours": trend_hours,
            "shock_hours": shock_hours,
            "chop_pct": round(chop_hours / regime_hours * 100.0, 1),
            "macro_on_hours": macro_on_hours,
            "macro_on_but_chop_hours": macro_on_but_chop_hours,
        },
        "futures_entries": {
            "total": entries_total,
            "in_chop": entries_in_chop,
            "blocked_by_pause": entries_blocked_by_pause,
            "blocked_by_structure": entries_blocked_by_structure,
            "with_structure": entries_with_structure,
        },
    }


def main():
    parser = argparse.ArgumentParser(description="Backtest ApexTick upgraded Futures + Spot strategies")
    parser.add_argument("--days", type=int, default=180)
    parser.add_argument("--spread", type=float, default=None)
    parser.add_argument("--adx", type=float, default=None)
    parser.add_argument("--pause-chop", dest="pause_chop", type=str, default=None,
                        help="true/false override for pause_on_btc_chop")
    args = parser.parse_args()

    pause = None
    if args.pause_chop is not None:
        pause = args.pause_chop.strip().lower() in ("1", "true", "yes", "on")

    print(f"Loading {args.days}d 1h Binance candles for BTC + {len(DEFAULT_SYMBOLS)} alts...")
    btc = fetch_klines("BTCUSDT", "1h", args.days)
    alts = {s: fetch_klines(s, "1h", args.days) for s in DEFAULT_SYMBOLS}
    res = run_backtest(btc, alts, spread_min=args.spread, adx_min=args.adx, pause_on_btc_chop=pause)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
