import os
import time
from datetime import datetime, timezone
import ccxt

# IMPORT THE NEW CONFIG DICTIONARIES
from config import SPOT_CONFIG, DYNAMIC_RISK_CONFIG, BINANCE_API_KEY, BINANCE_SECRET_KEY
from database import execute_query, execute_update_rowcount, add_log
from btc_decline_signal import is_trading_allowed_by_btc_gate, get_fresh_price, MARKET_STATE
from regime_manager import analyze_chart_metrics

# =============================================================================
# SPOT ENGINE (Macro-Gated Bull Breakout + TP1/Breakeven/ATR Trailing Runner)
# -----------------------------------------------------------------------------
# Safety invariants:
#   * Mode flags fail SAFE (LIVE only on an explicit "0"; halt on "1"/"true").
#   * LIVE entries are refused unless ALLOW_LIVE_TRADING=1 (exits are still managed).
#   * LIVE orders go through a dedicated SPOT client (the shared config client is a futures one).
#   * Prices come from get_fresh_price(); stale prices pause management instead of acting on old data.
#   * Position sizing is strictly capped by max_trade_pct & max_trade_usdt AND reserves entry fee
#     upfront so spot_balance_usdt can never go negative.
# =============================================================================

SPOT_ENTRY_COOLDOWN_SECONDS = 180  # 3-minute cooldown between spot entries
STALE_PRICE_THRESHOLD_SECONDS = 300

MIN_TP_PCT = SPOT_CONFIG.get("min_tp_pct", 2.0)
MAX_TP_PCT = SPOT_CONFIG.get("max_tp_pct", 14.0)
MAX_DRAWDOWN_PCT = SPOT_CONFIG.get("max_drawdown_pct", 7.0)
PAUSE_ON_BTC_RANGING = bool(SPOT_CONFIG.get("pause_on_btc_ranging", True))
PAIR_COOLDOWN_AFTER_LOSS_SECONDS = SPOT_CONFIG.get("pair_cooldown_after_loss_seconds", 14400)
SKIP_LOG_INTERVAL_SECONDS = SPOT_CONFIG.get("skip_log_interval_seconds", 300)

# --- MACRO-GATED BULL BREAKOUT SETTINGS ---
USE_MACRO_BREAKOUT_STRATEGY = bool(SPOT_CONFIG.get("use_macro_breakout_strategy", True))
MIN_BTC_MACRO_SPREAD_PCT = float(SPOT_CONFIG.get("min_btc_macro_spread_pct", 1.8))
MIN_COIN_MACRO_SPREAD_PCT = float(SPOT_CONFIG.get("min_coin_macro_spread_pct", 1.8))
MIN_ADX = float(SPOT_CONFIG.get("min_adx", 25.0))
MACRO_BEAR_EXIT_ENABLED = bool(SPOT_CONFIG.get("macro_bear_exit_enabled", False))
MACRO_FLIP_EXIT_SPREAD_PCT = float(SPOT_CONFIG.get("macro_flip_exit_spread_pct", -0.5))
SL_ATR_MULTIPLIER = float(SPOT_CONFIG.get("sl_atr_multiplier", 2.5))
MIN_STOP_PCT = float(SPOT_CONFIG.get("min_stop_pct", 2.5))
MAX_STOP_PCT = float(SPOT_CONFIG.get("max_stop_pct", 7.0))
HARD_SL_MULTIPLIER = float(SPOT_CONFIG.get("hard_sl_multiplier", 1.5))
TRAILING_ATR_MULTIPLIER = float(SPOT_CONFIG.get("trailing_atr_multiplier", 3.0))
CANDLE_CLOSE_SL_ENABLED = bool(SPOT_CONFIG.get("candle_close_sl_enabled", True))
CANDLE_CLOSE_SL_SECONDS = int(SPOT_CONFIG.get("candle_close_sl_seconds", 900))
BLOCK_IF_HELD_IN_FUTURES = bool(SPOT_CONFIG.get("block_if_held_in_futures", True))

# Dedicated SPOT client for LIVE orders. (config.exchange is a swap/futures client.)
live_spot_exchange = ccxt.binance({
    "apiKey": BINANCE_API_KEY,
    "secret": BINANCE_SECRET_KEY,
    "enableRateLimit": True,
    "options": {"defaultType": "spot", "adjustForTimeDifference": True, "recvWindow": 10000},
})

