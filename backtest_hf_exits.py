"""
Compare ApexTick MTF Futures entries under CURRENT wide ATR exits vs HyperFlow-style exits.

Same entries (1h MTF + pause_on_btc_chop). Only the exit / stop model changes:
  CURRENT          — ATR SL (1.5–5.5%), TP1/TP2, ATR trail after TP1
  HF_CANDLE_SL     — tight candle-close SL (~0.40% price), fixed TP ~2.2%
  HF_PEAK          — tight SL until +~1.8% favorable, then ~1.1% pullback trail from peak
  HF_PEAK_RECOVERY — HF_PEAK + hold up to N bars after SL breach for bounce to ~BE

Usage:
  python3 backtest_hf_exits.py
  python3 backtest_hf_exits.py --days 60
"""
from __future__ import annotations

import argparse
import json
from copy import deepcopy

from config import FUTURES_CONFIG, REGIME_CONFIG
from regime_manager import compute_ema_series, compute_rsi_series
from backtest_strategy import (
    DEFAULT_SYMBOLS,
    _adx_series,
    _atr_series,
    fetch_klines,
)


def _stats(trades: list[float], start_eq: float, end_eq: float, mdd: float, reasons: dict) -> dict:
    w = [p for p in trades if p > 0]
    l = [p for p in trades if p <= 0]
    pf = (sum(w) / abs(sum(l))) if sum(l) < 0 else (99.0 if w else 0.0)
    avg_win = (sum(w) / len(w)) if w else 0.0
    avg_loss = (sum(l) / len(l)) if l else 0.0
    return {
        "trades": len(trades),
        "win_rate_pct": round(len(w) / max(len(trades), 1) * 100.0, 1),
        "end_equity": round(end_eq, 2),
        "return_pct": round((end_eq - start_eq) / start_eq * 100.0, 2),
        "profit_factor": round(pf, 2),
        "max_dd_pct": round(mdd, 2),
        "avg_win_usdt": round(avg_win, 3),
        "avg_loss_usdt": round(avg_loss, 3),
        "exit_reasons": reasons,
    }


