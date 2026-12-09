"""
HyperFlow future_legacy-style PAPER scalp engine.

Separate account from the MTF Futures sniper. Fast loop, tiny tickets, tight exits
(CANDLE_SL / PEAK ladder / SL_RECOVERY). Entries v1 use BTC trade-pressure bias.
LIVE orders are intentionally never sent from this module.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from btc_decline_signal import MARKET_STATE, get_fresh_price
from config import LEGACY_SCALP_CONFIG
from database import add_log, execute_query, execute_update_rowcount
from legacy_scalp_exits import decide_exit, favorable_move_pct, update_watermark

ENGINE_TAG = "legacy_scalp"
ACCT_ID = str(LEGACY_SCALP_CONFIG.get("account_id") or "Legacy_Scalp_Paper_150")


def _cfg() -> dict:
    return LEGACY_SCALP_CONFIG


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(iso_str: str) -> float:
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _paper_fill(price: float, is_buy: bool, slip_pct: float) -> float:
    slip = slip_pct / 100.0
    return price * (1.0 + slip) if is_buy else price * (1.0 - slip)


def _load_context(trade: dict) -> dict:
    raw = trade.get("entry_context") or ""
    if not raw:
        return {"engine": ENGINE_TAG}
    try:
        ctx = json.loads(raw)
        if not isinstance(ctx, dict):
            return {"engine": ENGINE_TAG}
        ctx.setdefault("engine", ENGINE_TAG)
        return ctx
    except Exception:
        return {"engine": ENGINE_TAG, "raw": str(raw)[:120]}


def _save_context(trade_id: int, ctx: dict) -> None:
    execute_query(
        "UPDATE futures_trades SET entry_context = ? WHERE id = ?",
        (json.dumps(ctx, separators=(",", ":")), trade_id),
        commit=True,
    )


def _is_paper_mode() -> bool:
    row = execute_query("SELECT value FROM bot_settings WHERE key = 'paper_trading_enabled'", fetch_one=True)
    return not (row and str(row["value"]).strip() == "0")


def _macro_halted() -> bool:
    row = execute_query("SELECT value FROM bot_settings WHERE key = 'macro_halt'", fetch_one=True)
    return bool(row and str(row["value"]).strip().lower() in ("1", "true"))


def _account_on_cooldown(mode: str, cooldown_s: float) -> bool:
    row = execute_query(
        """SELECT opened_at FROM futures_trades
           WHERE account_id = ? AND trade_mode = ?
           ORDER BY id DESC LIMIT 1""",
        (ACCT_ID, mode),
        fetch_one=True,
    )
    if not row or not row.get("opened_at"):
        return False
    try:
        return (time.time() - _parse_iso(row["opened_at"])) < cooldown_s
    except Exception:
        return False


def _pair_on_cooldown(pair: str, mode: str, cooldown_s: float) -> bool:
    row = execute_query(
        """SELECT closed_at FROM futures_trades
           WHERE account_id = ? AND trade_mode = ? AND pair = ? AND status = 'CLOSED'
           ORDER BY id DESC LIMIT 1""",
        (ACCT_ID, mode, pair),
        fetch_one=True,
    )
    if not row or not row.get("closed_at"):
        return False
    try:
        return (time.time() - _parse_iso(row["closed_at"])) < cooldown_s
    except Exception:
        return False


def _close_trade(trade: dict, exit_price: float, reason: str, fee_pct: float) -> None:
    """Full close of a legacy scalp paper trade (relative balance credit)."""
    trade_id = int(trade["id"])
    entry = float(trade["entry_price"])
    direction = trade["direction"]
    lev = int(trade["leverage"])
    rem = float(trade.get("remaining_margin_usdt") or trade["margin_usdt"])
    banked = float(trade.get("pnl_usdt") or 0.0)  # usually -entry fee so far
    notional = rem * lev
    exit_fee = notional * (fee_pct / 100.0)
    ret = ((exit_price - entry) / entry if direction == "LONG" else (entry - exit_price) / entry) * lev
    runner = rem * ret - exit_fee
    total_pnl = banked + runner
    orig = float(trade["margin_usdt"])
    pnl_pct = (total_pnl / orig * 100.0) if orig > 0 else 0.0
    now_str = _now_iso()

    changed = execute_update_rowcount(
        """UPDATE futures_trades
           SET status = 'CLOSED', exit_price = ?, closed_at = ?, close_type = ?,
               pnl_usdt = ?, pnl_pct = ?, remaining_margin_usdt = 0
           WHERE id = ? AND status = 'OPEN'""",
        (exit_price, now_str, reason, total_pnl, pnl_pct, trade_id),
    )
    if changed != 1:
        return

    # Credit remaining margin + runner result (banked fees already deducted at entry)
    credit = rem + runner
    execute_query(
        "UPDATE accounts SET futures_balance_usdt = futures_balance_usdt + ? WHERE account_id = ?",
        (credit, ACCT_ID),
        commit=True,
    )
    add_log(
        "SUCCESS" if total_pnl >= 0 else "WARNING",
        "legacy_scalp",
        f"[{ACCT_ID}] PAPER {reason}: {trade['pair']} {direction} closed. Final PnL: ${total_pnl:+.2f}",
    )


def _manage_open(mode: str, cfg: dict) -> int:
    """Returns number of exits taken this tick."""
    opens = execute_query(
        """SELECT * FROM futures_trades
           WHERE account_id = ? AND trade_mode = ? AND status = 'OPEN'""",
        (ACCT_ID, mode),
        fetch_all=True,
    ) or []
    if not opens:
        return 0

    fee_pct = float(cfg["fee_pct"])
    slip = float(cfg["paper_slippage_pct"])
    now_ts = time.time()
    exits = 0

    for trade in opens:
        pair = trade["pair"]
        direction = trade["direction"]
        entry = float(trade["entry_price"])
        live = get_fresh_price(pair)
        if live <= 0:
            # Stale feed: do nothing (fail closed on exits that need a price)
            row = execute_query(
                "SELECT last_price, updated_at FROM trading_pairs WHERE pair = ?",
                (pair,),
                fetch_one=True,
            )
            if not row:
                continue
            try:
                age = time.time() - _parse_iso(row["updated_at"])
            except Exception:
                age = 9999
            if age > 300 or float(row["last_price"] or 0) <= 0:
                continue
            live = float(row["last_price"])

        ctx = _load_context(trade)
        if ctx.get("engine") != ENGINE_TAG:
            continue

        wm = float(trade.get("watermark_price") or entry)
        wm = update_watermark(direction, wm, live)
        fav = favorable_move_pct(direction, entry, live)
        lev = int(trade["leverage"])
        roi = fav * lev
        peak = float(trade.get("peak_roi_pct") or 0.0)
        worst = float(trade.get("worst_roi_pct") or 0.0)
        peak = max(peak, roi)
        worst = min(worst, roi)

        execute_query(
            """UPDATE futures_trades
               SET watermark_price = ?, peak_roi_pct = ?, worst_roi_pct = ?
               WHERE id = ? AND status = 'OPEN'""",
            (wm, peak, worst, trade["id"]),
            commit=True,
        )

        try:
            seconds_open = now_ts - _parse_iso(trade["opened_at"])
        except Exception:
            seconds_open = 0.0

        recovery_started_at = ctx.get("recovery_started_at")
        max_hold = float(cfg.get("max_hold_seconds") or 0.0)
        timeout_min = float(cfg.get("timeout_min_fav_pct", 0.40))
        reason = None
        if max_hold > 0 and seconds_open >= max_hold and fav < timeout_min and recovery_started_at is None:
            reason = "SCALP_TIMEOUT"
        if reason is None:
            reason, _ = decide_exit(
                direction=direction,
                entry=entry,
                price=live,
                watermark=wm,
                seconds_open=seconds_open,
                recovery_started_at=recovery_started_at,
                now_ts=now_ts,
                cfg=cfg,
            )

        # Arm recovery wait when decide_exit returns None but fav is past candle SL
        candle_sl = float(cfg["candle_sl_pct"])
        if reason is None and fav <= -candle_sl and recovery_started_at is None and seconds_open > 8:
            ctx["recovery_started_at"] = now_ts
            _save_context(int(trade["id"]), ctx)
            continue

        if reason is None:
            continue

        is_buy = direction == "SHORT"  # covering a short = buy
        exit_px = _paper_fill(live, is_buy=is_buy, slip_pct=slip)
        _close_trade(trade, exit_px, reason, fee_pct)
        exits += 1

    return exits


def _last_closed_btc_1h_return_pct() -> float | None:
    """Return of the last *closed* BTC 1h candle, in percent. None if no tape."""
    kl = MARKET_STATE.get("klines_1h") or []
    if len(kl) < 2:
        return None
    bar = kl[-2]
    try:
        o = float(bar.get("o") or 0.0)
        c = float(bar.get("c") or 0.0)
    except Exception:
        return None
    if o <= 0:
        return None
    return (c / o - 1.0) * 100.0


def _pick_direction(cfg: dict) -> str | None:
    """
    Closest known HyperFlow bias — not their private entry formula.
    SHORT only when sell pressure is clearly dominant AND the last closed
    BTC hour is not green. LONG only if prefer_short is off.
    """
    buy = float(MARKET_STATE.get("buy_pressure_pct", 50.0))
    sell = float(MARKET_STATE.get("sell_pressure_pct", 50.0))
    pressure_ts = float(MARKET_STATE.get("pressure_ts") or 0.0)
    max_age = float(cfg.get("pressure_max_age_seconds", 30))
    if pressure_ts <= 0 or (time.time() - pressure_ts) > max_age:
        return None

    prefer_short = bool(cfg.get("prefer_short", True))
    if sell >= float(cfg["entry_min_sell_pressure_pct"]) and buy <= float(cfg["entry_max_buy_pressure_pct"]):
        green_block = float(cfg.get("block_short_if_btc_1h_green_pct", 0.15))
        btc_1h = _last_closed_btc_1h_return_pct()
        if btc_1h is not None and btc_1h >= green_block:
            return None
        return "SHORT"
    if not prefer_short and buy >= float(cfg.get("entry_min_buy_pressure_pct", 55.0)):
        return "LONG"
    return None


def _open_entry(mode: str, cfg: dict) -> str | None:
    if _account_on_cooldown(mode, float(cfg.get("account_entry_cooldown_seconds", 45))):
        return "account_cooldown"

    direction = _pick_direction(cfg)
    if not direction:
        return "no_pressure_edge"

    open_rows = execute_query(
        """SELECT pair FROM futures_trades
           WHERE account_id = ? AND trade_mode = ? AND status = 'OPEN'""",
        (ACCT_ID, mode),
        fetch_all=True,
    ) or []
    max_pos = int(cfg.get("max_open_positions", 4))
    if len(open_rows) >= max_pos:
        return "max_positions"
    held = {r["pair"] for r in open_rows}

    min_vol = float(cfg.get("min_volume_24h_usd", 20_000_000))
    skip_bases = set(cfg.get("skip_bases") or [])
    pairs = execute_query(
        """SELECT pair, last_price, volume_24h_usd
           FROM trading_pairs
           WHERE status = 'ACTIVE' AND futures_supported = 1 AND last_price > 0
             AND volume_24h_usd >= ?
           ORDER BY volume_24h_usd DESC""",
        (min_vol,),
        fetch_all=True,
    ) or []

    acct = execute_query("SELECT * FROM accounts WHERE account_id = ?", (ACCT_ID,), fetch_one=True)
    if not acct:
        return "no_account"
    bal = float(acct["futures_balance_usdt"] or 0.0)
    cap = float(acct.get("futures_capital_cap") or cfg["capital_cap_usdt"])
    available = min(bal, cap)
    margin = float(cfg["fixed_margin_usdt"])
    lev = int(cfg["leverage"])
    fee_pct = float(cfg["fee_pct"]) / 100.0
    slip = float(cfg["paper_slippage_pct"])
    entry_fee = margin * lev * fee_pct
    if available < margin + entry_fee:
        return "low_margin"

    pair_cd = float(cfg.get("pair_cooldown_seconds", 180))
    chosen = None
    for p in pairs:
        pair = p["pair"]
        base = pair.split("/")[0]
        if base in skip_bases or pair in held:
            continue
        if _pair_on_cooldown(pair, mode, pair_cd):
            continue
        px = get_fresh_price(pair)
        if px <= 0:
            continue
        chosen = (pair, px)
        break

    if not chosen:
        return "no_liquid_pair"

    pair, quote = chosen
    is_buy = direction == "LONG"
    fill = _paper_fill(quote, is_buy=is_buy, slip_pct=slip)
    notional = margin * lev
    # Structural placeholders so dashboard columns aren't empty (exits use peak/recovery, not these)
    if direction == "LONG":
        sl = fill * (1.0 - float(cfg["candle_sl_pct"]) / 100.0)
        tp1 = fill * (1.0 + float(cfg["peak_levels_pct"][0]) / 100.0)
    else:
        sl = fill * (1.0 + float(cfg["candle_sl_pct"]) / 100.0)
        tp1 = fill * (1.0 - float(cfg["peak_levels_pct"][0]) / 100.0)

    ctx = {
        "engine": ENGINE_TAG,
        "protocol": cfg.get("protocol_target", "future_legacy"),
        "buy_pressure_pct": float(MARKET_STATE.get("buy_pressure_pct", 50.0)),
        "sell_pressure_pct": float(MARKET_STATE.get("sell_pressure_pct", 50.0)),
        "recovery_started_at": None,
    }
    now_str = _now_iso()
    execute_query(
        """
        INSERT INTO futures_trades (
            account_id, pair, trade_mode, direction, status, entry_price,
            margin_usdt, remaining_margin_usdt, notional_usdt, leverage,
            ob_edge_price, current_sl, hard_sl, dynamic_tp1, dynamic_tp2,
            watermark_price, last_sl_check_bucket, opened_at, pnl_usdt, entry_context,
            peak_roi_pct, worst_roi_pct
        ) VALUES (?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
        """,
        (
            ACCT_ID, pair, mode, direction, fill,
            margin, margin, notional, lev,
            sl, sl, sl, tp1, tp1,
            fill, 0, now_str, -entry_fee,
            json.dumps(ctx, separators=(",", ":")),
        ),
        commit=True,
    )
    execute_query(
        "UPDATE accounts SET futures_balance_usdt = futures_balance_usdt - ? WHERE account_id = ?",
        (margin + entry_fee, ACCT_ID),
        commit=True,
    )
    add_log(
        "INFO",
        "legacy_scalp",
        f"[{ACCT_ID}] PAPER ENTRY: {direction} on {pair} at ${fill:,.4f} "
        f"(Margin: ${margin:.2f} @ {lev}x | fee ${entry_fee:.3f}) | "
        f"Trigger: PRESSURE sell={ctx['sell_pressure_pct']:.1f}% buy={ctx['buy_pressure_pct']:.1f}%",
    )
    return None


def run_legacy_scalp_tick() -> str:
    """One tick of the legacy scalp paper engine."""
    cfg = _cfg()
    if not bool(cfg.get("enabled", False)):
        return "Legacy scalp disabled."

    if bool(cfg.get("paper_only", True)) and not _is_paper_mode():
        return "Legacy scalp paper-only: LIVE mode ignored."

    mode = "PAPER"
    if _macro_halted():
        # Flatten open legacy paper trades on macro halt
        opens = execute_query(
            """SELECT * FROM futures_trades
               WHERE account_id = ? AND trade_mode = ? AND status = 'OPEN'""",
            (ACCT_ID, mode),
            fetch_all=True,
        ) or []
        slip = float(cfg["paper_slippage_pct"])
        for trade in opens:
            live = get_fresh_price(trade["pair"]) or float(trade["entry_price"])
            is_buy = trade["direction"] == "SHORT"
            exit_px = _paper_fill(live, is_buy=is_buy, slip_pct=slip)
            _close_trade(trade, exit_px, "MACRO HALT (Panic Sell)", float(cfg["fee_pct"]))
        return "Legacy scalp halted: MACRO KILL-SWITCH ACTIVE."

    exits = _manage_open(mode, cfg)
    skip = _open_entry(mode, cfg)
    if exits:
        return f"Legacy scalp: {exits} exit(s)."
    if skip:
        return f"Legacy scalp: watching ({skip})."
    return "Legacy scalp: entry opened."
