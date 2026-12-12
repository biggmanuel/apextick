"""
HyperFlow future_legacy-style PAPER scalp engine.

Separate account from the MTF Futures sniper. This book is a scalper: the coin's
own 5m/15m pressure picks the side, and the trade is over within about 90 seconds.

Before a ticket:
  - that coin's 15m sell or buy pressure is extreme, and the 5m window agrees
  - the 15m blend has already moved at least 1% that way
  - BTC is not ticking hard the other way
  - the last 30 seconds have not already run the move (no chase)
  - one open scalp
  - a coin that just candle-stopped twice sits out for 15 minutes
The stop is a scalp stop: 0.35% can still try a quick bounce, past 0.55% it is cut.
LIVE orders are intentionally never sent from this module.
"""
from __future__ import annotations

import json
import time
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone

from btc_decline_signal import MARKET_STATE, get_fresh_price
from config import LEGACY_SCALP_CONFIG
from database import add_log, execute_query, execute_update_rowcount
from legacy_scalp_exits import decide_exit, favorable_move_pct, update_watermark
from legacy_scalp_pressure import pick_side, score_klines

ENGINE_TAG = "legacy_scalp"
ACCT_ID = str(LEGACY_SCALP_CONFIG.get("account_id") or "Legacy_Scalp_Paper_150")
# pair -> deque[(ts, price)] of the last few minutes. Scalp memory, not a chart.
_tape: dict[str, deque] = {}
_kline_cache: dict[str, tuple[float, list]] = {}
_kline_fetcher = None


def _cfg() -> dict:
    return LEGACY_SCALP_CONFIG


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(iso_str: str) -> float:
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def note_tape(pair: str, price: float, now: float | None = None) -> None:
    """Remember a price print. Tests call this; the live loop calls it every tick."""
    if not pair or price <= 0:
        return
    now = time.time() if now is None else now
    dq = _tape.get(pair)
    if dq is None:
        dq = deque(maxlen=240)
        _tape[pair] = dq
    if dq and now - dq[-1][0] < 0.8:
        dq[-1] = (now, float(price))
    else:
        dq.append((now, float(price)))


def clear_tape(pair: str | None = None) -> None:
    if pair is None:
        _tape.clear()
        _kline_cache.clear()
    else:
        _tape.pop(pair, None)
        _kline_cache.pop(pair, None)


def set_kline_fetcher(fn) -> None:
    """Tests inject candles. Live uses Binance 1m klines."""
    global _kline_fetcher
    _kline_fetcher = fn
    _kline_cache.clear()


def _fetch_binance_1m(pair: str) -> list:
    symbol = pair.replace("/", "")
    url = (
        "https://data-api.binance.vision/api/v3/klines"
        f"?symbol={symbol}&interval=1m&limit=20"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "ApexTick-Scalp/1.0"})
    with urllib.request.urlopen(req, timeout=4) as resp:
        batch = json.loads(resp.read().decode())
    return [
        [int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])]
        for k in batch
    ]


def load_klines(pair: str) -> list:
    now = time.time()
    hit = _kline_cache.get(pair)
    if hit and now - hit[0] < 45:
        return hit[1]
    rows: list = []
    try:
        rows = list(_kline_fetcher(pair) if _kline_fetcher else _fetch_binance_1m(pair))
    except Exception:
        if hit and now - hit[0] < 180:
            return hit[1]
        rows = []
    _kline_cache[pair] = (now, rows)
    return rows


def coin_impulse_pct(pair: str, seconds: float, now: float | None = None) -> float | None:
    """Percent change across the scalp window. None until we have actually watched it."""
    now = time.time() if now is None else now
    dq = _tape.get(pair)
    if not dq or seconds <= 0:
        return None
    cutoff = now - seconds
    anchor = None
    for ts, px in dq:
        if ts <= cutoff:
            anchor = (ts, px)
    if anchor is None:
        return None
    latest_ts, latest_px = dq[-1]
    if latest_ts - anchor[0] < seconds * 0.7 or anchor[1] <= 0:
        return None
    return (latest_px / anchor[1] - 1.0) * 100.0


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
        if live > 0:
            note_tape(pair, live)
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


def _watch_btc(cfg: dict) -> None:
    px = get_fresh_price("BTC/USDT")
    if px > 0:
        note_tape("BTC/USDT", px)


