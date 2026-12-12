"""Per-coin 5m/15m pressure.

This is the shape on HyperFlow's public signal stream: green-candle volume
versus red-candle volume, plus the price change over that same window.
The futures bot there locks a win near a 2.4% move and cuts a loss near 0.3%.
The coin decides the side. Bitcoin only vetoes when it is ticking the other way.
"""
from __future__ import annotations


def _ohlcv(row) -> tuple[float, float, float, float, float]:
    if len(row) >= 6:
        o, h, l, c, v = row[1], row[2], row[3], row[4], row[5]
    else:
        o, h, l, c, v = row[0], row[1], row[2], row[3], row[4]
    return float(o), float(h), float(l), float(c), float(v)


def window_stats(rows: list, n: int) -> dict | None:
    """Buy/sell pressure and blend over the last n candles. Needs one candle before the window."""
    parsed = [_ohlcv(r) for r in rows]
    if len(parsed) < n + 1 or n <= 0:
        return None
    chunk = parsed[-n:]
    prev_close = parsed[-n - 1][3]
    vol = sum(bar[4] for bar in chunk)
    if vol <= 0 or prev_close <= 0:
        return None
    green = sum(bar[4] for bar in chunk if bar[3] >= bar[0])
    buy = green / vol * 100.0
    blend = (chunk[-1][3] / prev_close - 1.0) * 100.0
    return {"buy": buy, "sell": 100.0 - buy, "blend": blend}


def score_klines(rows: list) -> dict | None:
    s5 = window_stats(rows, 5)
    s15 = window_stats(rows, 15)
    if not s5 or not s15:
        return None
    return {
        "buy5": s5["buy"],
        "sell5": s5["sell"],
        "blend5": s5["blend"],
        "buy15": s15["buy"],
        "sell15": s15["sell"],
        "blend15": s15["blend"],
    }


def pick_side(stats: dict, cfg: dict) -> str | None:
    """SHORT or LONG when the 15m read is extreme and the 5m read agrees."""
    sell_min = float(cfg.get("coin_sell_min_pct", 75.0))
    buy_min = float(cfg.get("coin_buy_min_pct", 75.0))
    blend_min = float(cfg.get("coin_blend_min_pct", 1.0))
    if (
        stats["sell15"] >= sell_min
        and stats["sell5"] >= 60.0
        and stats["blend15"] <= -blend_min
        and stats["blend5"] <= 0.15
    ):
        return "SHORT"
    if (
        stats["buy15"] >= buy_min
        and stats["buy5"] >= 60.0
        and stats["blend15"] >= blend_min
        and stats["blend5"] >= -0.15
    ):
        return "LONG"
    return None
