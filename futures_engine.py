import json
import math
import os
import time
from datetime import datetime, timezone
import pandas as pd
import ccxt

# IMPORT THE NEW CONFIG DICTIONARIES
from config import (
    FUTURES_CONFIG,
    MARKET_SCANNER_CONFIG,
    POWDER_KEG_CONFIG,
    DYNAMIC_RISK_CONFIG,
    BINANCE_API_KEY,
    BINANCE_SECRET_KEY,
    exchange as live_exchange,
)
from database import execute_query, execute_update_rowcount, add_log
from btc_decline_signal import is_trading_allowed_by_btc_gate, get_fresh_price, MARKET_STATE
from regime_manager import classify_btc_market_state, analyze_chart_metrics

# =============================================================================
# CONSTANTS & CONFIGURATION
# =============================================================================
FUTURES_ENTRY_COOLDOWN_SECONDS = 600  # Cooldown between new entries per account
STALE_PRICE_THRESHOLD_SECONDS = 300   # Max allowed age for a fallback price

# --- RISK CONTROLS (all tunable in config.py -> FUTURES_CONFIG; these are the fallbacks) ---
MIN_STOP_PCT = FUTURES_CONFIG.get("min_stop_pct", 1.5)                  # stops tighter than this = wick noise
MAX_STOP_PCT = FUTURES_CONFIG.get("max_stop_pct", 5.5)                  # stops wider than this = oversized loss
RISK_PER_TRADE_USDT = FUTURES_CONFIG.get("risk_per_trade_usdt", 1.00)   # floor risk if the stop is hit
RISK_PER_TRADE_PCT = FUTURES_CONFIG.get("risk_per_trade_pct", 1.5)      # equity-% risk scaling (0 = fixed USDT)
MAX_MARGIN_PCT_PER_TRADE = FUTURES_CONFIG.get("max_margin_pct_per_trade", 10.0)  # cap on margin vs balance
PAIR_STOP_COOLDOWN_SECONDS = FUTURES_CONFIG.get("pair_stop_cooldown_seconds", 14400)   # 4h after stop-out
PAIR_CLOSE_COOLDOWN_SECONDS = FUTURES_CONFIG.get("pair_close_cooldown_seconds", 3600)  # 1h after other close
MIN_VOLUME_24H_USD = FUTURES_CONFIG.get("min_volume_24h_usd", 20_000_000)
SKIP_LOG_INTERVAL_SECONDS = FUTURES_CONFIG.get("skip_log_interval_seconds", 300)
PAPER_SLIPPAGE_PCT = FUTURES_CONFIG.get("paper_slippage_pct", 0.02)     # paper fills are this much WORSE than quote
LIVE_SLIPPAGE_BUFFER_PCT = FUTURES_CONFIG.get("live_slippage_buffer_pct", 0.04)

# --- MTF TREND / BREAKOUT & CANDLE-CLOSE SL SETTINGS ---
USE_MTF_TREND_STRATEGY = bool(FUTURES_CONFIG.get("use_mtf_trend_strategy", True))
MIN_BTC_MACRO_SPREAD_PCT = float(FUTURES_CONFIG.get("min_btc_macro_spread_pct", 1.8))
MIN_COIN_MACRO_SPREAD_PCT = float(FUTURES_CONFIG.get("min_coin_macro_spread_pct", 1.8))
MIN_ADX = float(FUTURES_CONFIG.get("min_adx", 20.0))
SL_ATR_MULTIPLIER = float(FUTURES_CONFIG.get("sl_atr_multiplier", 1.8))
BREAKOUT_SL_ATR_MULTIPLIER = float(FUTURES_CONFIG.get("breakout_sl_atr_multiplier", 2.0))
HARD_SL_MULTIPLIER = float(FUTURES_CONFIG.get("hard_sl_multiplier", 1.6))
CANDLE_CLOSE_SL_ENABLED = bool(FUTURES_CONFIG.get("candle_close_sl_enabled", True))
CANDLE_CLOSE_SL_SECONDS = int(FUTURES_CONFIG.get("candle_close_sl_seconds", 900))
TRAILING_ATR_MULTIPLIER = float(FUTURES_CONFIG.get("trailing_atr_multiplier", 2.8))
MAX_HOLD_HOURS = float(FUTURES_CONFIG.get("max_hold_hours", 120))
PAUSE_ON_BTC_CHOP = bool(FUTURES_CONFIG.get("pause_on_btc_chop", True))
BLOCK_IF_HELD_IN_SPOT = bool(FUTURES_CONFIG.get("block_if_held_in_spot", True))
POWDER_KEG_SCORE_BONUS = float(FUTURES_CONFIG.get("powder_keg_score_bonus", 10.0))
SMC_CONFLUENCE_BONUS = float(FUTURES_CONFIG.get("smc_confluence_bonus", 5.0))
REQUIRE_MARKET_STRUCTURE = bool(FUTURES_CONFIG.get("require_market_structure", True))
STRUCTURE_STOP_PREFERRED = bool(FUTURES_CONFIG.get("structure_stop_preferred", True))

# --- SELF-AWARENESS: PROBATION & REGIME CAUTION ---
PROBATION_LOSS_STREAK = FUTURES_CONFIG.get("probation_loss_streak", 3)
PROBATION_RISK_MULTIPLIER = FUTURES_CONFIG.get("probation_risk_multiplier", 0.50)
PROBATION_MAX_POSITIONS = FUTURES_CONFIG.get("probation_max_positions", 2)
PROBATION_WINS_TO_RECOVER = FUTURES_CONFIG.get("probation_wins_to_recover", 3)
CAUTION_RISK_MULTIPLIER = FUTURES_CONFIG.get("caution_risk_multiplier", 0.50)
CAUTION_MAX_POSITIONS = FUTURES_CONFIG.get("caution_max_positions", 2)
THROTTLE_ON_BTC_CHOP = bool(FUTURES_CONFIG.get("throttle_on_btc_chop", True))
THROTTLE_ON_BTC_SHOCK = bool(FUTURES_CONFIG.get("throttle_on_btc_shock", True))


def _paper_fill(price: float, is_buy: bool) -> float:
    """Paper-trading fill price: buys fill a little higher, sells a little lower (slippage)."""
    s = PAPER_SLIPPAGE_PCT / 100.0
    return price * (1.0 + s) if is_buy else price * (1.0 - s)


