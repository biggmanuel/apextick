"""Paper soak tests for the HyperFlow-style legacy scalp engine."""
import os, sys, tempfile, time, json
from datetime import datetime, timezone

db = os.path.join(tempfile.mkdtemp(), "legacy.db")
os.environ["SQLITE_DB_PATH"] = db
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, os.getcwd())

import database as D
D.init_db()
import config as C
C.LEGACY_SCALP_CONFIG["enabled"] = True
C.LEGACY_SCALP_CONFIG["paper_only"] = True
C.LEGACY_SCALP_CONFIG["prefer_short"] = True
C.LEGACY_SCALP_CONFIG["account_entry_cooldown_seconds"] = 0
C.LEGACY_SCALP_CONFIG["pair_cooldown_seconds"] = 0
C.LEGACY_SCALP_CONFIG["paper_slippage_pct"] = 0.0

import legacy_scalp_engine as L
from btc_decline_signal import MARKET_STATE

def _falling(_pair):
    px = 100.0
    rows = []
    for i in range(20):
        o = px
        c = px * 0.997
        rows.append([i, o, o, c, c, 1000.0])
        px = c
    return rows

def _flat(_pair):
    return [[i, 100.0, 100.0, 100.0, 100.0, 1000.0] for i in range(20)]

L.set_kline_fetcher(_flat)

MARKET_STATE["prices_ts"] = time.time() + 10**9
MARKET_STATE["pressure_ts"] = time.time()
MARKET_STATE["buy_pressure_pct"] = 22.0
MARKET_STATE["sell_pressure_pct"] = 78.0

q = D.execute_query
NOW = datetime.now(timezone.utc).isoformat()
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        fails.append(name)

ACCT = L.ACCT_ID
acct = q("SELECT * FROM accounts WHERE account_id = ?", (ACCT,), fetch_one=True)
check("legacy scalp account seeded", acct is not None and float(acct["futures_balance_usdt"]) == 150.0, str(acct))

# Seed a liquid alt
def seed_move(pair, start, end, seconds=40):
    """A scalp window: price `seconds` ago, and the price now."""
    now = time.time()
    L.note_tape(pair, start, now - seconds)
    L.note_tape(pair, end, now)

q("""INSERT OR REPLACE INTO trading_pairs
     (pair,status,futures_supported,spot_supported,last_price,volume_24h_usd,atr,updated_at)
     VALUES ('SOL/USDT','ACTIVE',1,1,100.0,1e9,1.0,?)""", (NOW,), commit=True)
MARKET_STATE["live_prices"]["SOL/USDT"] = 100.0
MARKET_STATE["live_prices"]["BTC/USDT"] = 100.0

q("INSERT OR REPLACE INTO bot_settings (key,value,updated_at) VALUES ('paper_trading_enabled','1',?)", (NOW,), commit=True)
q("INSERT OR REPLACE INTO bot_settings (key,value,updated_at) VALUES ('macro_halt','0',?)", (NOW,), commit=True)

seed_move("BTC/USDT", 100.0, 100.0)
msg_flat = L.run_legacy_scalp_tick()
n_flat = q("SELECT COUNT(*) c FROM futures_trades WHERE account_id = ? AND status='OPEN'", (ACCT,), fetch_one=True)["c"]
check("flat coin is not shorted just because BTC sell tape is heavy", n_flat == 0 and "no_coin_pressure" in str(msg_flat), msg_flat)

# SOL's own 15m candles are red and already down. BTC is flat. Last 30s is a small dip, not a chase.
L.set_kline_fetcher(_falling)
seed_move("BTC/USDT", 100.0, 100.0)
seed_move("SOL/USDT", 100.15, 100.0)
msg = L.run_legacy_scalp_tick()
t = q("SELECT * FROM futures_trades WHERE account_id = ? AND status = 'OPEN'", (ACCT,), fetch_one=True)
check("scalp SHORT opens when the coin's own 15m pressure is heavy", t is not None and t["direction"] == "SHORT" and t["pair"] == "SOL/USDT", f"{msg} {t}")
if t:
    ctx = json.loads(t["entry_context"])
    check("entry_context tagged engine=legacy_scalp", ctx.get("engine") == "legacy_scalp", str(ctx))
    check("entry records the coin's 15m blend", float(ctx.get("blend15") or 0) <= -1.0, str(ctx))
    check("tiny ~$5 margin ticket", abs(float(t["margin_usdt"]) - 5.0) < 1e-9, str(t["margin_usdt"]))

# Favorable move then pullback → PEAK exit
MARKET_STATE["live_prices"]["SOL/USDT"] = 97.5  # +2.5% fav for short
L.run_legacy_scalp_tick()
t2 = q("SELECT * FROM futures_trades WHERE id = ?", (t["id"],), fetch_one=True)
check("watermark tracks short peak", float(t2["watermark_price"]) <= 97.5 + 1e-9, str(t2["watermark_price"]))

MARKET_STATE["live_prices"]["SOL/USDT"] = 98.7  # pullback ~1.2% from 97.5 peak vs entry 100
L.run_legacy_scalp_tick()
closed = q("SELECT * FROM futures_trades WHERE id = ?", (t["id"],), fetch_one=True)
check("PEAK trail closes the scalp", closed["status"] == "CLOSED" and str(closed["close_type"]).startswith("PEAK_"), closed["close_type"])
check("peak exit is profitable", float(closed["pnl_usdt"]) > 0, str(closed["pnl_usdt"]))