def _recent_candle_stops(pair: str, mode: str, window_s: float) -> int:
    since = (datetime.now(timezone.utc) - timedelta(seconds=window_s)).isoformat()
    row = execute_query(
        """SELECT COUNT(*) AS c FROM futures_trades
           WHERE account_id = ? AND trade_mode = ? AND pair = ? AND status = 'CLOSED'
             AND closed_at >= ? AND close_type LIKE '%CANDLE_SL%'""",
        (ACCT_ID, mode, pair, since),
        fetch_one=True,
    )
    return int(row["c"] or 0) if row else 0


def _btc_blocks(direction: str, cfg: dict) -> bool:
    """True when BTC's last half-minute is running against this scalp."""
    window = float(cfg.get("coin_confirm_seconds", 30))
    impulse = coin_impulse_pct("BTC/USDT", window)
    if impulse is None:
        return False
    block = float(cfg.get("btc_block_if_up_pct", 0.15))
    if direction == "SHORT" and impulse > block:
        return True
    if direction == "LONG" and impulse < -block:
        return True
    return False


def _chasing(direction: str, impulse: float | None, cfg: dict) -> bool:
    if impulse is None:
        return False
    cap = float(cfg.get("coin_confirm_max_pct", 1.20))
    if direction == "SHORT" and impulse <= -cap:
        return True
    if direction == "LONG" and impulse >= cap:
        return True
    return False


def _open_entry(mode: str, cfg: dict) -> str | None:
    if _account_on_cooldown(mode, float(cfg.get("account_entry_cooldown_seconds", 45))):
        return "account_cooldown"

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
    window = float(cfg.get("coin_confirm_seconds", 30))
    ban_count = int(cfg.get("pair_stop_ban_count", 2))
    ban_window = float(cfg.get("pair_stop_ban_seconds", 900))
    prefer_short = bool(cfg.get("prefer_short", False))
    chosen = None
    chosen_stats = None
    chosen_impulse = None
    saw_ban = False
    saw_btc = False
    saw_chase = False
    for p in pairs[:8]:
        pair = p["pair"]
        base = pair.split("/")[0]
        if base in skip_bases or pair in held:
            continue
        if _pair_on_cooldown(pair, mode, pair_cd):
            continue
        if _recent_candle_stops(pair, mode, ban_window) >= ban_count:
            saw_ban = True
            continue
        px = get_fresh_price(pair)
        if px <= 0:
            continue
        note_tape(pair, px)
        stats = score_klines(load_klines(pair))
        if not stats:
            continue
        direction = pick_side(stats, cfg)
        if prefer_short and direction == "LONG":
            continue
        if not direction:
            continue
        if _btc_blocks(direction, cfg):
            saw_btc = True
            continue
        impulse = coin_impulse_pct(pair, window)
        if _chasing(direction, impulse, cfg):
            saw_chase = True
            continue
        strength = abs(float(stats["blend15"]))
        if chosen is None or strength > chosen[0]:
            chosen = (strength, direction, pair, px)
            chosen_stats = stats
            chosen_impulse = impulse

    if not chosen:
        if saw_btc:
            return "btc_against"
        if saw_chase:
            return "chasing"
        if saw_ban:
            return "pair_on_stop_ban"
        return "no_coin_pressure"

    _, direction, pair, quote = chosen
    ctx_stats = chosen_stats or {}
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
        "buy_pressure_pct": round(float(ctx_stats.get("buy15") or 0.0), 2),
        "sell_pressure_pct": round(float(ctx_stats.get("sell15") or 0.0), 2),
        "blend5": round(float(ctx_stats.get("blend5") or 0.0), 3),
        "blend15": round(float(ctx_stats.get("blend15") or 0.0), 3),
        "coin_impulse_pct": None if chosen_impulse is None else round(float(chosen_impulse), 4),
        "btc_impulse_pct": coin_impulse_pct("BTC/USDT", float(cfg.get("coin_confirm_seconds", 30))),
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
        f"Scalp {direction}: 15m sell={ctx['sell_pressure_pct']:.0f}% "
        f"buy={ctx['buy_pressure_pct']:.0f}% blend={ctx['blend15']:+.2f}%",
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
    _watch_btc(cfg)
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