def current_candle_bucket(now_ts: float | None = None) -> int:
    """Returns the integer candle bucket for candle-close SL evaluation (default 15m = 900s)."""
    sec = max(1, int(CANDLE_CLOSE_SL_SECONDS or 900))
    ts = time.time() if now_ts is None else float(now_ts)
    return int(ts // sec)


# --- SKIP-REASON TRACKING (one summary log line per interval instead of per-tick spam) ---
_SKIP_STATS = {}
_LAST_SKIP_LOG = time.time()
COUNT_ONLY_REASONS = {
    "no_zone_at_price",
    "no_mtf_setup",
    "btc_macro_neutral",
    "btc_chop_pause",
    "account_cooldown",
    "max_positions",
    "probation_max_positions",
    "caution_max_positions",
    "low_margin",
    "btc_gate_block",
    "stale_prices",
    "live_locked",
    "held_in_spot",
}


def _note_skip(reason: str, pair: str):
    bucket = _SKIP_STATS.setdefault(reason, {})
    bucket[pair] = bucket.get(pair, 0) + 1


def _flush_skip_log():
    """Writes a single INFO line summarising why entries were skipped since the last flush."""
    global _LAST_SKIP_LOG
    if not _SKIP_STATS or (time.time() - _LAST_SKIP_LOG) < SKIP_LOG_INTERVAL_SECONDS:
        return
    parts = []
    for reason, pairs in sorted(_SKIP_STATS.items(), key=lambda kv: -sum(kv[1].values())):
        total = sum(pairs.values())
        if reason in COUNT_ONLY_REASONS:
            parts.append(f"{reason}: {total}")
        else:
            top = ", ".join(p for p, _ in sorted(pairs.items(), key=lambda kv: -kv[1])[:3])
            parts.append(f"{reason}: {total} ({top})")
    add_log("INFO", "futures_skips", f"Entry skips (last {SKIP_LOG_INTERVAL_SECONDS}s) -> " + " | ".join(parts))
    _SKIP_STATS.clear()
    _LAST_SKIP_LOG = time.time()


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def get_live_price_safely(pair: str) -> float:
    """
    Fresh stream price first, then a recently-updated database price. Returns 0.0 when prices are
    stale, so the engine does nothing rather than act on old data.
    """
    p = get_fresh_price(pair)
    if p > 0:
        return p

    p_row = execute_query("SELECT last_price, updated_at FROM trading_pairs WHERE pair = ?", (pair,), fetch_one=True)
    if p_row and p_row.get("last_price") and float(p_row["last_price"]) > 0:
        try:
            if _seconds_since(p_row["updated_at"]) <= STALE_PRICE_THRESHOLD_SECONDS:
                return float(p_row["last_price"])
        except Exception:
            pass
    return 0.0


def calculate_futures_macro_trend() -> str:
    """Calculates 9-EMA and 21-EMA crossover on BTC to determine short-term bias."""
    klines = MARKET_STATE.get("klines_1h", [])
    if len(klines) < 21:
        return "NEUTRAL"

    closes = [float(k["c"]) for k in klines if float(k.get("c", 0)) > 0]
    if len(closes) < 21:
        return "NEUTRAL"

    series = pd.Series(closes)
    ema_9 = float(series.ewm(span=9, adjust=False).mean().iloc[-1])
    ema_21 = float(series.ewm(span=21, adjust=False).mean().iloc[-1])

    if ema_9 > ema_21:
        return "BULLISH"
    elif ema_9 < ema_21:
        return "BEARISH"
    return "NEUTRAL"


def get_btc_macro_context() -> dict:
    """
    Returns BTC macro trend metrics for MTF strategy gating:
      direction: 'BULLISH' | 'BEARISH' | 'NEUTRAL'
      ema_spread_pct, adx14, ema9, ema21, ema50, ema200
    Reads market_regimes['BTC/USDT'] first, falling back to MARKET_STATE['klines_1h'] if needed.
    """
    row = execute_query(
        """SELECT ema9, ema21, ema50, ema200, ema_spread_pct, adx14
           FROM market_regimes WHERE pair = 'BTC/USDT'""",
        fetch_one=True,
    )
    e9 = float((row or {}).get("ema9") or 0.0)
    e21 = float((row or {}).get("ema21") or 0.0)
    e50 = float((row or {}).get("ema50") or 0.0)
    e200 = float((row or {}).get("ema200") or 0.0)
    spread = float((row or {}).get("ema_spread_pct") or 0.0)
    adx14 = float((row or {}).get("adx14") or 0.0)

    if e200 <= 0.0 or adx14 <= 0.0:
        klines = MARKET_STATE.get("klines_1h") or []
        if len(klines) >= 200:
            chart = analyze_chart_metrics(klines, drop_forming_live_bar=True)
            e9, e21, e50, e200 = chart["ema9"], chart["ema21"], chart["ema50"], chart["ema200"]
            spread, adx14 = chart["ema_spread_pct"], chart["adx14"]

    direction = "NEUTRAL"
    if e200 > 0.0 and adx14 >= MIN_ADX:
        if spread >= MIN_BTC_MACRO_SPREAD_PCT and e9 > e21 > e50:
            direction = "BULLISH"
        elif spread <= -MIN_BTC_MACRO_SPREAD_PCT and e9 < e21 < e50:
            direction = "BEARISH"

    return {
        "direction": direction,
        "ema9": e9,
        "ema21": e21,
        "ema50": e50,
        "ema200": e200,
        "ema_spread_pct": spread,
        "adx14": adx14,
    }


def evaluate_futures_setup(
    pair: str,
    current_price: float,
    atr: float,
    regime_row: dict,
    btc_macro: dict,
    oi_spot_ratio: float = 0.0,
) -> dict | None:
    """
    Evaluates one altcoin's 1h chart metrics against the MTF + market-structure strategy:
      - Setup A (PB): Macro + 1h EMA9/21/50 trend alignment + ADX >= MIN_ADX + pullback to EMA21 + reversal bar.
      - Setup B (BRK): Macro + 1h EMA21/50 trend alignment + ADX >= MIN_ADX + 24h high/low breakout.
      - Structure gate (default ON): price must sit in a matching OB/FVG (BULLISH for LONG, BEARISH for SHORT).
        When structure_stop_preferred, SL/TP are anchored to the zone edge (structural stop).
    Returns a candidate dict with direction, setup_type, sl, hard_sl, tp1, tp2, score, reason, or None.
    """
    btc_dir = btc_macro.get("direction", "NEUTRAL")
    if btc_dir not in ("BULLISH", "BEARISH") or not regime_row or current_price <= 0:
        return None

    e9 = float(regime_row.get("ema9") or 0.0)
    e21 = float(regime_row.get("ema21") or 0.0)
    e50 = float(regime_row.get("ema50") or 0.0)
    e200 = float(regime_row.get("ema200") or 0.0)
    spread = float(regime_row.get("ema_spread_pct") or 0.0)
    adx14 = float(regime_row.get("adx14") or 0.0)
    prev_rsi = float(regime_row.get("prev_rsi14") or 50.0)
    high_24h = float(regime_row.get("high_24h") or 0.0)
    low_24h = float(regime_row.get("low_24h") or 0.0)
    prev_high = float(regime_row.get("prev_high") or 0.0)
    prev_low = float(regime_row.get("prev_low") or 0.0)
    last_open = float(regime_row.get("last_open") or 0.0)
    last_close = float(regime_row.get("last_close") or 0.0)

    if e200 <= 0.0 or e21 <= 0.0 or adx14 < MIN_ADX or atr <= 0.0:
        return None

    ext21 = ((last_close if last_close > 0 else current_price) / e21 - 1.0) * 100.0
    setup_type = None
    target_dir = None
    sl_dist = 0.0
    tp1_mult = float(FUTURES_CONFIG.get("risk_reward_multiplier", 2.2))
    tp2_mult = float(FUTURES_CONFIG.get("tp2_risk_reward_multiplier", 4.5))

    # --- SETUP A: TREND PULLBACK (PB) ---
    if (
        btc_dir == "BULLISH"
        and spread >= MIN_COIN_MACRO_SPREAD_PCT
        and e9 > e21 > e50
        and -2.0 <= ext21 <= 1.2
        and last_close > last_open > 0
        and prev_high > 0
        and last_close > prev_high
        and 42.0 <= prev_rsi <= 62.0
    ):
        dist = max(current_price * (MIN_STOP_PCT / 100.0), SL_ATR_MULTIPLIER * atr)
        if (dist / current_price * 100.0) <= min(MAX_STOP_PCT, 5.0):
            setup_type, target_dir, sl_dist = "PB", "LONG", dist
    elif (
        btc_dir == "BEARISH"
        and spread <= -MIN_COIN_MACRO_SPREAD_PCT
        and e9 < e21 < e50
        and -1.2 <= ext21 <= 2.0
        and 0 < last_close < last_open
        and prev_low > 0
        and last_close < prev_low
        and 38.0 <= prev_rsi <= 58.0
    ):
        dist = max(current_price * (MIN_STOP_PCT / 100.0), SL_ATR_MULTIPLIER * atr)
        if (dist / current_price * 100.0) <= min(MAX_STOP_PCT, 5.0):
            setup_type, target_dir, sl_dist = "PB", "SHORT", dist

    # --- SETUP B: 24H TREND BREAKOUT (BRK) ---
    if setup_type is None:
        brk_min_stop = max(MIN_STOP_PCT, 1.8)
        if (
            btc_dir == "BULLISH"
            and spread >= MIN_COIN_MACRO_SPREAD_PCT
            and e21 > e50
            and high_24h > 0
            and current_price > high_24h
        ):
            dist = max(current_price * (brk_min_stop / 100.0), BREAKOUT_SL_ATR_MULTIPLIER * atr)
            if (dist / current_price * 100.0) <= MAX_STOP_PCT:
                setup_type, target_dir, sl_dist = "BRK", "LONG", dist
                tp1_mult = float(FUTURES_CONFIG.get("breakout_tp1_multiplier", 2.5))
                tp2_mult = float(FUTURES_CONFIG.get("breakout_tp2_multiplier", 5.0))
        elif (
            btc_dir == "BEARISH"
            and spread <= -MIN_COIN_MACRO_SPREAD_PCT
            and e21 < e50
            and low_24h > 0
            and current_price < low_24h
        ):
            dist = max(current_price * (brk_min_stop / 100.0), BREAKOUT_SL_ATR_MULTIPLIER * atr)
            if (dist / current_price * 100.0) <= MAX_STOP_PCT:
                setup_type, target_dir, sl_dist = "BRK", "SHORT", dist
                tp1_mult = float(FUTURES_CONFIG.get("breakout_tp1_multiplier", 2.5))
                tp2_mult = float(FUTURES_CONFIG.get("breakout_tp2_multiplier", 5.0))

    if not setup_type or not target_dir or sl_dist <= 0:
        return None

    # Market structure gate: aligned OB/FVG at price (main filter alongside MTF).
    smc_ok, smc_reason, ob_edge = check_micro_structure(pair, current_price, target_dir)
    if REQUIRE_MARKET_STRUCTURE and not smc_ok:
        return None

    used_structure_stop = False
    if smc_ok and STRUCTURE_STOP_PREFERRED and ob_edge > 0:
        struct_dist = abs(current_price - float(ob_edge))
        if struct_dist > 0:
            sl_dist = struct_dist
            used_structure_stop = True

    if target_dir == "LONG":
        sl_px = current_price - sl_dist if not used_structure_stop else float(ob_edge)
        hard_sl_px = current_price - (sl_dist * HARD_SL_MULTIPLIER)
        tp1_px = current_price + (sl_dist * tp1_mult)
        tp2_px = current_price + (sl_dist * tp2_mult)
    else:
        sl_px = current_price + sl_dist if not used_structure_stop else float(ob_edge)
        hard_sl_px = current_price + (sl_dist * HARD_SL_MULTIPLIER)
        tp1_px = current_price - (sl_dist * tp1_mult)
        tp2_px = current_price - (sl_dist * tp2_mult)

    score = adx14 + abs(spread)
    powder_keg_hit = bool(
        POWDER_KEG_CONFIG.get("enabled", True)
        and oi_spot_ratio >= float(POWDER_KEG_CONFIG.get("min_oi_spot_ratio", 5.0))
    )
    if powder_keg_hit:
        score += POWDER_KEG_SCORE_BONUS
    if smc_ok:
        score += SMC_CONFLUENCE_BONUS

    tags = [f"MTF_{setup_type}", f"ADX={adx14:.1f}", f"Spread={spread:+.2f}%"]
    if powder_keg_hit:
        tags.append(f"PowderKeg(OI/Spot={oi_spot_ratio:.1f}x)")
    if smc_ok:
        tags.append("STRUCTURE" if REQUIRE_MARKET_STRUCTURE else "SMC_Confluence")
        if used_structure_stop:
            tags.append("StructSL")
        # Keep a short zone hint for logs/dashboard (reason string is truncated in UI sometimes)
        zone_hint = smc_reason.split("|")[0].strip() if smc_reason else "zone"
        tags.append(zone_hint)

    return {
        "pair": pair,
        "direction": target_dir,
        "setup_type": setup_type,
        "price": current_price,
        "atr": atr,
        "sl": sl_px,
        "hard_sl": hard_sl_px,
        "tp1": tp1_px,
        "tp2": tp2_px,
        "risk_distance": sl_dist,
        "score": round(score, 3),
        "adx14": adx14,
        "coin_spread_pct": spread,
        "oi_spot_ratio": oi_spot_ratio,
        "powder_keg": powder_keg_hit,
        "smc_confluence": smc_ok,
        "structure_stop": used_structure_stop,
        "ob_edge": float(ob_edge) if smc_ok and ob_edge else 0.0,
        "reason": " | ".join(tags),
    }


def _seconds_since(iso_str: str) -> float:
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds()


def is_account_on_futures_cooldown(account_id: str, mode: str) -> tuple[bool, int]:
    """Spacing between ANY two entries. Uses the newest trade regardless of status, so
    long-running open runners can no longer hide a trade that just opened/closed."""
    last_trade = execute_query(
        "SELECT opened_at FROM futures_trades WHERE account_id = ? AND trade_mode = ? ORDER BY id DESC LIMIT 1",
        (account_id, mode), fetch_one=True
    )
    if not last_trade:
        return False, 0
    try:
        elapsed = _seconds_since(last_trade["opened_at"])
        if elapsed < FUTURES_ENTRY_COOLDOWN_SECONDS:
            return True, int(FUTURES_ENTRY_COOLDOWN_SECONDS - elapsed)
    except Exception as e:
        add_log("WARNING", "futures_engine", f"Cooldown check could not parse opened_at: {e}")
    return False, 0


def is_pair_on_cooldown(account_id: str, pair: str, mode: str) -> tuple[bool, int, str]:
    """Blocks re-entering the same pair right after it closed. A stop-out
    blocks it for longer (PAIR_STOP_COOLDOWN_SECONDS) than any other close."""
    row = execute_query(
        """SELECT closed_at, close_type FROM futures_trades
           WHERE account_id = ? AND trade_mode = ? AND pair = ? AND status = 'CLOSED'
           ORDER BY id DESC LIMIT 1""",
        (account_id, mode, pair), fetch_one=True
    )
    if not row or not row.get("closed_at"):
        return False, 0, ""
    close_type = str(row.get("close_type") or "")
    is_stop = close_type.startswith("STRUCTURAL SL") or close_type.startswith("HARD SL") or close_type.startswith("CANDLE SL")
    window = PAIR_STOP_COOLDOWN_SECONDS if is_stop else PAIR_CLOSE_COOLDOWN_SECONDS
    try:
        elapsed = _seconds_since(row["closed_at"])
        if elapsed < window:
            return True, int(window - elapsed), close_type
    except Exception as e:
        add_log("WARNING", "futures_engine", f"Pair cooldown could not parse closed_at for {pair}: {e}")
    return False, 0, ""


def get_futures_bot_state(account_id: str, mode: str) -> dict:
    """
    Self-awareness state machine for Futures entries.
    Combines account-level loss-streak PROBATION with BTC-level CAUTION (CHOP/SHOCK):
      - PROBATION (highest priority): after PROBATION_LOSS_STREAK consecutive closed losses
        (pnl <= 0); exits after PROBATION_WINS_TO_RECOVER consecutive winning closes.
      - CAUTION: when BTC 1h structure is CHOP or SHOCK (per Kaufman ER / 4h shock).
      - NORMAL: full risk and full slot budget.
    """
    normal_max = int(FUTURES_CONFIG.get("max_open_positions", 4))
    trigger = int(PROBATION_LOSS_STREAK or 0)
    wins_needed = max(1, int(PROBATION_WINS_TO_RECOVER or 3))
    prob_mult = float(PROBATION_RISK_MULTIPLIER)
    prob_max = max(1, min(int(PROBATION_MAX_POSITIONS), normal_max))
    caut_mult = float(CAUTION_RISK_MULTIPLIER)
    caut_max = max(1, min(int(CAUTION_MAX_POSITIONS), normal_max))

    klines = MARKET_STATE.get("klines_1h") or []
    if len(klines) >= 5:
        m_state, er, pct_4h = classify_btc_market_state(klines)
        MARKET_STATE["btc_market_state"] = m_state
        MARKET_STATE["btc_efficiency_ratio"] = er
    else:
        m_state = MARKET_STATE.get("btc_market_state", "TREND")
        er = float(MARKET_STATE.get("btc_efficiency_ratio", 1.0))
        pct_4h = 0.0

    rows = execute_query(
        """SELECT pnl_usdt FROM futures_trades
           WHERE account_id = ? AND trade_mode = ? AND status = 'CLOSED'
           ORDER BY closed_at DESC, id DESC LIMIT 50""",
        (account_id, mode), fetch_all=True
    ) or []

    state = "NORMAL"
    loss_streak = 0
    recovery_wins = 0
    for row in reversed(rows):
        pnl = float(row.get("pnl_usdt") or 0.0)
        if pnl > 0:
            loss_streak = 0
            if state == "PROBATION":
                recovery_wins += 1
                if recovery_wins >= wins_needed:
                    state = "NORMAL"
                    recovery_wins = 0
        else:
            loss_streak += 1
            recovery_wins = 0
            if trigger > 0 and loss_streak >= trigger:
                state = "PROBATION"

    if state == "PROBATION":
        return {
            "state": "PROBATION",
            "loss_streak": loss_streak,
            "recovery_wins": recovery_wins,
            "risk_multiplier": prob_mult,
            "max_positions": prob_max,
            "market_state": m_state,
            "efficiency_ratio": er,
            "reason": f"Loss streak L{loss_streak} >= {trigger} (risk {int(prob_mult * 100)}%, max {prob_max} slots, {recovery_wins}/{wins_needed} wins to recover)",
        }

    if (m_state == "CHOP" and THROTTLE_ON_BTC_CHOP) or (m_state == "SHOCK" and THROTTLE_ON_BTC_SHOCK):
        detail = f"ER={er:.2f}" if m_state == "CHOP" else f"4h={pct_4h:+.2f}%"
        return {
            "state": "CAUTION",
            "loss_streak": loss_streak,
            "recovery_wins": 0,
            "risk_multiplier": caut_mult,
            "max_positions": caut_max,
            "market_state": m_state,
            "efficiency_ratio": er,
            "reason": f"BTC {m_state} ({detail}; risk {int(caut_mult * 100)}%, max {caut_max} slots)",
        }

    return {
        "state": "NORMAL",
        "loss_streak": loss_streak,
        "recovery_wins": 0,
        "risk_multiplier": 1.0,
        "max_positions": normal_max,
        "market_state": m_state,
        "efficiency_ratio": er,
        "reason": "Normal operation",
    }


def calculate_futures_margin(
    risk_usdt: float,
    leverage: float,
    stop_fraction: float,
    fee_pct: float,
    round_trip_slippage_pct: float,
    min_margin: float,
    max_margin: float,
    available_margin: float,
) -> float:
    """
    Sizes margin so a stop-out including round-trip fees and slippage lands near risk_usdt:
        margin = risk_usdt / (leverage * (stop_fraction + 2 * fee_fraction + round_trip_slippage_fraction))
    Also reserves the entry fee from available_margin so balance cannot go negative.
    """
    effective_stop_frac = stop_fraction + 2.0 * (fee_pct / 100.0) + (round_trip_slippage_pct / 100.0)
    margin_by_risk = risk_usdt / (leverage * max(effective_stop_frac, 1e-9))
    fee_divisor = 1.0 + (leverage * (fee_pct / 100.0))
    affordable_margin = available_margin / max(fee_divisor, 1.0)
    ceiling = min(max_margin, affordable_margin)
    if ceiling < min_margin:
        return max(0.0, ceiling)
    return max(min_margin, min(margin_by_risk, ceiling))


def get_dynamic_margin(available_margin: float, atr: float, current_price: float) -> float:
    """
    LAYER 5 RISK SHIELD: Dynamically sizes margin based on Average True Range.
    Inverses volatility: Higher volatility = smaller capital allocation.
    """
    if not DYNAMIC_RISK_CONFIG["enabled"] or atr <= 0 or current_price <= 0:
        return available_margin * (FUTURES_CONFIG["margin_size_pct"] / 100.0)

    natr_pct = (atr / current_price) * 100.0
    baseline_natr = 2.5

    volatility_modifier = baseline_natr / max(natr_pct, 0.1)
    adjusted_margin_pct = FUTURES_CONFIG["margin_size_pct"] * volatility_modifier

    final_pct = max(DYNAMIC_RISK_CONFIG["min_margin_pct"], min(adjusted_margin_pct, DYNAMIC_RISK_CONFIG["max_margin_pct"]))
    return available_margin * (final_pct / 100.0)


def check_micro_structure(pair: str, current_price: float, direction: str) -> tuple[bool, str, float]:
    """
    SMC Snipe Integration for Futures.
    Requires price to be inside an active Order Block / FVG that matches the trade direction
    (LONG -> BULLISH zone, SHORT -> BEARISH zone, as stored by smart_money_concepts.py).
    Among matching zones the NARROWEST is tried first, and a zone is only accepted if its
    stop distance is inside [MIN_STOP_PCT, MAX_STOP_PCT].
    Returns: (is_valid, reason, ob_edge_price). On failure `reason` is a short skip code.
    """
    zone_dir = "BULLISH" if direction == "LONG" else "BEARISH"
    try:
        buffer = current_price * 0.002
        pools = execute_query(
            """
            SELECT pool_type, top_price, bottom_price
            FROM liquidity_pools
            WHERE pair = ? AND direction = ? AND status IN ('PENDING', 'MITIGATED')
              AND bottom_price <= ? AND top_price >= ?
            ORDER BY (top_price - bottom_price) ASC LIMIT 10
            """, (pair, zone_dir, current_price + buffer, current_price - buffer), fetch_all=True
        )
        if not pools:
            return False, "no_zone_at_price", 0.0

        failures = set()
        for pool in pools:
            top, bottom = float(pool["top_price"]), float(pool["bottom_price"])
            edge = bottom if direction == "LONG" else top

            if (direction == "LONG" and current_price < edge) or (direction == "SHORT" and current_price > edge):
                failures.add("price_beyond_edge")
                continue

            stop_pct = abs(current_price - edge) / current_price * 100.0
            if stop_pct < MIN_STOP_PCT:
                failures.add("stop_too_tight")
                continue
            if stop_pct > MAX_STOP_PCT:
                failures.add("stop_too_wide")
                continue

            return True, f"Price mitigated {pool['pool_type']} ({direction}) | stop {stop_pct:.2f}%", edge

        for code in ("stop_too_wide", "stop_too_tight", "price_beyond_edge"):
            if code in failures:
                return False, code, 0.0
        return False, "no_zone_at_price", 0.0
    except Exception as e:
        return False, f"db_error: {e}", 0.0


# =============================================================================
# MAIN EXECUTION ENGINE
# =============================================================================

def run_futures_engine_tick() -> str:
    """Master loop targeting MTF Trend/Breakout Snipes, Candle-Close SL & Tiered Peak TPs."""

    # 1. READ GOD-MODE STATE (Hot-Swap Live from Database)
    mode_row = execute_query("SELECT value FROM bot_settings WHERE key = 'paper_trading_enabled'", fetch_one=True)
    is_paper = not (mode_row and str(mode_row["value"]).strip() == "0")   # LIVE only on an explicit "0"
    CURRENT_MODE = "PAPER" if is_paper else "LIVE"

    halt_row = execute_query("SELECT value FROM bot_settings WHERE key = 'macro_halt'", fetch_one=True)
    is_halted = bool(halt_row and str(halt_row["value"]).strip().lower() in ("1", "true"))

    # MTF engine must not trade the HyperFlow legacy-scalp paper account.
    try:
        from config import LEGACY_SCALP_CONFIG as _LSC
        _legacy_acct = str(_LSC.get("account_id") or "Legacy_Scalp_Paper_150")
    except Exception:
        _legacy_acct = "Legacy_Scalp_Paper_150"
    accounts = execute_query(
        "SELECT * FROM accounts WHERE futures_enabled = 1 AND account_id != ?",
        (_legacy_acct,),
        fetch_all=True,
    )
    if not accounts:
        return "Execution halted: No active accounts."

    activity_summary = []
    now_str = datetime.now(timezone.utc).isoformat()
    now_bucket = current_candle_bucket()

    # Load pair ATR map once for ATR trailing runners
    atr_rows = execute_query("SELECT pair, atr FROM trading_pairs", fetch_all=True) or []
    atr_map = {r["pair"]: float(r.get("atr") or 0.0) for r in atr_rows}

    # -------------------------------------------------------------------------
    # PHASE 1: MANAGE OPEN POSITIONS (CANDLE-CLOSE SL + TIERED PEAK TP + TRAIL)
    # -------------------------------------------------------------------------
    for acct in accounts:
        acct_id = acct["account_id"]

        open_positions = execute_query(
            """
            SELECT * FROM futures_trades
            WHERE account_id = ? AND status = 'OPEN' AND trade_mode = ?
            """, (acct_id, CURRENT_MODE), fetch_all=True
        )

        for trade in open_positions:
            pair = trade["pair"]
            trade_id = trade["id"]

            current_price = get_live_price_safely(pair)
            if current_price <= 0:
                _note_skip("stale_prices", pair)
                continue

            entry_price = float(trade["entry_price"])
            direction = trade["direction"]
            leverage = int(trade["leverage"])

            price_diff_pct = (
                ((current_price - entry_price) / entry_price) * 100.0
                if direction == "LONG"
                else ((entry_price - current_price) / entry_price) * 100.0
            )
            roi_pct = price_diff_pct * leverage

            peak_roi = max(float(trade.get("peak_roi_pct") or 0.0), roi_pct)
            worst_roi = min(float(trade.get("worst_roi_pct") or 0.0), roi_pct)

            orig_margin = float(trade["margin_usdt"])
            rem_margin = float(trade.get("remaining_margin_usdt") or orig_margin)
            accumulated_pnl = float(trade.get("pnl_usdt") or 0.0)

            tp1_hit = int(trade.get("tp1_hit") or 0)
            tp2_hit = int(trade.get("tp2_hit") or 0)
            current_sl = float(trade.get("current_sl") or 0.0)
            hard_sl = float(trade.get("hard_sl") or 0.0)
            dynamic_tp1 = float(trade.get("dynamic_tp1") or 0.0)
            dynamic_tp2 = float(trade.get("dynamic_tp2") or 0.0)
            watermark_price = float(trade.get("watermark_price") or entry_price)
            last_sl_bucket = int(trade.get("last_sl_check_bucket") or 0)
            candle_closed = (not CANDLE_CLOSE_SL_ENABLED) or (now_bucket > last_sl_bucket)

            # --- UPDATE WATERMARK, ROI MEMORY & CANDLE CHECK BUCKET ---
            if (direction == "LONG" and current_price > watermark_price) or (direction == "SHORT" and current_price < watermark_price):
                watermark_price = current_price

            next_bucket = now_bucket if candle_closed else last_sl_bucket
            execute_query(
                "UPDATE futures_trades SET peak_roi_pct = ?, worst_roi_pct = ?, watermark_price = ?, last_sl_check_bucket = ? WHERE id = ?",
                (peak_roi, worst_roi, watermark_price, next_bucket, trade_id), commit=True
            )

            # --- MACRO KILL-SWITCH (PANIC SELL) ---
            if is_halted:
                risk_exit_type = "MACRO HALT (Panic Sell)"
                notional_closed = rem_margin * leverage
                if not is_paper:
                    try:
                        symbol, side = pair.replace("/", ""), "sell" if direction == "LONG" else "buy"
                        live_exchange.load_markets()
                        qty = live_exchange.amount_to_precision(symbol, notional_closed / current_price)
                        live_exchange.create_order(symbol, "market", side, qty)
                    except Exception as e:
                        add_log("ERROR", "api_execution", f"Failed MACRO HALT close for {pair}: {e}")
                        continue

                exit_price = _paper_fill(current_price, is_buy=(direction == "SHORT")) if is_paper else current_price
                exit_roi_pct = (((exit_price - entry_price) / entry_price) if direction == "LONG" else ((entry_price - exit_price) / entry_price)) * leverage * 100.0
                gross_pnl = rem_margin * (exit_roi_pct / 100.0)
                net_loss = gross_pnl - (notional_closed * (FUTURES_CONFIG["fee_pct"] / 100.0))
                total_pnl = accumulated_pnl + net_loss

                changed = execute_update_rowcount(
                    """
                    UPDATE futures_trades
                    SET status = 'CLOSED', exit_price = ?, remaining_margin_usdt = 0.0,
                        pnl_usdt = ?, pnl_pct = ?, close_type = ?, closed_at = ?
                    WHERE id = ? AND status = 'OPEN'
                    """,
                    (exit_price, total_pnl, (total_pnl / orig_margin * 100.0) if orig_margin > 0 else 0.0, risk_exit_type, now_str, trade_id)
                )
                if changed != 1:
                    continue

                execute_query(
                    "UPDATE accounts SET futures_balance_usdt = futures_balance_usdt + ? WHERE account_id = ?",
                    (max(0.0, rem_margin + net_loss), acct_id), commit=True
                )
                activity_summary.append(f"[{acct['display_name']}] SHIELD ACTIVATED: {pair} flattened at ${current_price:,.4f}")
                continue

            # --- EXIT PROTOCOL: HARD SL, CANDLE-CLOSE SL, TP1, TP2, BE, ATR TRAIL, TIME STOP ---
            close_reason = ""
            margin_to_close = 0.0
            full_close = False
            partial_stage = 0  # 1 = TP1, 2 = TP2

            pair_atr = atr_map.get(pair, 0.0)
            use_atr_trail = pair_atr > 0.0 and TRAILING_ATR_MULTIPLIER > 0.0
            trail_dist = (pair_atr * TRAILING_ATR_MULTIPLIER) if use_atr_trail else (watermark_price * (FUTURES_CONFIG["trailing_buffer_pct"] / 100.0))

            if direction == "LONG":
                if not tp1_hit and hard_sl > 0 and current_price <= hard_sl:
                    close_reason, margin_to_close, full_close = "HARD SL (Emergency Circuit Breaker)", rem_margin, True
                elif not tp1_hit and current_sl > 0 and current_price <= current_sl and candle_closed:
                    label = "STRUCTURAL SL (15m Candle Close)" if CANDLE_CLOSE_SL_ENABLED else "STRUCTURAL SL (SMC Invalidated)"
                    close_reason, margin_to_close, full_close = label, rem_margin, True
                elif not tp1_hit and dynamic_tp1 > 0 and current_price >= dynamic_tp1:
                    pct_lbl = int(round(FUTURES_CONFIG["tp1_close_ratio"] * 100))
                    close_reason = f"TP1 SECURED ({pct_lbl}% Bag Locked)"
                    margin_to_close = min(orig_margin * FUTURES_CONFIG["tp1_close_ratio"], rem_margin)
                    full_close = margin_to_close >= rem_margin - 1e-9
                    partial_stage = 1
                elif tp1_hit and not tp2_hit and dynamic_tp2 > 0 and current_price >= dynamic_tp2:
                    tp2_ratio = float(FUTURES_CONFIG.get("tp2_close_ratio", 0.25))
                    pct_lbl = int(round(tp2_ratio * 100))
                    close_reason = f"TP2 SECURED ({pct_lbl}% Peak Locked)"
                    margin_to_close = min(orig_margin * tp2_ratio, rem_margin)
                    full_close = margin_to_close >= rem_margin - 1e-9
                    partial_stage = 2
                elif tp1_hit and current_sl > 0 and current_price <= current_sl:
                    close_reason, margin_to_close, full_close = "BREAKEVEN SL (Runner Stopped at Entry)", rem_margin, True
                elif tp1_hit:
                    trail_trigger = watermark_price - trail_dist
                    trail_ready = candle_closed if (CANDLE_CLOSE_SL_ENABLED and use_atr_trail) else True
                    if trail_ready and current_price <= trail_trigger and current_price > entry_price:
                        if use_atr_trail:
                            close_reason = f"TRAILING SL HIT ({TRAILING_ATR_MULTIPLIER:g}x ATR from peak ${watermark_price:.4f})"
                        else:
                            close_reason = f"TRAILING SL HIT (-{FUTURES_CONFIG['trailing_buffer_pct']:g}% from peak ${watermark_price:.4f})"
                        margin_to_close, full_close = rem_margin, True
            else:
                if not tp1_hit and hard_sl > 0 and current_price >= hard_sl:
                    close_reason, margin_to_close, full_close = "HARD SL (Emergency Circuit Breaker)", rem_margin, True
                elif not tp1_hit and current_sl > 0 and current_price >= current_sl and candle_closed:
                    label = "STRUCTURAL SL (15m Candle Close)" if CANDLE_CLOSE_SL_ENABLED else "STRUCTURAL SL (SMC Invalidated)"
                    close_reason, margin_to_close, full_close = label, rem_margin, True
                elif not tp1_hit and dynamic_tp1 > 0 and current_price <= dynamic_tp1:
                    pct_lbl = int(round(FUTURES_CONFIG["tp1_close_ratio"] * 100))
                    close_reason = f"TP1 SECURED ({pct_lbl}% Bag Locked)"
                    margin_to_close = min(orig_margin * FUTURES_CONFIG["tp1_close_ratio"], rem_margin)
                    full_close = margin_to_close >= rem_margin - 1e-9
                    partial_stage = 1
                elif tp1_hit and not tp2_hit and dynamic_tp2 > 0 and current_price <= dynamic_tp2:
                    tp2_ratio = float(FUTURES_CONFIG.get("tp2_close_ratio", 0.25))
                    pct_lbl = int(round(tp2_ratio * 100))
                    close_reason = f"TP2 SECURED ({pct_lbl}% Peak Locked)"
                    margin_to_close = min(orig_margin * tp2_ratio, rem_margin)
                    full_close = margin_to_close >= rem_margin - 1e-9
                    partial_stage = 2
                elif tp1_hit and current_sl > 0 and current_price >= current_sl:
                    close_reason, margin_to_close, full_close = "BREAKEVEN SL (Runner Stopped at Entry)", rem_margin, True
                elif tp1_hit:
                    trail_trigger = watermark_price + trail_dist
                    trail_ready = candle_closed if (CANDLE_CLOSE_SL_ENABLED and use_atr_trail) else True
                    if trail_ready and current_price >= trail_trigger and current_price < entry_price:
                        if use_atr_trail:
                            close_reason = f"TRAILING SL HIT ({TRAILING_ATR_MULTIPLIER:g}x ATR from peak ${watermark_price:.4f})"
                        else:
                            close_reason = f"TRAILING SL HIT (+{FUTURES_CONFIG['trailing_buffer_pct']:g}% from peak ${watermark_price:.4f})"
                        margin_to_close, full_close = rem_margin, True

            # Time stop if stalled past MAX_HOLD_HOURS
            if not close_reason and MAX_HOLD_HOURS > 0 and trade.get("opened_at"):
                try:
                    if _seconds_since(trade["opened_at"]) >= (MAX_HOLD_HOURS * 3600.0):
                        close_reason, margin_to_close, full_close = f"TIME STOP ({int(MAX_HOLD_HOURS)}h Max Hold)", rem_margin, True
                except Exception:
                    pass

            if not close_reason:
                continue

            notional_closed = margin_to_close * leverage
            if not is_paper:
                try:
                    symbol, side = pair.replace("/", ""), "sell" if direction == "LONG" else "buy"
                    live_exchange.load_markets()
                    qty = live_exchange.amount_to_precision(symbol, notional_closed / current_price)
                    live_exchange.create_order(symbol, "market", side, qty)
                except Exception as e:
                    add_log("ERROR", "api_execution", f"Failed LIVE exit for {pair}: {e}")
                    continue

            exit_price = _paper_fill(current_price, is_buy=(direction == "SHORT")) if is_paper else current_price
            exit_roi_pct = (((exit_price - entry_price) / entry_price) if direction == "LONG" else ((entry_price - exit_price) / entry_price)) * leverage * 100.0
            net_pnl = (margin_to_close * (exit_roi_pct / 100.0)) - (notional_closed * (FUTURES_CONFIG["fee_pct"] / 100.0))
            total_pnl_pct = ((accumulated_pnl + net_pnl) / orig_margin * 100.0) if orig_margin > 0 else 0.0

            if full_close:
                changed = execute_update_rowcount(
                    """
                    UPDATE futures_trades
                    SET status = 'CLOSED', exit_price = ?, remaining_margin_usdt = 0.0,
                        pnl_usdt = ?, pnl_pct = ?, close_type = ?, closed_at = ?
                    WHERE id = ? AND status = 'OPEN'
                    """,
                    (exit_price, accumulated_pnl + net_pnl, total_pnl_pct, close_reason, now_str, trade_id)
                )
                if changed != 1:
                    continue
                log_level = "SUCCESS" if (accumulated_pnl + net_pnl) > 0 else "WARNING"
                msg = f"[{acct['display_name']}] {CURRENT_MODE} {close_reason}: {pair} {direction} closed. Final PnL: ${accumulated_pnl + net_pnl:+.2f}"
            elif partial_stage == 1:
                changed = execute_update_rowcount(
                    """
                    UPDATE futures_trades
                    SET remaining_margin_usdt = ?, pnl_usdt = ?, pnl_pct = ?, tp1_hit = 1, current_sl = ?
                    WHERE id = ? AND status = 'OPEN' AND tp1_hit = 0
                    """,
                    (rem_margin - margin_to_close, accumulated_pnl + net_pnl, total_pnl_pct, entry_price, trade_id)
                )
                if changed != 1:
                    continue
                msg = f"[{CURRENT_MODE}] {close_reason}: {pair} | Locked: +${net_pnl:.2f} | SL moved to Breakeven."
                log_level = "SUCCESS"
            else:  # partial_stage == 2 (TP2)
                changed = execute_update_rowcount(
                    """
                    UPDATE futures_trades
                    SET remaining_margin_usdt = ?, pnl_usdt = ?, pnl_pct = ?, tp2_hit = 1
                    WHERE id = ? AND status = 'OPEN' AND tp2_hit = 0
                    """,
                    (rem_margin - margin_to_close, accumulated_pnl + net_pnl, total_pnl_pct, trade_id)
                )
                if changed != 1:
                    continue
                msg = f"[{CURRENT_MODE}] {close_reason}: {pair} | Locked: +${net_pnl:.2f} | Trailing remaining runner."
                log_level = "SUCCESS"

            credit = max(0.0, margin_to_close + net_pnl)
            w_pool = (net_pnl * FUTURES_CONFIG["withdraw_split_pct"]) if net_pnl > 0 and full_close else 0.0

            execute_query(
                "UPDATE accounts SET futures_balance_usdt = futures_balance_usdt + ?, futures_live_withdraw = futures_live_withdraw + ? WHERE account_id = ?",
                (credit, w_pool, acct_id), commit=True
            )

            add_log(log_level, "apextick_bot", msg)
            activity_summary.append(msg)

    # -------------------------------------------------------------------------
    # PHASE 2: EVALUATE NEW ENTRIES (MTF TREND/BREAKOUT OR LEGACY SMC)
    # -------------------------------------------------------------------------
    if is_halted:
        return " | ".join(activity_summary) if activity_summary else "Futures Entries Disabled: MACRO KILL-SWITCH ACTIVE."

    if not is_paper and os.getenv("ALLOW_LIVE_TRADING", "0") != "1":
        _note_skip("live_locked", "-")
        _flush_skip_log()
        return " | ".join(activity_summary) if activity_summary else "Futures entries paused: LIVE mode is locked (ALLOW_LIVE_TRADING != 1)."

    pairs = execute_query(
        """
        SELECT pair, last_price, change_24h_pct, oi_spot_ratio, atr
        FROM trading_pairs
        WHERE status = 'ACTIVE' AND futures_supported = 1 AND last_price > 0
          AND volume_24h_usd >= ?
        ORDER BY volume_24h_usd DESC
        """, (MIN_VOLUME_24H_USD,), fetch_all=True
    )
    if not pairs:
        return "Execution halted: No valid pairs in database."

    btc_trend = calculate_futures_macro_trend()
    buy_pressure = float(MARKET_STATE.get("buy_pressure_pct", 50.0))

    override_row = execute_query("SELECT value FROM bot_settings WHERE key = 'btc_gate_override'", fetch_one=True)
    gate_override = (override_row["value"] == "1") if override_row else False

    if not gate_override:
        allowed, gate_reason = is_trading_allowed_by_btc_gate()
        if not allowed:
            _note_skip("btc_gate_block", "-")
            _flush_skip_log()
            return " | ".join(activity_summary) if activity_summary else f"Futures paused: BTC Gate BLOCK ({gate_reason})"

    btc_macro = get_btc_macro_context() if USE_MTF_TREND_STRATEGY else {"direction": btc_trend, "ema_spread_pct": 0.0, "adx14": 0.0}
    regime_rows = execute_query("SELECT * FROM market_regimes", fetch_all=True) or []
    regime_map = {r["pair"]: r for r in regime_rows}

    for acct in accounts:
        acct_id = acct["account_id"]
        fresh_acct = execute_query("SELECT * FROM accounts WHERE account_id = ?", (acct_id,), fetch_one=True)
        balance = float(fresh_acct["futures_balance_usdt"] or 0.0)
        available_margin = min(balance, float(fresh_acct.get("futures_capital_cap") or 999999.0))

        if available_margin < FUTURES_CONFIG["min_margin_usdt"]:
            _note_skip("low_margin", "-")
            continue

        on_cooldown, _ = is_account_on_futures_cooldown(acct_id, CURRENT_MODE)
        if on_cooldown:
            _note_skip("account_cooldown", "-")
            continue

        bot_state = get_futures_bot_state(acct_id, CURRENT_MODE)
        if PAUSE_ON_BTC_CHOP and bot_state["market_state"] == "CHOP" and not gate_override:
            _note_skip("btc_chop_pause", "-")
            continue

        open_positions = execute_query(
            "SELECT pair FROM futures_trades WHERE account_id = ? AND status = 'OPEN' AND trade_mode = ?",
            (acct_id, CURRENT_MODE), fetch_all=True
        )
        if len(open_positions) >= bot_state["max_positions"]:
            if bot_state["state"] == "PROBATION":
                _note_skip("probation_max_positions", "-")
            elif bot_state["state"] == "CAUTION":
                _note_skip("caution_max_positions", "-")
            else:
                _note_skip("max_positions", "-")
            continue
        held_pairs = {p["pair"] for p in open_positions}

        spot_held_pairs = set()
        if BLOCK_IF_HELD_IN_SPOT:
            spot_rows = execute_query(
                "SELECT pair FROM spot_trades WHERE account_id = ? AND status = 'OPEN' AND trade_mode = ?",
                (acct_id, CURRENT_MODE), fetch_all=True
            ) or []
            spot_held_pairs = {r["pair"] for r in spot_rows}

        if USE_MTF_TREND_STRATEGY and btc_macro["direction"] not in ("BULLISH", "BEARISH"):
            _note_skip("btc_macro_neutral", "-")
            continue

        candidates = []
        for p_info in pairs:
            pair = p_info["pair"]
            if pair in ("BTC/USDT", "ETH/USDT", "BNB/USDT") or pair in held_pairs:
                continue
            if pair in spot_held_pairs:
                _note_skip("held_in_spot", pair)
                continue

            current_price = get_live_price_safely(pair)
            if current_price <= 0:
                _note_skip("stale_prices", pair)
                continue

            on_pair_cd, _, _ = is_pair_on_cooldown(acct_id, pair, CURRENT_MODE)
            if on_pair_cd:
                _note_skip("pair_cooldown", pair)
                continue

            atr = float(p_info.get("atr") or 0.0)
            oi_ratio = float(p_info.get("oi_spot_ratio") or 0.0)

            if USE_MTF_TREND_STRATEGY:
                cand = evaluate_futures_setup(
                    pair=pair,
                    current_price=current_price,
                    atr=atr,
                    regime_row=regime_map.get(pair),
                    btc_macro=btc_macro,
                    oi_spot_ratio=oi_ratio,
                )
                if not cand:
                    # Covers missing trend/breakout AND missing market-structure zone when required.
                    _note_skip("no_trend_structure_setup", pair)
                    continue
                candidates.append(cand)
            else:
                # Legacy SMC fallback when use_mtf_trend_strategy is explicitly disabled
                if btc_trend == "BULLISH":
                    target_direction = "LONG"
                elif btc_trend == "BEARISH":
                    target_direction = "SHORT"
                else:
                    target_direction = "LONG" if buy_pressure >= 50.0 else "SHORT"

                passed_smc, smc_reason, ob_edge_price = check_micro_structure(pair, current_price, target_direction)
                if not passed_smc:
                    _note_skip(smc_reason.split(":")[0], pair)
                    continue
                if (target_direction == "LONG" and current_price < ob_edge_price) or (target_direction == "SHORT" and current_price > ob_edge_price):
                    _note_skip("price_beyond_edge", pair)
                    continue

                rr_mult = float(FUTURES_CONFIG["risk_reward_multiplier"])
                tp2_mult = float(FUTURES_CONFIG.get("tp2_risk_reward_multiplier", 4.5))
                risk_dist = abs(current_price - ob_edge_price)
                if target_direction == "LONG":
                    tp1_px = current_price + risk_dist * rr_mult
                    tp2_px = current_price + risk_dist * tp2_mult
                    hard_sl_px = current_price - risk_dist * HARD_SL_MULTIPLIER
                else:
                    tp1_px = current_price - risk_dist * rr_mult
                    tp2_px = current_price - risk_dist * tp2_mult
                    hard_sl_px = current_price + risk_dist * HARD_SL_MULTIPLIER

                candidates.append({
                    "pair": pair,
                    "direction": target_direction,
                    "setup_type": "SMC",
                    "price": current_price,
                    "atr": atr,
                    "sl": ob_edge_price,
                    "hard_sl": hard_sl_px,
                    "tp1": tp1_px,
                    "tp2": tp2_px,
                    "risk_distance": risk_dist,
                    "score": 1.0,
                    "adx14": 0.0,
                    "coin_spread_pct": 0.0,
                    "oi_spot_ratio": oi_ratio,
                    "powder_keg": False,
                    "smc_confluence": True,
                    "reason": f"SMC Zone: {smc_reason} | Macro: {btc_trend}",
                })
                break

        if not candidates:
            continue

        # Pick the highest-scoring chart setup across all liquid coins
        candidates.sort(key=lambda c: c["score"], reverse=True)
        chosen = candidates[0]

        pair = chosen["pair"]
        target_direction = chosen["direction"]
        current_price = chosen["price"]
        ob_edge_price = chosen["sl"]
        hard_sl_px = chosen["hard_sl"]
        dynamic_tp1 = chosen["tp1"]
        dynamic_tp2 = chosen["tp2"]
        risk_distance = chosen["risk_distance"]
        atr = chosen["atr"]
        entry_reason = chosen["reason"]

        stop_fraction = risk_distance / current_price
        base_risk = (
            max(float(RISK_PER_TRADE_USDT), available_margin * (float(RISK_PER_TRADE_PCT) / 100.0))
            if float(RISK_PER_TRADE_PCT or 0.0) > 0.0
            else float(RISK_PER_TRADE_USDT)
        )
        effective_risk = base_risk * bot_state["risk_multiplier"]
        rt_slip_pct = (2.0 * PAPER_SLIPPAGE_PCT) if is_paper else LIVE_SLIPPAGE_BUFFER_PCT
        max_margin = available_margin * (MAX_MARGIN_PCT_PER_TRADE / 100.0)
        margin_usdt = calculate_futures_margin(
            risk_usdt=effective_risk,
            leverage=FUTURES_CONFIG["leverage"],
            stop_fraction=stop_fraction,
            fee_pct=FUTURES_CONFIG["fee_pct"],
            round_trip_slippage_pct=rt_slip_pct,
            min_margin=FUTURES_CONFIG["min_margin_usdt"],
            max_margin=max_margin,
            available_margin=available_margin,
        )
        if margin_usdt < FUTURES_CONFIG["min_margin_usdt"]:
            _note_skip("low_margin", pair)
            continue

        notional_value = margin_usdt * FUTURES_CONFIG["leverage"]
        entry_fee = notional_value * (FUTURES_CONFIG["fee_pct"] / 100.0)

        if not is_paper:
            try:
                symbol, side = pair.replace("/", ""), "buy" if target_direction == "LONG" else "sell"
                live_exchange.set_leverage(FUTURES_CONFIG["leverage"], symbol)
                live_exchange.load_markets()
                qty = live_exchange.amount_to_precision(symbol, notional_value / current_price)
                order = live_exchange.create_order(symbol, "market", side, qty)
                current_price = float(order.get("average") or order.get("price") or current_price)
                if target_direction == "LONG":
                    ob_edge_price = current_price - risk_distance
                    hard_sl_px = current_price - risk_distance * HARD_SL_MULTIPLIER
                    dynamic_tp1 = current_price + risk_distance * (FUTURES_CONFIG["breakout_tp1_multiplier"] if chosen["setup_type"] == "BRK" else FUTURES_CONFIG["risk_reward_multiplier"])
                    dynamic_tp2 = current_price + risk_distance * (FUTURES_CONFIG["breakout_tp2_multiplier"] if chosen["setup_type"] == "BRK" else FUTURES_CONFIG["tp2_risk_reward_multiplier"])
                else:
                    ob_edge_price = current_price + risk_distance
                    hard_sl_px = current_price + risk_distance * HARD_SL_MULTIPLIER
                    dynamic_tp1 = current_price - risk_distance * (FUTURES_CONFIG["breakout_tp1_multiplier"] if chosen["setup_type"] == "BRK" else FUTURES_CONFIG["risk_reward_multiplier"])
                    dynamic_tp2 = current_price - risk_distance * (FUTURES_CONFIG["breakout_tp2_multiplier"] if chosen["setup_type"] == "BRK" else FUTURES_CONFIG["tp2_risk_reward_multiplier"])
            except Exception as e:
                add_log("ERROR", "api_execution", f"Failed LIVE ENTRY for {pair}: {e}")
                continue

        entry_fill = _paper_fill(current_price, is_buy=(target_direction == "LONG")) if is_paper else current_price
        entry_context = json.dumps({
            "setup_type": chosen["setup_type"],
            "score": chosen["score"],
            "btc_ema_trend": btc_trend,
            "btc_macro_dir": btc_macro["direction"],
            "btc_macro_spread_pct": btc_macro["ema_spread_pct"],
            "btc_adx14": btc_macro["adx14"],
            "coin_spread_pct": chosen["coin_spread_pct"],
            "coin_adx14": chosen["adx14"],
            "powder_keg": chosen["powder_keg"],
            "smc_confluence": chosen["smc_confluence"],
            "structure_stop": bool(chosen.get("structure_stop")),
            "require_market_structure": REQUIRE_MARKET_STRUCTURE,
            "btc_market_state": bot_state["market_state"],
            "btc_efficiency_ratio": bot_state["efficiency_ratio"],
            "bot_state": bot_state["state"],
            "risk_multiplier": bot_state["risk_multiplier"],
            "stop_pct": round(stop_fraction * 100.0, 3),
            "buy_pressure_pct": round(buy_pressure, 1),
            "open_slots_before": len(open_positions),
            "pair_atr": round(atr, 6),
        }, separators=(",", ":"))

        execute_query(
            """
            INSERT INTO futures_trades (
                account_id, pair, trade_mode, direction, status, entry_price,
                margin_usdt, remaining_margin_usdt, notional_usdt, leverage,
                ob_edge_price, current_sl, hard_sl, dynamic_tp1, dynamic_tp2,
                watermark_price, last_sl_check_bucket, opened_at, pnl_usdt, entry_context
            ) VALUES (?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                acct_id, pair, CURRENT_MODE, target_direction, entry_fill,
                margin_usdt, margin_usdt, notional_value, FUTURES_CONFIG["leverage"],
                ob_edge_price, ob_edge_price, hard_sl_px, dynamic_tp1, dynamic_tp2,
                entry_fill, now_bucket, now_str, -entry_fee, entry_context,
            ),
            commit=True
        )

        execute_query(
            "UPDATE accounts SET futures_balance_usdt = futures_balance_usdt - ? WHERE account_id = ?",
            (margin_usdt + entry_fee, acct_id), commit=True
        )

        state_note = f" | State: {bot_state['state']} ({int(bot_state['risk_multiplier']*100)}%)" if bot_state["state"] != "NORMAL" else ""
        msg = (
            f"[{fresh_acct['display_name']}] {CURRENT_MODE} ENTRY: {target_direction} on {pair} at ${entry_fill:,.4f} "
            f"(Margin: ${margin_usdt:.2f} @ {FUTURES_CONFIG['leverage']}x | Target risk ~${effective_risk:.2f} | Entry fee ${entry_fee:.3f}{state_note})\n"
            f"Risk/Reward Locked: Candle SL @ ${ob_edge_price:.4f} ({stop_fraction*100:.2f}% away) | Hard SL @ ${hard_sl_px:.4f} | TP1 @ ${dynamic_tp1:.4f} | TP2 @ ${dynamic_tp2:.4f}\n"
            f"Trigger: {entry_reason}"
        )
        add_log("INFO", "apextick_bot", msg)
        activity_summary.append(msg)

    _flush_skip_log()
    return " | ".join(activity_summary) if activity_summary else "Futures Engine: Monitoring MTF Setups."
