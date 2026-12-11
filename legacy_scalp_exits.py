"""
HyperFlow future_legacy-style exit decisions (pure functions).

Price moves are in percent of entry (not leveraged). Positive = favorable for the position.
"""
from __future__ import annotations

from config import LEGACY_SCALP_CONFIG


def favorable_move_pct(direction: str, entry: float, price: float) -> float:
    if entry <= 0:
        return 0.0
    if direction == "LONG":
        return (price / entry - 1.0) * 100.0
    return (1.0 - price / entry) * 100.0


def peak_favorable_pct(direction: str, entry: float, watermark: float) -> float:
    return favorable_move_pct(direction, entry, watermark)


def update_watermark(direction: str, watermark: float, price: float) -> float:
    if direction == "LONG":
        return max(watermark, price)
    return min(watermark, price)


def decide_exit(
    *,
    direction: str,
    entry: float,
    price: float,
    watermark: float,
    seconds_open: float,
    recovery_started_at: float | None,
    now_ts: float,
    cfg: dict | None = None,
) -> tuple[str | None, float]:
    """
    Returns (reason, exit_price) or (None, price) if no exit.
    Reasons mirror HyperFlow tags where possible.
    """
    cfg = cfg or LEGACY_SCALP_CONFIG
    candle_sl = float(cfg["candle_sl_pct"])
    pullback = float(cfg["peak_pullback_pct"])
    levels = [float(x) for x in cfg["peak_levels_pct"]]
    rec_max = float(cfg["sl_recovery_max_seconds"])
    rec_near = float(cfg["sl_recovery_exit_abs_pct"])
    weak_min = float(cfg["weak_recovery_min_pct"])

    fav = favorable_move_pct(direction, entry, price)
    peak = peak_favorable_pct(direction, entry, watermark)

    # 1) Peak trail: once peak reached a ladder level, exit if pullback from peak >= pullback
    armed_level = 0.0
    for lvl in levels:
        if peak >= lvl:
            armed_level = lvl
    if armed_level > 0 and (peak - fav) >= pullback and fav > 0:
        # Map to PEAK_N by highest level reached
        n = 1
        for i, lvl in enumerate(levels, start=1):
            if peak >= lvl:
                n = i
        return f"PEAK_{n}_TP_REACHED", price

    # 2) Weak recovery: was adverse enough to start recovery, now green enough
    if recovery_started_at is not None and fav >= weak_min:
        return "WEAK_RECOVERY_EXIT", price

    # 3) Blow-through. A scalp stop is 0.35%. Past hard_cut the bounce is dead,
    # so cut on this tick instead of waiting 45s and selling a much worse price.
    hard_cut = float(cfg.get("hard_cut_pct", 0.55))
    if fav <= -hard_cut:
        return "CANDLE_SL_REACHED", price

    # 4) Inside the stop band: quick flash, or a short recovery if it is still contained.
    if fav <= -candle_sl:
        if recovery_started_at is None:
            # Caller should set recovery_started_at=now; first touch can flash candle SL if very fast
            if seconds_open <= 8:
                return "CANDLE_SL_REACHED", price
            return None, price  # enter recovery wait
        held = now_ts - recovery_started_at
        if abs(fav) <= rec_near:
            return "SL_RECOVERY_EXIT", price
        if held >= rec_max:
            return "CANDLE_SL_REACHED", price
        return None, price

    # Recovered back near flat during recovery window
    if recovery_started_at is not None and abs(fav) <= rec_near:
        return "SL_RECOVERY_EXIT", price

    return None, price