def run_futures_exit_profile(
    btc_klines: list,
    alt_klines: dict[str, list],
    profile: str,
    spread_min: float = 1.8,
    adx_min: float = 20.0,
    pause_on_btc_chop: bool = True,
) -> dict:
    """Zero-lookahead Futures portfolio with selectable exit profile."""
    bc = [x[4] for x in btc_klines]
    be9 = compute_ema_series(bc, 9)
    be21 = compute_ema_series(bc, 21)
    be50 = compute_ema_series(bc, 50)
    be200 = compute_ema_series(bc, 200)
    badx = _adx_series(btc_klines, 14)

    er_lookback = max(2, int(REGIME_CONFIG.get("er_lookback_candles", 12)))
    er_chop = float(REGIME_CONFIG.get("er_chop_threshold", 0.25))
    shock_4h = float(REGIME_CONFIG.get("shock_4h_move_pct", 3.5))
    btc_state = ["TREND"] * len(btc_klines)
    for i in range(max(210, er_lookback), len(btc_klines)):
        c_now = bc[i]
        c_4h = bc[i - 4] if i >= 4 else bc[0]
        pct_4h = ((c_now - c_4h) / c_4h) * 100.0 if c_4h > 0 else 0.0
        window = bc[i - er_lookback : i + 1]
        net_move = abs(window[-1] - window[0])
        path_len = sum(abs(window[j] - window[j - 1]) for j in range(1, len(window)))
        er = (net_move / path_len) if path_len > 0 else 0.0
        if abs(pct_4h) >= shock_4h:
            btc_state[i] = "SHOCK"
        elif er < er_chop:
            btc_state[i] = "CHOP"
        else:
            btc_state[i] = "TREND"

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

    f_fee = float(FUTURES_CONFIG["fee_pct"]) / 100.0
    f_slip = float(FUTURES_CONFIG["paper_slippage_pct"]) / 100.0
    lev = int(FUTURES_CONFIG["leverage"])
    f_max_pos = int(FUTURES_CONFIG["max_open_positions"])
    f_risk_pct = float(FUTURES_CONFIG["risk_per_trade_pct"]) / 100.0
    f_eq = float(FUTURES_CONFIG["capital_cap_usdt"])
    f_start = f_eq
    f_peak = f_eq
    f_max_dd = 0.0
    f_pos: dict = {}
    f_cd: dict = {}
    f_trades: list[float] = []
    reasons: dict[str, int] = {}

    # HyperFlow-inspired exit knobs (price %, not leveraged)
    hf_sl_pct = 0.40 / 100.0
    hf_tp_pct = 2.20 / 100.0
    hf_arm_pct = 1.80 / 100.0
    hf_trail_pct = 1.10 / 100.0
    hf_recovery_bars = 3  # up to 3h after SL breach to bounce near BE
    hf_recovery_target = 0.05 / 100.0  # exit recovery if within 0.05% of entry (favor side)

    def note_reason(r: str):
        reasons[r] = reasons.get(r, 0) + 1

    for i in range(210, len(btc_klines) - 1):
        b_spread = (be50[i] - be200[i]) / be200[i] * 100.0 if be200[i] > 0 else 0.0
        btc_bull = b_spread >= spread_min and be9[i] > be21[i] > be50[i] and badx[i] >= adx_min
        btc_bear = b_spread <= -spread_min and be9[i] < be21[i] < be50[i] and badx[i] >= adx_min
        in_chop = btc_state[i] == "CHOP"

        # --- manage open positions ---
        for sym in list(f_pos.keys()):
            pos = f_pos[sym]
            d = data[sym]
            if i >= len(d["k"]):
                continue
            _, o, h, l, c, _ = d["k"][i]
            dr, ep = pos["dir"], pos["ep"]
            pos["wm"] = max(pos["wm"], h) if dr == "LONG" else min(pos["wm"], l)

            closed, reason, px = False, "", c

            if profile == "CURRENT":
                sl, hsl, tp1, tp2 = pos["sl"], pos["hsl"], pos["tp1"], pos["tp2"]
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
                    tr_px = (
                        pos["wm"] - d["atr"][i] * float(FUTURES_CONFIG["trailing_atr_multiplier"])
                        if dr == "LONG"
                        else pos["wm"] + d["atr"][i] * float(FUTURES_CONFIG["trailing_atr_multiplier"])
                    )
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

            else:
                # HyperFlow-style profiles on 1h candle closes (conservative vs their 15s–60s loop)
                fav_ext = ((c / ep - 1.0) if dr == "LONG" else (1.0 - c / ep))
                peak_ext = (
                    (pos["wm"] / ep - 1.0) if dr == "LONG" else (1.0 - pos["wm"] / ep)
                )
                sl_px = ep * (1.0 - hf_sl_pct) if dr == "LONG" else ep * (1.0 + hf_sl_pct)
                tp_px = ep * (1.0 + hf_tp_pct) if dr == "LONG" else ep * (1.0 - hf_tp_pct)

                # Arm peak trail
                if profile in ("HF_PEAK", "HF_PEAK_RECOVERY") and peak_ext >= hf_arm_pct:
                    pos["peak_armed"] = True

                if pos.get("peak_armed"):
                    trail_px = (
                        pos["wm"] * (1.0 - hf_trail_pct) if dr == "LONG" else pos["wm"] * (1.0 + hf_trail_pct)
                    )
                    # Favorable fixed TP still allowed before trail pulls back
                    if (dr == "LONG" and h >= tp_px) or (dr == "SHORT" and l <= tp_px):
                        closed, reason, px = True, "HF_TP", tp_px
                    elif (dr == "LONG" and c <= trail_px) or (dr == "SHORT" and c >= trail_px):
                        closed, reason, px = True, "HF_PEAK_TRAIL", c
                else:
                    if (dr == "LONG" and h >= tp_px) or (dr == "SHORT" and l <= tp_px):
                        closed, reason, px = True, "HF_TP", tp_px

                # Tight candle-close SL / recovery
                if not closed:
                    breached = (dr == "LONG" and c <= sl_px) or (dr == "SHORT" and c >= sl_px)
                    if breached:
                        if profile == "HF_PEAK_RECOVERY":
                            if pos.get("recovery_from") is None:
                                pos["recovery_from"] = i
                            held = i - int(pos["recovery_from"])
                            near_be = (
                                (dr == "LONG" and c >= ep * (1.0 - hf_recovery_target))
                                or (dr == "SHORT" and c <= ep * (1.0 + hf_recovery_target))
                            )
                            if near_be and fav_ext >= -hf_recovery_target:
                                closed, reason, px = True, "HF_SL_RECOVERY", c
                            elif held >= hf_recovery_bars:
                                closed, reason, px = True, "HF_CANDLE_SL", c
                        else:
                            closed, reason, px = True, "HF_CANDLE_SL", c
                    else:
                        pos["recovery_from"] = None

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
                note_reason(reason)
                del f_pos[sym]
                f_cd[sym] = i + (4 if "SL" in reason else 1)
                f_peak = max(f_peak, f_eq)
                f_max_dd = min(f_max_dd, (f_eq - f_peak) / f_peak * 100.0)

        if pause_on_btc_chop and in_chop:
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
            if (
                btc_bull
                and c_spread >= spread_min
                and e9 > e21 > e50
                and ca >= adx_min
                and -2.0 <= ext21 <= 1.2
                and c > o
                and c > d["k"][i - 1][2]
                and 42 <= d["rsi"][i - 1] <= 62
            ):
                dist = max(c * 0.015, 1.8 * a)
                if dist / c <= 0.05:
                    sig = ("LONG", c - dist, c - dist * 1.6, c + dist * 2.2, c + dist * 4.5, ca + c_spread)
            elif (
                btc_bear
                and c_spread <= -spread_min
                and e9 < e21 < e50
                and ca >= adx_min
                and -1.2 <= ext21 <= 2.0
                and c < o
                and c < d["k"][i - 1][3]
                and 38 <= d["rsi"][i - 1] <= 58
            ):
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
                cands.append((sig[5], sym, c, sig))
        cands.sort(reverse=True)

        for _, sym, c, sig in cands:
            if len(f_pos) >= f_max_pos:
                break
            dr, sl, hsl, tp1, tp2, _ = sig
            ep = c * (1.0 + f_slip) if dr == "LONG" else c * (1.0 - f_slip)

            # Risk sizing: CURRENT uses wide stop distance; HF profiles use tight stop distance
            # → same $ risk budget implies larger HF margin (matches "risk $X per trade").
            if profile == "CURRENT":
                stop_dist = abs(ep - sl) / ep
            else:
                stop_dist = hf_sl_pct
            eff = stop_dist + 2.0 * f_fee + 2.0 * f_slip
            margin = min((f_eq * f_risk_pct) / (lev * max(eff, 1e-6)), f_eq * 0.10)
            ef = margin * lev * f_fee
            f_eq -= ef
            f_pos[sym] = {
                "dir": dr,
                "ep": ep,
                "sl": sl,
                "hsl": hsl,
                "tp1": tp1,
                "tp2": tp2,
                "orig": margin,
                "rem": margin,
                "banked": -ef,
                "tp1_hit": False,
                "tp2_hit": False,
                "wm": ep,
                "bar": i,
                "peak_armed": False,
                "recovery_from": None,
            }

    return {
        "profile": profile,
        "futures": _stats(f_trades, f_start, f_eq, f_max_dd, reasons),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=180)
    args = parser.parse_args()

    print(f"Loading {args.days}d 1h candles...")
    btc = fetch_klines("BTCUSDT", "1h", args.days)
    alts = {s: fetch_klines(s, "1h", args.days) for s in DEFAULT_SYMBOLS}

    profiles = ["CURRENT", "HF_CANDLE_SL", "HF_PEAK", "HF_PEAK_RECOVERY"]
    windows = [("FULL", None), ("60d", 60), ("14d", 14)]

    for wlabel, days in windows:
        print(f"\n=== {wlabel} | spread 1.8% / ADX20 / pause_chop ON | same MTF entries ===")
        print(
            f"{'Profile':18s} | {'Tr':>4} {'WR%':>5} {'PF':>5} {'Ret%':>7} {'MaxDD':>7} "
            f"{'AvgW':>7} {'AvgL':>7} | top exits"
        )
        print("-" * 110)
        for profile in profiles:
            if days is None:
                bb, aa = btc, alts
            else:
                n = days * 24 + 215
                bb, aa = btc[-n:], {k: v[-n:] for k, v in alts.items()}
            res = run_futures_exit_profile(bb, aa, profile=profile)
            f = res["futures"]
            top = sorted(f["exit_reasons"].items(), key=lambda x: -x[1])[:3]
            top_s = ", ".join(f"{k}:{v}" for k, v in top) if top else "-"
            print(
                f"{profile:18s} | {f['trades']:4d} {f['win_rate_pct']:5.1f} {f['profit_factor']:5.2f} "
                f"{f['return_pct']:+6.1f}% {f['max_dd_pct']:6.1f}% "
                f"{f['avg_win_usdt']:+6.2f} {f['avg_loss_usdt']:+6.2f} | {top_s}"
            )


if __name__ == "__main__":
    main()
