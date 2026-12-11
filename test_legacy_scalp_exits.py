"""Unit tests for HyperFlow legacy-style exit decisions."""
from legacy_scalp_exits import decide_exit, favorable_move_pct, update_watermark

ok = failed = 0

def check(name, cond, detail=""):
    global ok, failed
    if cond:
        ok += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL {name} {detail}")

# Favorable move math
check("short fav positive when price drops", abs(favorable_move_pct("SHORT", 100, 98) - 2.0) < 1e-9)
check("long fav positive when price rises", abs(favorable_move_pct("LONG", 100, 103) - 3.0) < 1e-9)

# Watermark
check("short watermark tracks lows", update_watermark("SHORT", 100, 99) == 99)
check("long watermark tracks highs", update_watermark("LONG", 100, 101) == 101)

# Peak trail: short entry 100, watermark 97.7 (+2.3%), price rebounds to 98.8 (pullback 1.1% from peak)
# peak fav = 2.3, fav at 98.8 = 1.2, pullback = 1.1 >= 1.07 → PEAK_1
reason, px = decide_exit(
    direction="SHORT", entry=100.0, price=98.8, watermark=97.7,
    seconds_open=40, recovery_started_at=None, now_ts=1000.0,
)
check("PEAK_1 on 1.1% pullback from 2.3% peak", reason == "PEAK_1_TP_REACHED", reason)

# Tight candle SL flash on very early adverse
reason, _ = decide_exit(
    direction="SHORT", entry=100.0, price=100.40, watermark=100.0,
    seconds_open=5, recovery_started_at=None, now_ts=1000.0,
)
check("early adverse -> CANDLE_SL flash", reason == "CANDLE_SL_REACHED", reason)

# Recovery path: adverse after 20s does not instantly SL; after 45s does
reason, _ = decide_exit(
    direction="SHORT", entry=100.0, price=100.40, watermark=100.0,
    seconds_open=20, recovery_started_at=None, now_ts=1000.0,
)
check("0.40% adverse stays inside the bounce band", reason is None, reason)

reason, _ = decide_exit(
    direction="SHORT", entry=100.0, price=100.80, watermark=100.0,
    seconds_open=20, recovery_started_at=None, now_ts=1000.0,
)
check("0.80% blow-through cuts immediately", reason == "CANDLE_SL_REACHED", reason)

reason, _ = decide_exit(
    direction="SHORT", entry=100.0, price=100.40, watermark=100.0,
    seconds_open=50, recovery_started_at=950.0, now_ts=1000.0,
)
check("recovery timeout -> CANDLE_SL", reason == "CANDLE_SL_REACHED", reason)

reason, _ = decide_exit(
    direction="SHORT", entry=100.0, price=100.05, watermark=100.0,
    seconds_open=40, recovery_started_at=970.0, now_ts=1000.0,
)
check("bounce near entry -> SL_RECOVERY", reason == "SL_RECOVERY_EXIT", reason)

print(f"\n{ok} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