_SKIP_STATS = {}
_LAST_SKIP_LOG = time.time()
_COUNT_ONLY = {
    "no_zone_at_price",
    "no_spot_breakout",
    "btc_macro_not_bullish",
    "account_cooldown",
    "max_positions",
    "low_balance",
    "btc_gate_block",
    "btc_ranging",
    "stale_prices",
    "live_locked",
    "held_in_futures",
}


def _note_skip(reason: str, pair: str = "-"):
    bucket = _SKIP_STATS.setdefault(reason, {})
    bucket[pair] = bucket.get(pair, 0) + 1


def _flush_skip_log():
    global _LAST_SKIP_LOG
    if not _SKIP_STATS or (time.time() - _LAST_SKIP_LOG) < SKIP_LOG_INTERVAL_SECONDS:
        return
    parts = []
    for reason, pairs in sorted(_SKIP_STATS.items(), key=lambda kv: -sum(kv[1].values())):
        total = sum(pairs.values())
        if reason in _COUNT_ONLY:
            parts.append(f"{reason}: {total}")
        else:
            top = ", ".join(p for p, _ in sorted(pairs.items(), key=lambda kv: -kv[1])[:3])
            parts.append(f"{reason}: {total} ({top})")
    add_log("INFO", "spot_skips", f"Spot entry skips (last {SKIP_LOG_INTERVAL_SECONDS}s) -> " + " | ".join(parts))
    _SKIP_STATS.clear()
    _LAST_SKIP_LOG = time.time()


