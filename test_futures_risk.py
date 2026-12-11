import os, sys, tempfile, time, json
from datetime import datetime, timezone, timedelta
db = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["SQLITE_DB_PATH"] = db
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, os.getcwd())

import database as D
D.init_db()
import futures_engine as F
F.PAPER_SLIPPAGE_PCT = 0.0
from btc_decline_signal import MARKET_STATE

MARKET_STATE["prices_ts"] = time.time() + 10**9   # fixture prices count as always fresh

q = D.execute_query
NOW = datetime.now(timezone.utc)
iso = lambda dt: dt.isoformat()
fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond: fails.append(name)

# ---- fixtures
def pair(p, vol=1e9, price=100.0, atr=1.2, oi_ratio=1.0):
    q("""INSERT OR REPLACE INTO trading_pairs
         (pair,status,futures_supported,spot_supported,last_price,volume_24h_usd,atr,oi_spot_ratio,updated_at)
         VALUES (?,?,?,?,?,?,?,?,?)""",
      (p, "ACTIVE", 1, 1, price, vol, atr, oi_ratio, iso(NOW)), commit=True)
    MARKET_STATE["live_prices"][p] = price

def regime(p, spread=2.5, adx=30.0, ema9=101.0, ema21=100.0, ema50=98.0, ema200=95.6,
           rsi14=54.0, prev_rsi14=49.0, hi24=102.0, lo24=96.0, atr=1.2,
           prev_low=99.8, prev_high=101.5, last_open=100.2, last_close=101.1, reg="TRENDING"):
    q("""INSERT OR REPLACE INTO market_regimes
         (pair,regime,volatility_state,ema9,ema21,ema50,ema200,ema_spread_pct,
          rsi14,prev_rsi14,adx14,high_24h,low_24h,prev_high,prev_low,prev_close,last_open,last_close,last_candle_ts,updated_at)
         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (p, reg, "LOW", ema9, ema21, ema50, ema200, spread,
       rsi14, prev_rsi14, adx, hi24, lo24, prev_high, prev_low, last_close, last_open, last_close, int(time.time() * 1000), iso(NOW)),
      commit=True)

def zone(p, direction, bottom, top, status="PENDING", ptype="ORDER_BLOCK"):
    q("INSERT INTO liquidity_pools (pair,pool_type,direction,top_price,bottom_price,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
      (p, ptype, direction, top, bottom, status, iso(NOW), iso(NOW)), commit=True)

def bal():
    return q("SELECT futures_balance_usdt b FROM accounts", fetch_one=True)["b"]

q("INSERT OR REPLACE INTO bot_settings (key,value,updated_at) VALUES ('btc_gate_override','1',?)", (iso(NOW),), commit=True)
MARKET_STATE["klines_1h"] = [{"c": 100 + i} for i in range(40)]
MARKET_STATE["buy_pressure_pct"] = 60.0
check("trend is BULLISH in fixture", F.calculate_futures_macro_trend() == "BULLISH")

# ---- 1. check_micro_structure: labels, narrowest-first, updated 1.5%-5.5% stop band
pair("AAA/USDT"); zone("AAA/USDT", "BULLISH", 98.0, 101.0); zone("AAA/USDT", "BULLISH", 90.0, 110.0)
ok, reason, edge = F.check_micro_structure("AAA/USDT", 100.0, "LONG")
check("LONG finds BULLISH zone, picks narrowest (edge 98.0, 2% stop)", ok and edge == 98.0, reason)
pair("BBB/USDT"); zone("BBB/USDT", "BULLISH", 93.0, 101.0)
ok, reason, _ = F.check_micro_structure("BBB/USDT", 100.0, "LONG")
check("7% stop rejected as too wide (>5.5%)", (not ok) and reason == "stop_too_wide", reason)
pair("CCC/USDT"); zone("CCC/USDT", "BULLISH", 99.9, 101.0)
ok, reason, _ = F.check_micro_structure("CCC/USDT", 100.0, "LONG")
check("0.1% stop rejected as too tight", (not ok) and reason == "stop_too_tight", reason)
pair("CCD/USDT"); zone("CCD/USDT", "BULLISH", 99.0, 101.0)
ok, reason, _ = F.check_micro_structure("CCD/USDT", 100.0, "LONG")
check("1.0% stop rejected under raised 1.5% min_stop_pct", (not ok) and reason == "stop_too_tight", reason)
pair("SSS/USDT"); zone("SSS/USDT", "BEARISH", 99.0, 102.0)
ok, reason, edge = F.check_micro_structure("SSS/USDT", 100.0, "SHORT")
check("SHORT finds BEARISH zone, edge = top (102.0, 2% stop)", ok and edge == 102.0, reason)
ok, reason, _ = F.check_micro_structure("SSS/USDT", 100.0, "LONG")
check("LONG does not use BEARISH zone", not ok, reason)
ok, reason, _ = F.check_micro_structure("AAA/USDT", 50.0, "LONG")
check("price far from any zone -> no_zone_at_price", (not ok) and reason == "no_zone_at_price", reason)

# ---- 1b. A clean trend is a trade. A zone improves the stop; it does not veto the setup.
btc_macro = {"direction": "BULLISH", "ema_spread_pct": 2.6, "adx14": 31.0}
# Valid breakout regime at price > 24h high, but NO zone on this pair
pair("NOSMC/USDT", price=103.5, atr=1.2)
regime("NOSMC/USDT", spread=2.8, adx=32.0, ema9=103.0, ema21=101.5, ema50=99.0, ema200=96.3,
       rsi14=60.0, prev_rsi14=55.0, hi24=103.0, lo24=97.0, last_open=102.4, last_close=103.5)
cand_none = F.evaluate_futures_setup(
    "NOSMC/USDT", 103.5, 1.2,
    q("SELECT * FROM market_regimes WHERE pair='NOSMC/USDT'", fetch_one=True),
    btc_macro, oi_spot_ratio=6.0,
)
check("MTF breakout WITHOUT a zone still trades, with the ATR stop",
      cand_none is not None and cand_none["setup_type"] == "BRK"
      and cand_none["structure_stop"] is False and cand_none["smc_confluence"] is False,
      str(cand_none))

zone("NOSMC/USDT", "BULLISH", 101.0, 104.0)
cand_ok = F.evaluate_futures_setup(
    "NOSMC/USDT", 103.5, 1.2,
    q("SELECT * FROM market_regimes WHERE pair='NOSMC/USDT'", fetch_one=True),
    btc_macro, oi_spot_ratio=6.0,
)
check("MTF breakout WITH matching OB/FVG is accepted",
      cand_ok is not None and cand_ok["setup_type"] == "BRK" and cand_ok["smc_confluence"] is True, str(cand_ok))
check("preferred stop is the structure zone edge",
      cand_ok is not None and cand_ok.get("structure_stop") is True and abs(cand_ok["sl"] - 101.0) < 1e-9,
      str(cand_ok and cand_ok.get("sl")))

# ---- 2. account cooldown & 4h pair stop cooldown
q("""INSERT INTO futures_trades (account_id,pair,trade_mode,direction,status,entry_price,margin_usdt,remaining_margin_usdt,notional_usdt,leverage,opened_at)
     VALUES ('Emmanuel_Paper_150','OLD/USDT','PAPER','SHORT','OPEN',1,2,2,20,10,?)""", (iso(NOW - timedelta(hours=9)),), commit=True)
q("""INSERT INTO futures_trades (account_id,pair,trade_mode,direction,status,entry_price,margin_usdt,remaining_margin_usdt,notional_usdt,leverage,opened_at,closed_at,close_type)
     VALUES ('Emmanuel_Paper_150','ENA/USDT','PAPER','SHORT','CLOSED',1,2,0,20,10,?,?,'STRUCTURAL SL (15m Candle Close)')""",
  (iso(NOW - timedelta(seconds=60)), iso(NOW - timedelta(seconds=30))), commit=True)
cd, left = F.is_account_on_futures_cooldown("Emmanuel_Paper_150", "PAPER")
check("account cooldown active even with an old OPEN trade present", cd, f"{left}s left")
cd, left, ct = F.is_pair_on_cooldown("Emmanuel_Paper_150", "ENA/USDT", "PAPER")
check("pair cooldown after structural SL (~4h)", cd and left > 14000, f"{left}s, {ct}")
cd, _, _ = F.is_pair_on_cooldown("Emmanuel_Paper_150", "ZZZ/USDT", "PAPER")
check("pair with no history is free", not cd)
q("DELETE FROM futures_trades", commit=True)

# ---- 3. MTF Macro Chop pause vs Bull Trend Pullback + Powder Keg priority + Spot hold block
q("DELETE FROM trading_pairs", commit=True)
q("DELETE FROM liquidity_pools", commit=True)
q("DELETE FROM market_regimes", commit=True)

# BTC in CHOP (spread=0.4%, ADX=16) -> must sit in cash!
regime("BTC/USDT", spread=0.4, adx=16.0, ema21=100.0, ema50=99.6, ema200=99.2, reg="RANGING")
pair("PB1/USDT", price=101.2, atr=1.2, oi_ratio=1.2)
regime("PB1/USDT", spread=2.4, adx=29.0, ema9=101.5, ema21=100.5, ema50=98.0, ema200=95.7,
       rsi14=53.0, prev_rsi14=48.0, hi24=103.0, lo24=97.0, prev_low=100.0, last_open=100.3, last_close=101.2)
msg_chop = F.run_futures_engine_tick()
check("BTC macro CHOP pauses new futures entries", q("SELECT COUNT(*) c FROM futures_trades", fetch_one=True)["c"] == 0, msg_chop)

# BTC in strong BULL trend (spread=2.6%, ADX=31)
regime("BTC/USDT", spread=2.6, adx=31.0, ema9=104.0, ema21=103.0, ema50=100.0, ema200=97.5, reg="TRENDING")

# Add a higher-scored Powder Keg Breakout coin (BRK1) AND a Spot-held coin (SPOTHELD)
pair("SPOTHELD/USDT", price=103.5, atr=1.3, oi_ratio=8.0)
regime("SPOTHELD/USDT", spread=3.5, adx=38.0, ema9=103.0, ema21=101.5, ema50=99.0, ema200=95.6,
       rsi14=62.0, prev_rsi14=58.0, hi24=103.0, lo24=97.0, last_open=102.5, last_close=103.5)
q("""INSERT INTO spot_trades (account_id,pair,trade_mode,status,entry_price,qty,remaining_qty,notional_usdt,opened_at)
     VALUES ('Emmanuel_Paper_150','SPOTHELD/USDT','PAPER','OPEN',100,0.2,0.2,20,?)""", (iso(NOW),), commit=True)

pair("BRK1/USDT", price=103.5, atr=1.2, oi_ratio=6.0)
regime("BRK1/USDT", spread=2.8, adx=32.0, ema9=103.0, ema21=101.5, ema50=99.0, ema200=96.3,
       rsi14=60.0, prev_rsi14=55.0, hi24=103.0, lo24=97.0, last_open=102.4, last_close=103.5)
zone("BRK1/USDT", "BULLISH", 101.0, 104.0)  # SMC confluence bonus

b0 = bal()
F.run_futures_engine_tick()
t = q("SELECT * FROM futures_trades WHERE status='OPEN'", fetch_one=True)
check("Spot-held coin skipped & top-ranked Powder Keg breakout BRK1 chosen over PB1",
      t is not None and t["pair"] == "BRK1/USDT" and t["direction"] == "LONG", str(t and t["pair"]))
if t:
    # Verify 10x leverage, fee-aware margin, TP1, TP2, hard_sl, and entry fee accounting
    check("leverage is 10x", t["leverage"] == 10 and abs(t["notional_usdt"] - t["margin_usdt"] * 10) < 1e-6, f"lev={t['leverage']}")
    stop_dist = abs(t["entry_price"] - t["current_sl"])
    stop_frac = stop_dist / t["entry_price"]
    rt_fee = 2.0 * (F.FUTURES_CONFIG["fee_pct"] / 100.0)
    risk_amt = max(F.RISK_PER_TRADE_USDT, b0 * (F.RISK_PER_TRADE_PCT / 100.0))
    exp_margin = min(risk_amt / (10 * (stop_frac + rt_fee)), b0 * (F.MAX_MARGIN_PCT_PER_TRADE / 100.0))
    check("fee-aware 1.5% risk margin sizing matches formula", abs(t["margin_usdt"] - exp_margin) < 1e-6, f"{t['margin_usdt']:.4f} vs {exp_margin:.4f}")
    check("tiered TP1 (2.5R) & TP2 (5.0R) & Hard SL (1.6x) stored",
          abs(t["dynamic_tp1"] - (t["entry_price"] + stop_dist * 2.5)) < 1e-6 and
          abs(t["dynamic_tp2"] - (t["entry_price"] + stop_dist * 5.0)) < 1e-6 and
          abs(t["hard_sl"] - (t["entry_price"] - stop_dist * 1.6)) < 1e-6,
          f"tp1={t['dynamic_tp1']:.2f} tp2={t['dynamic_tp2']:.2f} hsl={t['hard_sl']:.2f}")
    entry_fee = t["notional_usdt"] * 0.0005
    check("entry fee booked on the trade (pnl_usdt = -fee)", abs(t["pnl_usdt"] + entry_fee) < 1e-9, f"{t['pnl_usdt']:.4f}")
    check("balance dropped by margin + entry fee", abs((b0 - bal()) - (t["margin_usdt"] + entry_fee)) < 1e-9, f"{b0-bal():.4f}")
    ctx = json.loads(t["entry_context"])
    check("entry_context records MTF + structure metadata (BRK, smc, structure_stop)",
          ctx.get("setup_type") == "BRK" and ctx.get("smc_confluence") is True
          and ctx.get("powder_keg") is True and ctx.get("structure_stop") is True
          and ctx.get("require_market_structure") is False, str(ctx))
    check("structural stop uses zone edge (BRK1 bottom 101.0)",
          abs(float(t["current_sl"]) - 101.0) < 1e-9, f"sl={t['current_sl']}")

# ---- 4. second tick: account cooldown blocks another entry
F.run_futures_engine_tick()
n_open = q("SELECT COUNT(*) c FROM futures_trades WHERE status='OPEN'", fetch_one=True)["c"]
check("no second entry inside the 10-min account cooldown", n_open == 1, f"open={n_open}")

# ---- 5. stop-out on next 15m candle close: balance delta == recorded pnl
orig_bucket_fn = F.current_candle_bucket
F.current_candle_bucket = lambda sec=900: int(t["last_sl_check_bucket"]) + 1
MARKET_STATE["live_prices"]["BRK1/USDT"] = t["current_sl"] - 0.1
F.run_futures_engine_tick()
F.current_candle_bucket = orig_bucket_fn
c = q("SELECT * FROM futures_trades WHERE pair='BRK1/USDT'", fetch_one=True)
check("trade closed at 15m candle-close structural SL", c["status"] == "CLOSED" and "STRUCTURAL SL" in c["close_type"], c["close_type"])
check("balance change == recorded pnl (no double-count)", abs((bal() - b0) - c["pnl_usdt"]) < 1e-9, f"delta={bal()-b0:.4f} pnl={c['pnl_usdt']:.4f}")
MARKET_STATE["live_prices"]["BRK1/USDT"] = 103.5
cd, left, _ = F.is_pair_on_cooldown("Emmanuel_Paper_150", "BRK1/USDT", "PAPER")
check("BRK1 now blocked for ~4h after its stop-out", cd and left > 14000, f"{left}s")

# ---- 6. liquidity filter + skip log
pair("THIN/USDT", vol=1e6)
check("thin pair filtered by volume rule in SQL", q("SELECT COUNT(*) c FROM trading_pairs WHERE volume_24h_usd >= ? AND pair='THIN/USDT'", (F.MIN_VOLUME_24H_USD,), fetch_one=True)["c"] == 0)
F.SKIP_LOG_INTERVAL_SECONDS = 0; F._LAST_SKIP_LOG = 0
F.run_futures_engine_tick()
row = q("SELECT message FROM logs WHERE source='futures_skips' ORDER BY id DESC LIMIT 1", fetch_one=True)
check("skip-reason summary written to logs", row is not None, row["message"] if row else "")

# ---- 7. Probation circuit breaker: 3 losses -> PROBATION (50% risk, max 2), requires 3 consecutive wins to recover!
q("DELETE FROM futures_trades", commit=True)
q("DELETE FROM spot_trades", commit=True)
q("DELETE FROM trading_pairs", commit=True)
q("DELETE FROM liquidity_pools", commit=True)
q("UPDATE accounts SET futures_balance_usdt=150", commit=True)
for k in range(3):
    t_close = NOW - timedelta(hours=5, minutes=30 - k * 5)
    q("""INSERT INTO futures_trades (account_id,pair,trade_mode,direction,status,entry_price,margin_usdt,remaining_margin_usdt,notional_usdt,leverage,pnl_usdt,close_type,opened_at,closed_at)
         VALUES ('Emmanuel_Paper_150',?,'PAPER','LONG','CLOSED',100,3,0,30,10,-1.0,'STRUCTURAL SL',?,?)""",
      (f"L{k}/USDT", iso(t_close - timedelta(minutes=5)), iso(t_close)), commit=True)

st = F.get_futures_bot_state("Emmanuel_Paper_150", "PAPER")
check("probation activates after 3 consecutive losses (50% risk, max 2 slots)",
      st["state"] == "PROBATION" and st["risk_multiplier"] == 0.50 and st["max_positions"] == 2, str(st))

# 1 win is NOT enough to exit probation anymore (needs 3 wins)
q("""INSERT INTO futures_trades (account_id,pair,trade_mode,direction,status,entry_price,margin_usdt,remaining_margin_usdt,notional_usdt,leverage,pnl_usdt,close_type,opened_at,closed_at)
     VALUES ('Emmanuel_Paper_150','WIN1/USDT','PAPER','LONG','CLOSED',100,2,0,20,10,1.5,'ATR TRAILING SL HIT',?,?)""",
  (iso(NOW - timedelta(minutes=45)), iso(NOW - timedelta(minutes=40))), commit=True)
st1 = F.get_futures_bot_state("Emmanuel_Paper_150", "PAPER")
check("1 win stays in PROBATION (needs 3 wins to recover)", st1["state"] == "PROBATION", str(st1))

# 2 more wins (3 total) exit probation back to NORMAL (max 4 slots)
for k in (2, 3):
    q("""INSERT INTO futures_trades (account_id,pair,trade_mode,direction,status,entry_price,margin_usdt,remaining_margin_usdt,notional_usdt,leverage,pnl_usdt,close_type,opened_at,closed_at)
         VALUES ('Emmanuel_Paper_150',?,'PAPER','LONG','CLOSED',100,2,0,20,10,1.5,'ATR TRAILING SL HIT',?,?)""",
      (f"WIN{k}/USDT", iso(NOW - timedelta(minutes=35 - k * 5)), iso(NOW - timedelta(minutes=30 - k * 5))), commit=True)
st3 = F.get_futures_bot_state("Emmanuel_Paper_150", "PAPER")
check("3 consecutive wins exit probation back to NORMAL (max 4 slots)",
      st3["state"] == "NORMAL" and st3["risk_multiplier"] == 1.0 and st3["max_positions"] == 4, str(st3))

# BTC CHOP enters CAUTION (50% risk, max 2 slots)
saved_kl = list(MARKET_STATE["klines_1h"])
MARKET_STATE["klines_1h"] = [{"c": 100.0 + (1.0 if i % 2 == 0 else -1.0)} for i in range(25)]
st_chop = F.get_futures_bot_state("Emmanuel_Paper_150", "PAPER")
check("BTC CHOP triggers CAUTION (50% risk, max 2 slots)", st_chop["state"] == "CAUTION" and st_chop["risk_multiplier"] == 0.5 and st_chop["max_positions"] == 2 and st_chop["market_state"] == "CHOP", str(st_chop))
MARKET_STATE["klines_1h"] = saved_kl

# ---- 8. Atomic exit guard: concurrent force-close prevents double-credit
q("DELETE FROM futures_trades", commit=True)
q("DELETE FROM trading_pairs", commit=True)
q("UPDATE accounts SET futures_balance_usdt=100", commit=True)
q("""INSERT INTO futures_trades (account_id,pair,trade_mode,direction,status,entry_price,margin_usdt,remaining_margin_usdt,notional_usdt,leverage,pnl_usdt,ob_edge_price,current_sl,hard_sl,dynamic_tp1,watermark_price,last_sl_check_bucket,opened_at)
     VALUES ('Emmanuel_Paper_150','RACE/USDT','PAPER','LONG','OPEN',100,2,2,20,10,0,98,98,96.8,104.4,100,1,?)""", (iso(NOW - timedelta(hours=1)),), commit=True)
pair("RACE/USDT", price=95.0)
real_upd = F.execute_update_rowcount
def force_close_first(query, params=()):
    q("UPDATE futures_trades SET status='CLOSED' WHERE pair='RACE/USDT'", commit=True)
    return real_upd(query, params)
F.execute_update_rowcount = force_close_first
b_race = bal()
F.run_futures_engine_tick()
F.execute_update_rowcount = real_upd
check("atomic exit guard: already-closed trade credits $0 (no double-credit)", abs(bal() - b_race) < 1e-9, f"delta={bal()-b_race:.4f}")

print("\nFAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
