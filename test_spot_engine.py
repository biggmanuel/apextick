import os, sys, tempfile, time
from datetime import datetime, timezone, timedelta
os.environ["SQLITE_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "spot.db"); os.environ["DATABASE_URL"] = ""
os.environ.pop("ALLOW_LIVE_TRADING", None)
sys.path.insert(0, os.getcwd())
import database as D; D.init_db()
import spot_engine as S
from btc_decline_signal import MARKET_STATE as MS
MS["prices_ts"] = time.time() + 10**9          # fixture prices count as fresh
q = D.execute_query
ACCT = "Emmanuel_Paper_150"
NOW = datetime.now(timezone.utc); iso = lambda d: d.isoformat()
fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond: fails.append(name)
cash = lambda: q("SELECT spot_balance_usdt b FROM accounts WHERE account_id=?", (ACCT,), fetch_one=True)["b"]
setv = lambda k, v: q("INSERT INTO bot_settings (key,value,updated_at) VALUES (?,?,?) ON CONFLICT (key) DO UPDATE SET value=excluded.value", (k, v, iso(NOW)), commit=True)

def pair(p, price=100.0, atr=1.5):
    q("INSERT OR REPLACE INTO trading_pairs (pair,status,spot_supported,futures_supported,last_price,volume_24h_usd,atr,updated_at) VALUES (?,?,?,?,?,?,?,?)",
      (p, "ACTIVE", 1, 1, price, 1e9, atr, iso(NOW)), commit=True)
    MS["live_prices"][p] = price

def regime(p, spread=2.5, adx=30.0, ema9=101.0, ema21=100.5, ema50=98.0, ema200=95.6,
           rsi14=60.0, hi24=99.5, lo24=94.0, atr=1.5, reg="TRENDING"):
    q("""INSERT OR REPLACE INTO market_regimes
         (pair,regime,volatility_state,ema9,ema21,ema50,ema200,ema_spread_pct,
          rsi14,prev_rsi14,adx14,high_24h,low_24h,prev_high,prev_low,prev_close,last_open,last_close,last_candle_ts,updated_at)
         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (p, reg, "LOW", ema9, ema21, ema50, ema200, spread,
       rsi14, 55.0, adx, hi24, lo24, 99.5, 97.5, 100.0, 99.0, 100.0, int(time.time() * 1000), iso(NOW)),
      commit=True)

def zone(p, bottom, top, direction="BULLISH", status="PENDING"):
    q("INSERT INTO liquidity_pools (pair,pool_type,direction,top_price,bottom_price,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
      (p, "ORDER_BLOCK", direction, top, bottom, status, iso(NOW), iso(NOW)), commit=True)

def old_open(p, entry=100.0, qty=0.20, tp=108.0, sl=93.0, hard_sl=89.5, tp1_hit=0, bucket=100, mode="PAPER", opened=None):
    q("""INSERT INTO spot_trades (account_id,pair,trade_mode,status,entry_price,qty,remaining_qty,notional_usdt,tp1_hit,current_sl,hard_sl,dynamic_tp1,watermark_price,last_sl_check_bucket,opened_at)
         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (ACCT, p, mode, "OPEN", entry, qty, qty, entry * qty, tp1_hit, sl, hard_sl, tp, entry, bucket, iso(opened or (NOW - timedelta(hours=2)))), commit=True)
    return q("SELECT MAX(id) i FROM spot_trades", fetch_one=True)["i"]

setv("btc_gate_override", "1")
orig_bucket = S.current_candle_bucket
S.current_candle_bucket = lambda sec=900: 500

# ---------------- 1. Dynamic spot sizing cap & fee reservation (fixes TRX $69.66 / negative cash bug!)
sz_calm = S.get_dynamic_spot_margin(150.0, atr=0.1, current_price=100.0)
check("ultra-calm coin (NATR 0.1%) capped at 15% ($22.50), NEVER swallows $69.66", abs(sz_calm - 22.50) < 1e-6, f"{sz_calm:.4f}")
sz_tight = S.get_dynamic_spot_margin(12.5, atr=1.0, current_price=100.0)
check("tight balance ($12.50) reserves entry fee so balance can NEVER go negative", sz_tight > 0 and sz_tight * (1 + S.SPOT_CONFIG["fee_pct"] / 100.0) <= 12.5 + 1e-9, f"{sz_tight:.4f}")
check("balance below min_trade+fee returns 0.0 (never overdraws)", S.get_dynamic_spot_margin(11.9, atr=1.0, current_price=100.0) == 0.0)

# ---------------- 2. zones: narrowest first (preserved helper)
pair("SPT/USDT"); zone("SPT/USDT", 99.9, 101.0); zone("SPT/USDT", 90.0, 110.0)
ok, reason, edge = S.check_smc_accumulation_zone("SPT/USDT", 100.0)
check("picks the narrowest zone containing price (edge 99.9)", ok and edge == 99.9, reason)
ok, reason, _ = S.check_smc_accumulation_zone("SPT/USDT", 50.0)
check("no zone at price -> skip code", (not ok) and reason == "no_zone_at_price")

# ---------------- 3. Macro-Gated Bull Breakout: blocked in neutral/bear BTC, blocked if held in Futures, enters in Bull BTC!
regime("BTC/USDT", spread=0.3, adx=15.0, ema21=100.0, ema50=99.7, ema200=99.4, reg="RANGING")
regime("SPT/USDT", spread=2.8, adx=32.0, hi24=99.5, lo24=94.0, atr=1.5)
S.run_spot_scalper_tick()
check("neutral/chop BTC blocks new spot entries", q("SELECT COUNT(*) c FROM spot_trades", fetch_one=True)["c"] == 0)

# Flip BTC to BULL macro
regime("BTC/USDT", spread=2.5, adx=30.0, ema21=103.0, ema50=100.0, ema200=97.5, reg="TRENDING")
# Put SPT/USDT in open futures -> must be skipped!
q("""INSERT INTO futures_trades (account_id,pair,trade_mode,direction,status,entry_price,margin_usdt,remaining_margin_usdt,notional_usdt,leverage,opened_at)
     VALUES ('Emmanuel_Paper_150','SPT/USDT','PAPER','LONG','OPEN',100,3,3,30,10,?)""", (iso(NOW),), commit=True)
S.run_spot_scalper_tick()
check("pair already open in Futures is blocked in Spot (no double-betting)", q("SELECT COUNT(*) c FROM spot_trades", fetch_one=True)["c"] == 0)
q("DELETE FROM futures_trades", commit=True)

# Now SPT/USDT enters cleanly via Macro Bull Breakout
b0 = cash(); S.run_spot_scalper_tick()
t = q("SELECT * FROM spot_trades WHERE status='OPEN'", fetch_one=True)
check("Macro-Gated Bull Breakout opens SPT/USDT", t is not None and t["pair"] == "SPT/USDT", str(t and t["pair"]))
exp_cost = S.get_dynamic_spot_margin(b0, 1.5, 100.0)
check("cost capped at 15% ($22.50)", abs(t["notional_usdt"] - exp_cost) < 1e-6, f"{t['notional_usdt']:.4f}")
check("entry fee booked on trade and deducted from cash cleanly",
      abs(t["profit_usdt"] + exp_cost * 0.001) < 1e-9 and abs((b0 - cash()) - (exp_cost * 1.001)) < 1e-9)
check("ATR SL (2.5x=3.75%) and Hard SL (1.5x) and TP1 (2.0R) stored",
      abs(t["current_sl"] - 96.25) < 1e-6 and abs(t["hard_sl"] - (100.0 - 3.75 * 1.5)) < 1e-6 and abs(t["dynamic_tp1"] - 107.5) < 1e-6,
      f"sl={t['current_sl']:.2f} hsl={t['hard_sl']:.2f} tp1={t['dynamic_tp1']:.2f}")

# Account cooldown blocks second entry
pair("EEE/USDT", price=100.0, atr=1.5); regime("EEE/USDT", spread=3.0, adx=35.0, hi24=99.0, lo24=94.0, atr=1.5)
S.run_spot_scalper_tick()
check("3-minute account cooldown blocks a second entry", q("SELECT COUNT(*) c FROM spot_trades WHERE status='OPEN'", fetch_one=True)["c"] == 1)

# ---------------- 4. Tiered TP1 (40% lock + BE at +0.3%) -> 3.0x ATR Trailing Runner!
MS["live_prices"]["SPT/USDT"] = 107.6
S.run_spot_scalper_tick()
t1 = q("SELECT * FROM spot_trades WHERE id=?", (t["id"],), fetch_one=True)
check("TP1 sells 40%, keeps 60% runner open, moves SL to breakeven (+0.3%)",
      t1["status"] == "OPEN" and t1["tp1_hit"] == 1 and abs(t1["remaining_qty"] - t["qty"] * 0.60) < 1e-9 and abs(t1["current_sl"] - 100.3) < 1e-9,
      f"status={t1['status']} tp1={t1['tp1_hit']} rem={t1['remaining_qty']:.5f} sl={t1['current_sl']:.2f}")

# Push peak to 114.0, then retrace > 3.0x ATR (4.5 -> 109.2) on next 15m candle close
MS["live_prices"]["SPT/USDT"] = 114.0; S.run_spot_scalper_tick()
S.current_candle_bucket = lambda sec=900: 501
MS["live_prices"]["SPT/USDT"] = 109.2; S.run_spot_scalper_tick()
c = q("SELECT * FROM spot_trades WHERE id=?", (t["id"],), fetch_one=True)
check("3.0x ATR trailing runner closes cleanly at profit", c["status"] == "CLOSED" and c["profit_usdt"] > 1.5, f"pnl={c['profit_usdt']:.4f}")
check("balance change == recorded profit (fee counted once)", abs((cash() - b0) - c["profit_usdt"]) < 1e-9, f"delta={cash()-b0:.5f} profit={c['profit_usdt']:.5f}")

# ---------------- 5. 15m Candle-Close SL survives wick, closes on next bucket; Hard SL closes immediately!
q("DELETE FROM spot_trades", commit=True)
pair("WICK/USDT", price=95.0, atr=1.5)
S.current_candle_bucket = lambda sec=900: 700
wid = old_open("WICK/USDT", entry=100.0, qty=0.20, tp=108.0, sl=96.0, hard_sl=93.0, bucket=700, opened=NOW)
S.run_spot_scalper_tick()
check("Spot 15m candle-close SL survives intra-candle wick inside same bucket", q("SELECT status s FROM spot_trades WHERE id=?", (wid,), fetch_one=True)["s"] == "OPEN")
S.current_candle_bucket = lambda sec=900: 701
S.run_spot_scalper_tick()
w_closed = q("SELECT * FROM spot_trades WHERE id=?", (wid,), fetch_one=True)
check("Spot 15m candle-close SL closes on next bucket", w_closed["status"] == "CLOSED" and w_closed["profit_usdt"] < 0)
check("losing close blocks a re-buy of that coin for hours", S.is_pair_on_loss_cooldown(ACCT, "WICK/USDT", "PAPER"))
check("a winning close does not", not S.is_pair_on_loss_cooldown(ACCT, "SPT/USDT", "PAPER"))

# Flash crash below hard_sl closes IMMEDIATELY inside same bucket
pair("FLASH/USDT", price=92.5, atr=1.5)
b1 = cash()
fid = old_open("FLASH/USDT", entry=100.0, qty=0.20, tp=108.0, sl=96.0, hard_sl=93.0, bucket=701, opened=NOW)
S.run_spot_scalper_tick()
fc = q("SELECT * FROM spot_trades WHERE id=?", (fid,), fetch_one=True)
check("Spot HARD SL closes immediately intra-candle on flash crash", fc["status"] == "CLOSED")
check("HARD SL credits proceeds minus fee", abs((cash() - b1) - (0.20 * 92.5 * (1 - 0.001))) < 1e-9)
q("DELETE FROM spot_trades", commit=True)

# ---------------- 6. BTC Macro Bear-Flip Exit is disabled by default (bags manage own SL/TP), opt-in via flag
pair("BEAR/USDT", price=99.0, atr=1.5)
bid = old_open("BEAR/USDT", entry=100.0, qty=0.20, tp=108.0, sl=95.0, hard_sl=92.0, bucket=701, opened=NOW)
regime("BTC/USDT", spread=-1.2, adx=28.0, ema21=96.0, ema50=98.0, ema200=99.2, reg="TRENDING")
S.run_spot_scalper_tick()
check("BTC macro bear-flip does NOT force-close open Spot bag when macro_bear_exit_enabled is False",
      q("SELECT status s FROM spot_trades WHERE id=?", (bid,), fetch_one=True)["s"] == "OPEN")
S.MACRO_BEAR_EXIT_ENABLED = True
S.run_spot_scalper_tick()
S.MACRO_BEAR_EXIT_ENABLED = False
check("BTC macro bear-flip closes open Spot bag only when macro_bear_exit_enabled is True",
      q("SELECT status s FROM spot_trades WHERE id=?", (bid,), fetch_one=True)["s"] == "CLOSED" and
      q("SELECT COUNT(*) c FROM logs WHERE message LIKE '%MACRO BEAR EXIT%'", fetch_one=True)["c"] >= 1)
# Restore BTC bull macro
regime("BTC/USDT", spread=2.5, adx=30.0, ema21=103.0, ema50=100.0, ema200=97.5, reg="TRENDING")
q("DELETE FROM spot_trades", commit=True)

# ---------------- 7. Macro halt flattens open bags
pair("DIP/USDT", price=98.0, atr=1.5)
did = old_open("DIP/USDT", entry=100.0, qty=0.20, tp=108.0, sl=95.0, hard_sl=92.0, bucket=701)
setv("macro_halt", "1"); S.run_spot_scalper_tick(); setv("macro_halt", "0")
check("macro halt flattens open bags", q("SELECT status s FROM spot_trades WHERE id=?", (did,), fetch_one=True)["s"] == "CLOSED")
q("DELETE FROM spot_trades", commit=True)

# ---------------- 8. Stale prices: do nothing
did = old_open("DIP/USDT", entry=100.0, qty=0.20, tp=108.0, sl=95.0, hard_sl=92.0, bucket=701)
MS["prices_ts"] = 0
q("UPDATE trading_pairs SET updated_at=?, last_price=100 WHERE pair='DIP/USDT'", (iso(NOW - timedelta(hours=1)),), commit=True)
MS["live_prices"]["DIP/USDT"] = 80.0
S.run_spot_scalper_tick()
check("stale feed + old DB price: no action taken", q("SELECT status s FROM spot_trades WHERE id=?", (did,), fetch_one=True)["s"] == "OPEN")
MS["prices_ts"] = time.time() + 10**9; S.run_spot_scalper_tick()
check("fresh feed: the -20% bag is stopped", q("SELECT status s FROM spot_trades WHERE id=?", (did,), fetch_one=True)["s"] == "CLOSED")
q("DELETE FROM spot_trades", commit=True)

# ---------------- 9. Mode flags fail safe + live lock
q("DELETE FROM trading_pairs", commit=True)
pair("MODE/USDT", price=100.0, atr=1.5); regime("MODE/USDT", spread=2.8, adx=32.0, hi24=99.0, lo24=94.0, atr=1.5)
setv("paper_trading_enabled", "true"); S.run_spot_scalper_tick()
_row = q("SELECT trade_mode m FROM spot_trades LIMIT 1", fetch_one=True)
check("stray mode value 'true' trades as PAPER", _row is not None and _row["m"] == "PAPER")
q("DELETE FROM spot_trades", commit=True)
setv("paper_trading_enabled", "0")
msg = S.run_spot_scalper_tick()
check("LIVE mode without ALLOW_LIVE_TRADING opens nothing", q("SELECT COUNT(*) c FROM spot_trades", fetch_one=True)["c"] == 0 and "locked" in msg, msg[:60])
setv("paper_trading_enabled", "1")

# ---------------- 10. Skip summary
S.SKIP_LOG_INTERVAL_SECONDS = 0; S._LAST_SKIP_LOG = 0
q("DELETE FROM spot_trades", commit=True); S.run_spot_scalper_tick()
check("skip summary line written", q("SELECT COUNT(*) c FROM logs WHERE source='spot_skips'", fetch_one=True)["c"] >= 1)

# ---------------- 11. Atomic exit guard prevents double-credit
q("DELETE FROM spot_trades", commit=True)
q("DELETE FROM trading_pairs", commit=True)
pair("SRACE/USDT", 85.0)
rid = old_open("SRACE/USDT", entry=100.0, qty=0.18, tp=108.0, sl=95.0, hard_sl=92.0, bucket=701)
real_upd = S.execute_update_rowcount
def force_close_spot_first(query, params=()):
    q("UPDATE spot_trades SET status='CLOSED' WHERE id=?", (rid,), commit=True)
    return real_upd(query, params)
S.execute_update_rowcount = force_close_spot_first
b_race = cash()
S.run_spot_scalper_tick()
S.execute_update_rowcount = real_upd
check("spot atomic exit guard: already-closed trade credits $0", abs(cash() - b_race) < 1e-9, f"delta={cash()-b_race:.4f}")

# ---------------- 12. pause_on_btc_ranging flag
q("DELETE FROM spot_trades", commit=True)
q("DELETE FROM trading_pairs", commit=True)
setv("btc_gate_override", "0")
regime("BTC/USDT", spread=2.5, adx=30.0, ema21=103.0, ema50=100.0, ema200=97.5, reg="RANGING")
MS["klines_1h"] = [{"t": int(time.time() * 1000) - (59 - i) * 3600_000, "o": 100.0, "h": 100.1, "l": 99.9, "c": 100.0, "v": 1000.0} for i in range(60)]
MS["pressure_ts"] = time.time(); MS["buy_pressure_pct"] = 55.0; MS["sell_pressure_pct"] = 45.0
pair("RNG/USDT", 100.0, atr=1.5); regime("RNG/USDT", spread=2.8, adx=32.0, hi24=99.0, lo24=94.0, atr=1.5)
S.PAUSE_ON_BTC_RANGING = True
msg_rng = S.run_spot_scalper_tick()
check("pause_on_btc_ranging=True blocks entry in RANGING", "RANGING" in msg_rng and q("SELECT COUNT(*) c FROM spot_trades", fetch_one=True)["c"] == 0, msg_rng)
S.PAUSE_ON_BTC_RANGING = False
S.run_spot_scalper_tick()
check("pause_on_btc_ranging=False allows entry in RANGING", q("SELECT COUNT(*) c FROM spot_trades WHERE pair='RNG/USDT'", fetch_one=True)["c"] == 1)
S.current_candle_bucket = orig_bucket

print("\nFAILED:", fails if fails else "none"); sys.exit(1 if fails else 0)