def current_candle_bucket(now_ts: float | None = None) -> int:
    sec = max(1, int(CANDLE_CLOSE_SL_SECONDS or 900))
    ts = time.time() if now_ts is None else float(now_ts)
    return int(ts // sec)


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def _seconds_since(iso_str: str) -> float:
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds()


def get_live_price_safely(pair: str) -> float:
    """Fresh stream price, else a recently-updated database price, else 0.0 (do not act)."""
    p = get_fresh_price(pair)
    if p > 0:
        return p
    row = execute_query("SELECT last_price, updated_at FROM trading_pairs WHERE pair = ?", (pair,), fetch_one=True)
    if row and row.get("last_price") and float(row["last_price"]) > 0:
        try:
            if _seconds_since(row["updated_at"]) <= STALE_PRICE_THRESHOLD_SECONDS:
                return float(row["last_price"])
        except Exception:
            pass
    return 0.0


def is_account_on_spot_cooldown(account_id: str, mode: str) -> tuple[bool, int]:
    last_trade = execute_query(
        "SELECT opened_at FROM spot_trades WHERE account_id = ? AND trade_mode = ? ORDER BY id DESC LIMIT 1",
        (account_id, mode), fetch_one=True
    )
    if not last_trade:
        return False, 0
    try:
        elapsed = _seconds_since(last_trade["opened_at"])
        if elapsed < SPOT_ENTRY_COOLDOWN_SECONDS:
            return True, int(SPOT_ENTRY_COOLDOWN_SECONDS - elapsed)
    except Exception as e:
        add_log("WARNING", "spot_engine", f"Cooldown check could not parse opened_at: {e}")
    return False, 0


def is_pair_on_loss_cooldown(account_id: str, pair: str, mode: str) -> bool:
    """Do not re-buy a coin right after a LOSING close (drawdown stop / halt flatten)."""
    row = execute_query(
        """SELECT closed_at, profit_usdt FROM spot_trades
           WHERE account_id = ? AND trade_mode = ? AND pair = ? AND status = 'CLOSED'
           ORDER BY id DESC LIMIT 1""",
        (account_id, mode, pair), fetch_one=True
    )
    if not row or not row.get("closed_at") or float(row.get("profit_usdt") or 0.0) >= 0:
        return False
    try:
        return _seconds_since(row["closed_at"]) < PAIR_COOLDOWN_AFTER_LOSS_SECONDS
    except Exception:
        return False


def get_dynamic_spot_margin(available_margin: float, atr: float, current_price: float) -> float:
    """
    Computes capped, fee-reserved spot position size.
    Fixes the uncapped low-NATR bug (e.g. TRX swallowing $69.66) and reserves the entry fee
    so trade_usdt + entry_fee never exceeds available_margin.
    Returns 0.0 when remaining cash cannot afford min_trade_usdt plus entry fee.
    """
    fee_frac = float(SPOT_CONFIG.get("fee_pct", 0.1)) / 100.0
    max_affordable = available_margin / (1.0 + fee_frac)
    min_trade = float(SPOT_CONFIG.get("min_trade_usdt", 12.0))
    if max_affordable < min_trade:
        return 0.0

    base_pct = float(SPOT_CONFIG.get("trade_size_pct", 15.0))
    max_pct = float(SPOT_CONFIG.get("max_trade_pct", base_pct))
    max_usdt = float(SPOT_CONFIG.get("max_trade_usdt", 25.0))
    pct_cap = max(min_trade, available_margin * (max_pct / 100.0))
    hard_cap = min(max_affordable, pct_cap, max_usdt if max_usdt > 0 else max_affordable)
    if hard_cap < min_trade:
        return 0.0

    if not DYNAMIC_RISK_CONFIG.get("enabled", True) or atr <= 0 or current_price <= 0:
        target = available_margin * (base_pct / 100.0)
    else:
        natr_pct = (atr / current_price) * 100.0
        baseline_natr = 2.5
        volatility_modifier = min(1.0, baseline_natr / max(natr_pct, 0.1))
        adjusted_pct = base_pct * volatility_modifier
        target = available_margin * (adjusted_pct / 100.0)

    return max(min_trade, min(target, hard_cap))


def get_btc_spot_macro() -> dict:
    """
    Reads BTC 1h macro state for Spot gating:
      bullish_entry: True when EMA50 > EMA200 by >= MIN_BTC_MACRO_SPREAD_PCT, EMA21 > EMA50, ADX14 >= MIN_ADX
      bearish_exit:  True when EMA50 < EMA200 by < MACRO_FLIP_EXIT_SPREAD_PCT and EMA21 < EMA50
    """
    row = execute_query(
        "SELECT ema21, ema50, ema200, ema_spread_pct, adx14 FROM market_regimes WHERE pair = 'BTC/USDT'",
        fetch_one=True,
    )
    e21 = float((row or {}).get("ema21") or 0.0)
    e50 = float((row or {}).get("ema50") or 0.0)
    e200 = float((row or {}).get("ema200") or 0.0)
    spread = float((row or {}).get("ema_spread_pct") or 0.0)
    adx14 = float((row or {}).get("adx14") or 0.0)

    if e200 <= 0.0 or adx14 <= 0.0:
        klines = MARKET_STATE.get("klines_1h") or []
        if len(klines) >= 200:
            chart = analyze_chart_metrics(klines, drop_forming_live_bar=True)
            e21, e50, e200 = chart["ema21"], chart["ema50"], chart["ema200"]
            spread, adx14 = chart["ema_spread_pct"], chart["adx14"]

    bullish_entry = bool(e200 > 0.0 and spread >= MIN_BTC_MACRO_SPREAD_PCT and e21 > e50 and adx14 >= MIN_ADX)
    bearish_exit = bool(e200 > 0.0 and spread < MACRO_FLIP_EXIT_SPREAD_PCT and e21 < e50)

    return {
        "bullish_entry": bullish_entry,
        "bearish_exit": bearish_exit,
        "ema21": e21,
        "ema50": e50,
        "ema200": e200,
        "ema_spread_pct": spread,
        "adx14": adx14,
    }


def evaluate_spot_setup(
    pair: str,
    current_price: float,
    atr: float,
    regime_row: dict,
    btc_macro: dict,
) -> dict | None:
    """
    Evaluates one coin for the backtest-verified Macro-Gated Bull Breakout Spot strategy:
      - BTC macro bullish (EMA50 > EMA200 by >= 1.8%, EMA21 > EMA50, ADX >= 25)
      - Coin macro bullish (EMA50 > EMA200 by >= 1.8%, EMA21 > EMA50, ADX >= 25)
      - 24h Breakout (current_price > high_24h)
      - ATR stop distance within [MIN_STOP_PCT, MAX_STOP_PCT]
    """
    if not btc_macro.get("bullish_entry") or not regime_row or current_price <= 0 or atr <= 0:
        return None

    e21 = float(regime_row.get("ema21") or 0.0)
    e50 = float(regime_row.get("ema50") or 0.0)
    e200 = float(regime_row.get("ema200") or 0.0)
    spread = float(regime_row.get("ema_spread_pct") or 0.0)
    adx14 = float(regime_row.get("adx14") or 0.0)
    high_24h = float(regime_row.get("high_24h") or 0.0)

    if e200 <= 0.0 or spread < MIN_COIN_MACRO_SPREAD_PCT or e21 <= e50 or adx14 < MIN_ADX:
        return None
    if high_24h <= 0.0 or current_price <= high_24h:
        return None

    dist = max(current_price * (MIN_STOP_PCT / 100.0), SL_ATR_MULTIPLIER * atr)
    if (dist / current_price * 100.0) > MAX_STOP_PCT:
        return None

    sl_px = current_price - dist
    hard_sl_px = current_price - (dist * HARD_SL_MULTIPLIER)
    tp1_px = current_price + (dist * float(SPOT_CONFIG.get("risk_reward_multiplier", 2.0)))
    score = adx14 + spread

    return {
        "pair": pair,
        "price": current_price,
        "atr": atr,
        "sl": sl_px,
        "hard_sl": hard_sl_px,
        "tp1": tp1_px,
        "ob_edge": sl_px,
        "score": round(score, 3),
        "reason": f"Macro Bull 24h Breakout | ADX={adx14:.1f} | Spread={spread:+.2f}% | 24hH=${high_24h:.6g}",
    }


def check_smc_accumulation_zone(pair: str, current_price: float) -> tuple[bool, str, float]:
    """
    LAYER 3 SMC FILTER: is the live price inside an active Bullish zone?
    Narrowest matching zone first. Returns (is_valid, reason, ob_edge_price) - on failure `reason` is a skip code.
    """
    try:
        buffer = current_price * 0.002
        pools = execute_query(
            """
            SELECT pool_type, top_price, bottom_price
            FROM liquidity_pools
            WHERE pair = ? AND direction = 'BULLISH' AND status IN ('PENDING', 'MITIGATED')
              AND bottom_price <= ? AND top_price >= ?
            ORDER BY (top_price - bottom_price) ASC LIMIT 10
            """, (pair, current_price + buffer, current_price - buffer), fetch_all=True
        )
        if not pools:
            return False, "no_zone_at_price", 0.0

        for pool in pools:
            top, bottom = float(pool["top_price"]), float(pool["bottom_price"])
            if bottom < current_price:
                return True, f"Price mitigated {pool['pool_type']} Demand Zone (${bottom:.4f} - ${top:.4f})", bottom
        return False, "price_below_zone", 0.0
    except Exception as e:
        return False, f"db_error: {e}", 0.0


def _compute_spot_tp(entry_price: float, ob_edge_price: float) -> float:
    risk_distance = max(0.0, entry_price - ob_edge_price)
    rr_multiplier = SPOT_CONFIG["risk_reward_multiplier"]
    tp = max(entry_price + (risk_distance * rr_multiplier), entry_price * (1.0 + MIN_TP_PCT / 100.0))
    if MAX_TP_PCT > 0:
        tp = min(tp, entry_price * (1.0 + MAX_TP_PCT / 100.0))
    return tp


def _compute_spot_sl(entry_price: float) -> float:
    if MAX_DRAWDOWN_PCT > 0:
        return entry_price * (1.0 - MAX_DRAWDOWN_PCT / 100.0)
    return 0.0


def _live_sell(pair: str, qty: float):
    """LIVE market sell on the SPOT client. Fees on spot buys are taken in the base coin, so never sell more than we hold."""
    symbol = pair.replace("/", "")
    live_spot_exchange.load_markets()
    try:
        base = pair.split("/")[0]
        free = float(live_spot_exchange.fetch_balance().get("free", {}).get(base, qty) or qty)
        qty = min(qty, free)
    except Exception:
        pass
    qty_to_sell = float(live_spot_exchange.amount_to_precision(symbol, qty))
    return live_spot_exchange.create_order(symbol, "market", "sell", qty_to_sell)


# =============================================================================
# MAIN EXECUTION ENGINE
# =============================================================================

def run_spot_scalper_tick() -> str:
    """Master loop targeting Macro-Gated Bull Breakouts, Tiered TP1 + ATR Trailing Runner & Capital Protection."""

    # 1. READ GOD-MODE STATE (fail safe: anything but an explicit "0" is PAPER)
    mode_row = execute_query("SELECT value FROM bot_settings WHERE key = 'paper_trading_enabled'", fetch_one=True)
    is_paper = not (mode_row and str(mode_row["value"]).strip() == "0")
    CURRENT_MODE = "PAPER" if is_paper else "LIVE"

    halt_row = execute_query("SELECT value FROM bot_settings WHERE key = 'macro_halt'", fetch_one=True)
    is_halted = bool(halt_row and str(halt_row["value"]).strip().lower() in ("1", "true"))

    accounts = execute_query("SELECT * FROM accounts WHERE spot_enabled = 1", fetch_all=True)
    if not accounts:
        return "Execution halted: No active Spot accounts enabled."

    activity_summary = []
    now_str = datetime.now(timezone.utc).isoformat()
    now_bucket = current_candle_bucket()

    atr_rows = execute_query("SELECT pair, atr FROM trading_pairs", fetch_all=True) or []
    atr_map = {r["pair"]: float(r.get("atr") or 0.0) for r in atr_rows}
    btc_macro = get_btc_spot_macro() if USE_MACRO_BREAKOUT_STRATEGY else {"bullish_entry": True, "bearish_exit": False}

    # -------------------------------------------------------------------------
    # PHASE 1: MANAGE OPEN POSITIONS
    # -------------------------------------------------------------------------
    for acct in accounts:
        acct_id = acct["account_id"]

        open_positions = execute_query(
            "SELECT * FROM spot_trades WHERE account_id = ? AND status = 'OPEN' AND trade_mode = ?",
            (acct_id, CURRENT_MODE), fetch_all=True
        )

        for trade in open_positions:
            pair = trade["pair"]
            trade_id = trade["id"]

            current_price = get_live_price_safely(pair)
            if current_price <= 0:
                _note_skip("stale_prices", pair)
                continue

            entry_price = float(trade["entry_price"])
            profit_pct = ((current_price - entry_price) / entry_price) * 100.0

            orig_qty = float(trade["qty"])
            rem_qty = float(trade.get("remaining_qty") or orig_qty)
            accumulated_profit = float(trade.get("profit_usdt") or 0.0)

            tp1_hit = int(trade.get("tp1_hit") or 0)
            dynamic_tp1 = float(trade.get("dynamic_tp1") or 0.0)
            current_sl = float(trade.get("current_sl") or 0.0)
            hard_sl = float(trade.get("hard_sl") or 0.0)
            watermark_price = float(trade.get("watermark_price") or entry_price)
            last_sl_bucket = int(trade.get("last_sl_check_bucket") or 0)
            candle_closed = (not CANDLE_CLOSE_SL_ENABLED) or (now_bucket > last_sl_bucket)

            if current_price > watermark_price:
                watermark_price = current_price
            next_bucket = now_bucket if candle_closed else last_sl_bucket
            execute_query(
                "UPDATE spot_trades SET watermark_price = ?, last_sl_check_bucket = ? WHERE id = ?",
                (watermark_price, next_bucket, trade_id), commit=True
            )

            # --- DECIDE WHETHER TO EXIT (PARTIAL OR FULL) ---
            close_reason = ""
            qty_to_sell = rem_qty
            full_close = True

            pair_atr = atr_map.get(pair, 0.0)
            use_atr_trail = pair_atr > 0.0 and TRAILING_ATR_MULTIPLIER > 0.0
            trail_dist = (pair_atr * TRAILING_ATR_MULTIPLIER) if use_atr_trail else (watermark_price * (SPOT_CONFIG["trailing_buffer_pct"] / 100.0))

            hit_hard_sl = (not tp1_hit) and hard_sl > 0 and current_price <= hard_sl
            hit_candle_sl = (not tp1_hit) and (
                (current_sl > 0 and current_price <= current_sl and candle_closed)
                or (current_sl <= 0 and MAX_DRAWDOWN_PCT > 0 and profit_pct <= -MAX_DRAWDOWN_PCT and candle_closed)
            )

            if is_halted:
                close_reason = "MACRO HALT (Flattened)"
            elif USE_MACRO_BREAKOUT_STRATEGY and MACRO_BEAR_EXIT_ENABLED and btc_macro.get("bearish_exit"):
                close_reason = "MACRO BEAR EXIT (Capital Protected)"
            elif hit_hard_sl:
                close_reason = "HARD SL (Emergency Circuit Breaker)"
            elif hit_candle_sl:
                close_reason = f"DRAWDOWN STOP (-{MAX_DRAWDOWN_PCT:g}%)"
            elif not tp1_hit and dynamic_tp1 > 0 and current_price >= dynamic_tp1:
                tp1_ratio = float(SPOT_CONFIG.get("tp1_close_ratio", 0.40))
                if 0.0 < tp1_ratio < 0.999:
                    qty_to_sell = min(orig_qty * tp1_ratio, rem_qty)
                    full_close = qty_to_sell >= rem_qty - 1e-12
                    close_reason = f"TP1 SECURED ({int(round(tp1_ratio * 100))}% Locked, Runner Trailing)"
                else:
                    close_reason = "TP SECURED (100% Bag Locked)"
            elif tp1_hit:
                trail_trigger = watermark_price - trail_dist
                trail_ready = candle_closed if (CANDLE_CLOSE_SL_ENABLED and use_atr_trail) else True
                if trail_ready and current_price <= trail_trigger and current_price > entry_price:
                    close_reason = f"TRAILING TP HIT (from peak ${watermark_price:.4f})"
                elif current_sl > 0 and current_price <= current_sl and candle_closed:
                    close_reason = "BREAKEVEN SL (Spot Runner Protected)"

            if not close_reason:
                continue

            if not is_paper:
                try:
                    _live_sell(pair, qty_to_sell)
                except Exception as e:
                    add_log("ERROR", "api_execution", f"Failed LIVE EXIT ({close_reason}) for {pair}: {e}")
                    continue

            sell_notional = qty_to_sell * current_price
            fee_usdt = sell_notional * (SPOT_CONFIG["fee_pct"] / 100.0)
            net_profit = (sell_notional - (qty_to_sell * entry_price)) - fee_usdt
            final_pnl = accumulated_profit + net_profit

            if full_close:
                updated = execute_update_rowcount(
                    """
                    UPDATE spot_trades
                    SET status = 'CLOSED', exit_price = ?, remaining_qty = 0, profit_usdt = ?, profit_pct = ?, closed_at = ?
                    WHERE id = ? AND status = 'OPEN'
                    """, (current_price, final_pnl, profit_pct, now_str, trade_id)
                )
            else:
                be_sl = entry_price * 1.003  # breakeven + 0.2% round-trip fee cushion
                updated = execute_update_rowcount(
                    """
                    UPDATE spot_trades
                    SET remaining_qty = ?, profit_usdt = ?, profit_pct = ?, tp1_hit = 1, current_sl = ?
                    WHERE id = ? AND status = 'OPEN' AND tp1_hit = 0
                    """, (rem_qty - qty_to_sell, final_pnl, profit_pct, be_sl, trade_id)
                )

            if updated == 0:
                continue

            execute_query(
                "UPDATE accounts SET spot_balance_usdt = spot_balance_usdt + ? WHERE account_id = ?",
                (sell_notional - fee_usdt, acct_id), commit=True
            )

            level = "SUCCESS" if final_pnl >= 0 else "WARNING"
            log_msg = f"[{CURRENT_MODE}] {close_reason}: {pair} at ${current_price:,.6g} | PnL: ${final_pnl:+.2f}"
            add_log(level, "apextick_bot", log_msg)
            activity_summary.append(log_msg)

    # -------------------------------------------------------------------------
    # PHASE 2: EVALUATE NEW SPOT ENTRIES
    # -------------------------------------------------------------------------
    if is_halted:
        _flush_skip_log()
        return " | ".join(activity_summary) if activity_summary else "Spot Entries Disabled: MACRO KILL-SWITCH ACTIVE."

    if not is_paper and os.getenv("ALLOW_LIVE_TRADING", "0") != "1":
        _note_skip("live_locked")
        _flush_skip_log()
        return " | ".join(activity_summary) if activity_summary else "Spot entries paused: LIVE mode is locked (ALLOW_LIVE_TRADING != 1)."

    pairs = execute_query(
        """
        SELECT pair, last_price, change_24h_pct, atr
        FROM trading_pairs
        WHERE status = 'ACTIVE' AND spot_supported = 1 AND last_price > 0
        ORDER BY volume_24h_usd DESC
        """, fetch_all=True
    )
    if not pairs:
        return "Execution halted: No valid pairs in database."

    override_row = execute_query("SELECT value FROM bot_settings WHERE key = 'btc_gate_override'", fetch_one=True)
    gate_override = bool(override_row and str(override_row["value"]).strip() == "1")

    if not gate_override:
        allowed, gate_reason = is_trading_allowed_by_btc_gate()
        if not allowed:
            _note_skip("btc_gate_block")
            _flush_skip_log()
            return " | ".join(activity_summary) if activity_summary else f"Spot paused: BTC Gate BLOCK ({gate_reason})"

        if PAUSE_ON_BTC_RANGING:
            row = execute_query("SELECT regime FROM market_regimes WHERE pair = 'BTC/USDT'", fetch_one=True)
            btc_regime = row["regime"] if row else "TRENDING"
            if btc_regime == "RANGING":
                _note_skip("btc_ranging")
                _flush_skip_log()
                return " | ".join(activity_summary) if activity_summary else "Spot paused: BTC is currently RANGING."

    if USE_MACRO_BREAKOUT_STRATEGY and not btc_macro.get("bullish_entry"):
        _note_skip("btc_macro_not_bullish")
        _flush_skip_log()
        return " | ".join(activity_summary) if activity_summary else "Spot paused: Waiting for BTC Macro Bull Trend."

    regime_rows = execute_query("SELECT * FROM market_regimes", fetch_all=True) or []
    regime_map = {r["pair"]: r for r in regime_rows}

    for acct in accounts:
        acct_id = acct["account_id"]
        fresh_acct = execute_query("SELECT * FROM accounts WHERE account_id = ?", (acct_id,), fetch_one=True)
        balance = float(fresh_acct["spot_balance_usdt"] or 0.0)
        available_usdt = min(balance, float(fresh_acct.get("spot_capital_cap") or 999999.0))

        fee_frac = float(SPOT_CONFIG.get("fee_pct", 0.1)) / 100.0
        if (available_usdt / (1.0 + fee_frac)) < SPOT_CONFIG["min_trade_usdt"]:
            _note_skip("low_balance")
            continue

        on_cooldown, _ = is_account_on_spot_cooldown(acct_id, CURRENT_MODE)
        if on_cooldown:
            _note_skip("account_cooldown")
            continue

        open_positions = execute_query(
            "SELECT pair FROM spot_trades WHERE account_id = ? AND status = 'OPEN' AND trade_mode = ?",
            (acct_id, CURRENT_MODE), fetch_all=True
        )
        if len(open_positions) >= SPOT_CONFIG["max_open_positions"]:
            _note_skip("max_positions")
            continue
        held_pairs = {p["pair"] for p in open_positions}

        futures_held_pairs = set()
        if BLOCK_IF_HELD_IN_FUTURES:
            f_rows = execute_query(
                "SELECT pair FROM futures_trades WHERE account_id = ? AND status = 'OPEN' AND trade_mode = ?",
                (acct_id, CURRENT_MODE), fetch_all=True
            ) or []
            futures_held_pairs = {r["pair"] for r in f_rows}

        candidates = []
        for p_info in pairs:
            pair = p_info["pair"]
            if pair in ("BTC/USDT", "ETH/USDT", "BNB/USDT") or pair in held_pairs:
                continue
            if pair in futures_held_pairs:
                _note_skip("held_in_futures", pair)
                continue

            current_price = get_live_price_safely(pair)
            if current_price <= 0:
                _note_skip("stale_prices", pair)
                continue

            if is_pair_on_loss_cooldown(acct_id, pair, CURRENT_MODE):
                _note_skip("pair_loss_cooldown", pair)
                continue

            atr = float(p_info.get("atr") or 0.0)
            if USE_MACRO_BREAKOUT_STRATEGY:
                cand = evaluate_spot_setup(
                    pair=pair,
                    current_price=current_price,
                    atr=atr,
                    regime_row=regime_map.get(pair),
                    btc_macro=btc_macro,
                )
                if not cand:
                    _note_skip("no_spot_breakout", pair)
                    continue
                candidates.append(cand)
            else:
                passed_smc, smc_reason, ob_edge_price = check_smc_accumulation_zone(pair, current_price)
                if not passed_smc:
                    _note_skip(smc_reason.split(":")[0], pair)
                    continue
                if ob_edge_price >= current_price:
                    _note_skip("price_beyond_edge", pair)
                    continue
                dynamic_tp1 = _compute_spot_tp(current_price, ob_edge_price)
                drawdown_sl = _compute_spot_sl(current_price)
                candidates.append({
                    "pair": pair,
                    "price": current_price,
                    "atr": atr,
                    "sl": drawdown_sl,
                    "hard_sl": 0.0,
                    "tp1": dynamic_tp1,
                    "ob_edge": ob_edge_price,
                    "score": 1.0,
                    "reason": smc_reason,
                })
                break

        if not candidates:
            continue

        candidates.sort(key=lambda c: c["score"], reverse=True)
        chosen = candidates[0]

        pair = chosen["pair"]
        current_price = chosen["price"]
        atr = chosen["atr"]
        ob_edge_price = chosen["ob_edge"]
        drawdown_sl = chosen["sl"]
        hard_sl_px = chosen["hard_sl"]
        dynamic_tp1 = chosen["tp1"]
        entry_reason = chosen["reason"]

        trade_usdt = get_dynamic_spot_margin(available_usdt, atr, current_price)
        if trade_usdt < SPOT_CONFIG["min_trade_usdt"]:
            _note_skip("low_balance", pair)
            continue

        qty = trade_usdt / current_price

        if not is_paper:
            try:
                symbol = pair.replace("/", "")
                live_spot_exchange.load_markets()
                qty = float(live_spot_exchange.amount_to_precision(symbol, qty))
                order = live_spot_exchange.create_order(symbol, "market", "buy", qty)
                current_price = float(order.get("average") or order.get("price") or current_price)
                qty = float(order.get("filled") or qty)
                trade_usdt = qty * current_price
                if not USE_MACRO_BREAKOUT_STRATEGY:
                    dynamic_tp1 = _compute_spot_tp(current_price, ob_edge_price)
                    drawdown_sl = _compute_spot_sl(current_price)
            except Exception as e:
                add_log("ERROR", "api_execution", f"Failed LIVE ENTRY for {pair}: {e}")
                continue

        entry_fee = trade_usdt * (SPOT_CONFIG["fee_pct"] / 100.0)

        execute_query(
            """
            INSERT INTO spot_trades (
                account_id, pair, trade_mode, status, entry_price, qty, remaining_qty, notional_usdt,
                ob_edge_price, current_sl, hard_sl, dynamic_tp1, watermark_price,
                last_sl_check_bucket, opened_at, profit_usdt
            ) VALUES (?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                acct_id, pair, CURRENT_MODE, current_price, qty, qty, trade_usdt,
                ob_edge_price, drawdown_sl, hard_sl_px, dynamic_tp1, current_price,
                now_bucket, now_str, -entry_fee,
            ),
            commit=True
        )
        execute_query(
            "UPDATE accounts SET spot_balance_usdt = spot_balance_usdt - ? WHERE account_id = ?",
            (trade_usdt + entry_fee, acct_id), commit=True
        )

        tp_pct = (dynamic_tp1 / current_price - 1.0) * 100.0
        sl_pct = ((1.0 - drawdown_sl / current_price) * 100.0) if drawdown_sl > 0 else 0.0
        sl_note = f"SL ${drawdown_sl:.6g} (-{sl_pct:.2f}%)" if drawdown_sl > 0 else "no stop"
        msg = (
            f"[{fresh_acct['display_name']}] {CURRENT_MODE} SPOT ENTRY: Bought {pair} at ${current_price:,.6g} (${trade_usdt:.2f}, fee ${entry_fee:.3f})\n"
            f"TP1 Locked @ ${dynamic_tp1:.6g} (+{tp_pct:.2f}%) | {sl_note}\n"
            f"Logic: {entry_reason}"
        )
        add_log("INFO", "apextick_bot", msg)
        activity_summary.append(msg)

    _flush_skip_log()
    return " | ".join(activity_summary) if activity_summary else "Spot Engine: Monitoring Macro Breakout Setups."