# Early adverse candle SL on a dedicated pair (demote SOL so XRP is chosen)
q("DELETE FROM futures_trades WHERE account_id = ? AND status = 'OPEN'", (ACCT,), commit=True)
q("UPDATE trading_pairs SET volume_24h_usd = 1e6 WHERE pair = 'SOL/USDT'", commit=True)
MARKET_STATE["buy_pressure_pct"] = 22.0
MARKET_STATE["sell_pressure_pct"] = 78.0
q("""INSERT OR REPLACE INTO trading_pairs
     (pair,status,futures_supported,spot_supported,last_price,volume_24h_usd,atr,updated_at)
     VALUES ('XRP/USDT','ACTIVE',1,1,0.50,5e9,0.01,?)""", (NOW,), commit=True)
MARKET_STATE["live_prices"]["XRP/USDT"] = 0.50
seed_move("XRP/USDT", 0.5015, 0.50)
L.run_legacy_scalp_tick()
t3 = q("SELECT * FROM futures_trades WHERE account_id = ? AND pair='XRP/USDT' AND status='OPEN'", (ACCT,), fetch_one=True)
check("second scalp opens on XRP", t3 is not None, str(t3))
if t3:
    q("UPDATE futures_trades SET opened_at = ? WHERE id = ?", (datetime.now(timezone.utc).isoformat(), t3["id"]), commit=True)
    MARKET_STATE["live_prices"]["XRP/USDT"] = 0.502  # +0.4% adverse on short > 0.35%
    L.run_legacy_scalp_tick()
    c3 = q("SELECT * FROM futures_trades WHERE id = ?", (t3["id"],), fetch_one=True)
    check("early adverse hits CANDLE_SL", c3["status"] == "CLOSED" and "CANDLE_SL" in str(c3["close_type"]), c3["close_type"])

# MTF engine must ignore legacy account
import futures_engine as F
F.PAPER_SLIPPAGE_PCT = 0.0
from btc_decline_signal import MARKET_STATE as MS
MS["prices_ts"] = time.time() + 10**9
MS["klines_1h"] = [{"c": 100 + i} for i in range(40)]
MS["buy_pressure_pct"] = 60.0
q("INSERT OR REPLACE INTO bot_settings (key,value,updated_at) VALUES ('btc_gate_override','1',?)", (NOW,), commit=True)
before = q("SELECT COUNT(*) c FROM futures_trades WHERE account_id = ?", (ACCT,), fetch_one=True)["c"]
F.run_futures_engine_tick()
after = q("SELECT COUNT(*) c FROM futures_trades WHERE account_id = ?", (ACCT,), fetch_one=True)["c"]
check("MTF futures engine does not open on legacy account", before == after, f"{before}->{after}")

# Scalper clock: BTC ticking up over the last half-minute blocks the short,
# even if the 1h candle is irrelevant and the alt has started down.
q("DELETE FROM futures_trades WHERE account_id = ? AND status = 'OPEN'", (ACCT,), commit=True)
L.clear_tape()
MARKET_STATE["sell_pressure_pct"] = 78.0
MARKET_STATE["buy_pressure_pct"] = 22.0
MARKET_STATE["pressure_ts"] = time.time()
seed_move("BTC/USDT", 100.0, 100.25)
MARKET_STATE["live_prices"]["BTC/USDT"] = 100.25
seed_move("SOL/USDT", 100.30, 100.0)
MARKET_STATE["live_prices"]["SOL/USDT"] = 100.0
q("UPDATE trading_pairs SET volume_24h_usd = 1e9 WHERE pair = 'SOL/USDT'", commit=True)
msg_block = L.run_legacy_scalp_tick()
n_open = q("SELECT COUNT(*) c FROM futures_trades WHERE account_id = ? AND status='OPEN'", (ACCT,), fetch_one=True)["c"]
check("BTC ticking up blocks the scalp short", n_open == 0 and "btc_against" in str(msg_block), msg_block)

# A move that already ran past 1.2% is chased, not taken.
L.clear_tape()
q("UPDATE trading_pairs SET volume_24h_usd = 1e6 WHERE pair = 'XRP/USDT'", commit=True)
q("UPDATE trading_pairs SET volume_24h_usd = 1e9 WHERE pair = 'SOL/USDT'", commit=True)
seed_move("BTC/USDT", 100.0, 99.95)
MARKET_STATE["live_prices"]["BTC/USDT"] = 99.95
seed_move("SOL/USDT", 102.0, 100.0)
MARKET_STATE["live_prices"]["SOL/USDT"] = 100.0
msg_chase = L.run_legacy_scalp_tick()
n_chase = q("SELECT COUNT(*) c FROM futures_trades WHERE account_id = ? AND status='OPEN'", (ACCT,), fetch_one=True)["c"]
check("a coin that already dumped is not chased", n_chase == 0 and "chasing" in str(msg_chase), msg_chase)

# Both sides. A coin whose own 15m candles are green opens a long when shorts are not forced.
def _rising(_pair):
    px = 100.0
    rows = []
    for i in range(20):
        o = px
        c = px * 1.003
        rows.append([i, o, max(o, c), min(o, c), c, 1000.0])
        px = c
    return rows

q("DELETE FROM futures_trades WHERE account_id = ? AND status = 'OPEN'", (ACCT,), commit=True)
L.clear_tape()
C.LEGACY_SCALP_CONFIG["prefer_short"] = False
L.set_kline_fetcher(_rising)
seed_move("BTC/USDT", 100.0, 100.0)
MARKET_STATE["live_prices"]["BTC/USDT"] = 100.0
seed_move("SOL/USDT", 100.0, 100.15)
MARKET_STATE["live_prices"]["SOL/USDT"] = 100.15
msg_long = L.run_legacy_scalp_tick()
t_long = q("SELECT * FROM futures_trades WHERE account_id = ? AND status='OPEN'", (ACCT,), fetch_one=True)
check("coin buy pressure opens a LONG", t_long is not None and t_long["direction"] == "LONG", f"{msg_long} {t_long}")

print("\nFAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
