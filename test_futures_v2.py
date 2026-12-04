import os, sys, tempfile, time
from datetime import datetime, timezone, timedelta
os.environ["SQLITE_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "fv2.db"); os.environ["DATABASE_URL"] = ""
os.environ.pop("ALLOW_LIVE_TRADING", None)
sys.path.insert(0, os.getcwd())
import database as D; D.init_db()
import futures_engine as F
from btc_decline_signal import MARKET_STATE as MS
MS["prices_ts"] = time.time() + 10**9
q = D.execute_query
ACCT = "Emmanuel_Paper_150"; NOW = datetime.now(timezone.utc); iso = lambda d: d.isoformat()
fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond: fails.append(name)
cash = lambda: q("SELECT futures_balance_usdt b FROM accounts WHERE account_id=?", (ACCT,), fetch_one=True)["b"]
setv = lambda k, v: q("INSERT INTO bot_settings (key,value,updated_at) VALUES (?,?,?) ON CONFLICT (key) DO UPDATE SET value=excluded.value", (k, v, iso(NOW)), commit=True)

def pair(p, price=100.0, atr=1.2):
    q("INSERT OR REPLACE INTO trading_pairs (pair,status,futures_supported,spot_supported,last_price,volume_24h_usd,atr,updated_at) VALUES (?,?,?,?,?,?,?,?)",
      (p, "ACTIVE", 1, 1, price, 1e9, atr, iso(NOW)), commit=True)
    MS["live_prices"][p] = price

def zone(p, direction="BULLISH", bottom=98.0, top=101.0, status="PENDING", ptype="ORDER_BLOCK"):
    """Market-structure zone required for Futures entries when require_market_structure=True."""
    q("INSERT INTO liquidity_pools (pair,pool_type,direction,top_price,bottom_price,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
      (p, ptype, direction, top, bottom, status, iso(NOW), iso(NOW)), commit=True)

def regime(p, spread=2.5, adx=30.0, ema9=101.0, ema21=100.0, ema50=98.0, ema200=95.6,
           rsi14=60.0, prev_rsi14=55.0, hi24=99.5, lo24=94.0, atr=1.2, reg="TRENDING"):
    q("""INSERT OR REPLACE INTO market_regimes
         (pair,regime,volatility_state,ema9,ema21,ema50,ema200,ema_spread_pct,
          rsi14,prev_rsi14,adx14,high_24h,low_24h,prev_high,prev_low,prev_close,last_open,last_close,last_candle_ts,updated_at)
         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (p, reg, "LOW", ema9, ema21, ema50, ema200, spread,
       rsi14, prev_rsi14, adx, hi24, lo24, 100.0, 98.5, 100.0, 99.0, 100.0, int(time.time() * 1000), iso(NOW)),
      commit=True)

def open_trade(p, direction, entry, margin, rem, banked, tp1_hit, sl, tp1, tp2=0.0, hard_sl=0.0, bucket=100, opened=None, lev=10):
    q("""INSERT INTO futures_trades (account_id,pair,trade_mode,direction,status,entry_price,margin_usdt,remaining_margin_usdt,notional_usdt,leverage,pnl_usdt,tp1_hit,
         ob_edge_price,current_sl,hard_sl,dynamic_tp1,dynamic_tp2,watermark_price,last_sl_check_bucket,opened_at)
         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (ACCT, p, "PAPER", direction, "OPEN", entry, margin, rem, margin * lev, lev, banked, tp1_hit,
       sl, sl, hard_sl, tp1, tp2, entry, bucket, iso(opened or NOW - timedelta(hours=2))), commit=True)
    return q("SELECT MAX(id) i FROM futures_trades", fetch_one=True)["i"]

get = lambda i: q("SELECT * FROM futures_trades WHERE id=?", (i,), fetch_one=True)
setv("btc_gate_override", "1")
MS["klines_1h"] = [{"c": 100 + i} for i in range(40)]
MS["buy_pressure_pct"] = 60.0
regime("BTC/USDT", spread=2.6, adx=31.0, ema9=104.0, ema21=103.0, ema50=100.0, ema200=97.5)
FEE = F.FUTURES_CONFIG["fee_pct"] / 100.0

# ---------------- 1. paper slippage (entry and candle-close exit)
F.PAPER_SLIPPAGE_PCT = 0.05; s = 0.0005
orig_bucket = F.current_candle_bucket
F.current_candle_bucket = lambda sec=900: 500
pair("AAA/USDT", price=100.0, atr=1.2)
regime("AAA/USDT", spread=2.5, adx=30.0, hi24=99.5, lo24=95.0, atr=1.2)
zone("AAA/USDT", "BULLISH", 98.0, 101.0)  # structure gate + structural SL at 98
b0 = cash(); F.run_futures_engine_tick()
t = q("SELECT * FROM futures_trades WHERE status='OPEN'", fetch_one=True)
check("LONG entry fills 0.05% WORSE than the quote (100.05)", t is not None and abs(t["entry_price"] - 100.05) < 1e-9, f"{t and t['entry_price']}")
# Inside same 15m bucket (500): breach of current_sl (but above hard_sl) does NOT stop out!
MS["live_prices"]["AAA/USDT"] = t["current_sl"] - 0.1
F.run_futures_engine_tick()
check("15m candle-close SL survives intra-candle wick inside same bucket", get(t["id"])["status"] == "OPEN")
# Next 15m bucket (501): price still below current_sl -> closes cleanly with slippage!
F.current_candle_bucket = lambda sec=900: 501
F.run_futures_engine_tick()
c = get(t["id"]); exit_px = (t["current_sl"] - 0.1) * (1 - s)
exp_net = t["margin_usdt"] * ((exit_px - 100.05) / 100.05 * t["leverage"]) - t["notional_usdt"] * FEE
exp_total = -t["notional_usdt"] * FEE + exp_net
check("candle-close stop-out exits 0.05% worse than the quote", c["status"] == "CLOSED" and abs(c["exit_price"] - exit_px) < 1e-9, f"{c['exit_price']}")
check("recorded PnL = entry fee + slipped exit - exit fee", abs(c["pnl_usdt"] - exp_total) < 1e-9, f"{c['pnl_usdt']:.5f} vs {exp_total:.5f}")
check("balance change == recorded PnL", abs((cash() - b0) - c["pnl_usdt"]) < 1e-9, f"{cash()-b0:.5f}")
check("pnl_pct = total return on the ORIGINAL margin", abs(c["pnl_pct"] - c["pnl_usdt"] / c["margin_usdt"] * 100) < 1e-9, f"{c['pnl_pct']:.2f}%")
q("DELETE FROM futures_trades", commit=True)

# ---------------- 2. Emergency HARD SL fires IMMEDIATELY intra-candle on flash crash
F.PAPER_SLIPPAGE_PCT = 0.0
F.current_candle_bucket = lambda sec=900: 600
hid_flash = open_trade("AAA/USDT", "LONG", 100.0, 5.0, 5.0, 0.0, 0, sl=97.5, tp1=105.5, tp2=111.0, hard_sl=96.0, bucket=600)
MS["live_prices"]["AAA/USDT"] = 95.8  # flash crash below hard_sl inside SAME bucket 600
F.run_futures_engine_tick()
hf = get(hid_flash)
check("Emergency HARD SL closes immediately intra-candle on flash crash",
      hf["status"] == "CLOSED" and "HARD SL" in hf["close_type"], hf["close_type"])
q("DELETE FROM futures_trades", commit=True)

# ---------------- 3. Tiered TP1 (40% + BE) -> TP2 (25%) -> 2.8x ATR Trailing Runner (35%)
pair("AAA/USDT", price=100.0, atr=1.0)
tid = open_trade("AAA/USDT", "LONG", 100.0, 10.0, 10.0, -0.05, 0, sl=97.5, tp1=105.5, tp2=111.0, hard_sl=96.0, bucket=600)
# Hit TP1
MS["live_prices"]["AAA/USDT"] = 105.6; F.run_futures_engine_tick()
t1 = get(tid)
check("TP1 banks 40% of margin, moves SL to breakeven, leaves 60%",
      t1["tp1_hit"] == 1 and abs(t1["remaining_margin_usdt"] - 6.0) < 1e-9 and abs(t1["current_sl"] - 100.0) < 1e-9,
      f"tp1={t1['tp1_hit']} rem={t1['remaining_margin_usdt']} sl={t1['current_sl']}")
# Hit TP2
MS["live_prices"]["AAA/USDT"] = 111.2; F.run_futures_engine_tick()
t2 = get(tid)
check("TP2 banks 25% of original margin, leaves 35% runner",
      t2["tp1_hit"] == 1 and t2["tp2_hit"] == 1 and abs(t2["remaining_margin_usdt"] - 3.5) < 1e-9,
      f"tp1={t2['tp1_hit']} tp2={t2['tp2_hit']} rem={t2['remaining_margin_usdt']}")
# Push peak to 115.0, then pull back > 2.8x ATR (2.8 -> 112.0) on next 15m candle close
MS["live_prices"]["AAA/USDT"] = 115.0; F.run_futures_engine_tick()
F.current_candle_bucket = lambda sec=900: 601
MS["live_prices"]["AAA/USDT"] = 112.0; F.run_futures_engine_tick()
t3 = get(tid)
check("ATR trailing runner exits cleanly on 2.8x ATR pullback from peak",
      t3["status"] == "CLOSED" and "TRAILING SL HIT" in t3["close_type"] and "2.8x ATR" in t3["close_type"], t3["close_type"])
q("DELETE FROM futures_trades", commit=True)

# ---------------- 4. Time Stop closes stagnant trade after max_hold_hours
ts_id = open_trade("AAA/USDT", "LONG", 100.0, 5.0, 5.0, 0.0, 0, sl=97.0, tp1=106.0, tp2=112.0,
                   hard_sl=95.0, bucket=600, opened=NOW - timedelta(hours=F.MAX_HOLD_HOURS + 2))
MS["live_prices"]["AAA/USDT"] = 100.5
F.run_futures_engine_tick()
ts_row = get(ts_id)
check("Time Stop closes trade held past max_hold_hours", ts_row["status"] == "CLOSED" and "TIME STOP" in ts_row["close_type"], ts_row["close_type"])
q("DELETE FROM futures_trades", commit=True)

# ---------------- 5. macro halt keeps banked profit and trade history
F.PAPER_SLIPPAGE_PCT = 0.05
hid = open_trade("AAA/USDT", "SHORT", 100.0, 4.0, 1.4, 0.50, 2, sl=100.0, tp1=95.0, tp2=90.0, hard_sl=103.0, bucket=600, lev=10)
MS["live_prices"]["AAA/USDT"] = 99.0; b0 = cash()
setv("macro_halt", "1"); F.run_futures_engine_tick(); setv("macro_halt", "0")
h = get(hid); px = 99.0 * (1 + 0.0005)
net = 1.4 * ((100.0 - px) / 100.0 * 10) - (1.4 * 10) * FEE
check("halt closes the runner", h["status"] == "CLOSED" and h["close_type"].startswith("MACRO HALT"), h["close_type"])
check("halt keeps the ORIGINAL margin/notional (history preserved)", h["margin_usdt"] == 4.0 and abs(h["notional_usdt"] - 40.0) < 1e-9)
check("halt PnL = banked TP1+TP2 + runner result", abs(h["pnl_usdt"] - (0.50 + net)) < 1e-9, f"{h['pnl_usdt']:.5f}")
check("halt credits remaining margin + runner result", abs((cash() - b0) - (1.4 + net)) < 1e-9, f"{cash()-b0:.5f}")
q("DELETE FROM futures_trades", commit=True)

# ---------------- 6. mode flags fail safe, LIVE lock
F.PAPER_SLIPPAGE_PCT = 0.0
MS["live_prices"]["AAA/USDT"] = 100.0
setv("paper_trading_enabled", "true"); F.run_futures_engine_tick()
r = q("SELECT trade_mode m FROM futures_trades LIMIT 1", fetch_one=True)
check("stray mode value 'true' trades as PAPER", r is not None and r["m"] == "PAPER")
q("DELETE FROM futures_trades", commit=True)
setv("paper_trading_enabled", "0"); msg = F.run_futures_engine_tick()
check("LIVE without ALLOW_LIVE_TRADING opens nothing", q("SELECT COUNT(*) c FROM futures_trades", fetch_one=True)["c"] == 0 and "locked" in msg, msg[:60])
setv("paper_trading_enabled", "1")

# ---------------- 7. stale prices: no action on old data
sid = open_trade("AAA/USDT", "LONG", 100.0, 2.8, 2.8, 0.0, 0, sl=98.0, tp1=105.0, hard_sl=96.0, bucket=600)
MS["prices_ts"] = 0; MS["live_prices"]["AAA/USDT"] = 90.0
q("UPDATE trading_pairs SET updated_at=?, last_price=100 WHERE pair='AAA/USDT'", (iso(NOW - timedelta(hours=1)),), commit=True)
F.run_futures_engine_tick()
check("stale stream + old DB price: stop NOT evaluated on old data", get(sid)["status"] == "OPEN")
MS["prices_ts"] = time.time() + 10**9; F.run_futures_engine_tick()
check("fresh feed: the stop-out happens", get(sid)["status"] == "CLOSED")
q("DELETE FROM futures_trades", commit=True)

# ---------------- 8. exits no longer overwrite a balance changed elsewhere (dashboard credit)
rid = open_trade("AAA/USDT", "LONG", 100.0, 2.8, 2.8, 0.0, 0, sl=98.0, tp1=105.0, hard_sl=96.0, bucket=600)
b0 = cash(); real = F.execute_query
def sneaky(query, params=(), **kw):
    if query.startswith("UPDATE accounts SET futures_balance_usdt = futures_balance_usdt +") and not getattr(sneaky, "done", False):
        sneaky.done = True; real("UPDATE accounts SET futures_balance_usdt = futures_balance_usdt + 10 WHERE account_id = ?", (ACCT,), commit=True)
    return real(query, params, **kw)
F.execute_query = sneaky; MS["live_prices"]["AAA/USDT"] = 95.0; F.run_futures_engine_tick(); F.execute_query = real
r = get(rid)
check("a concurrent +$10 credit survives the engine's exit (relative update)", abs((cash() - b0) - (10 + 2.8 + (r["pnl_usdt"]))) < 1e-9, f"delta={cash()-b0:.4f}")
F.current_candle_bucket = orig_bucket

print("\nFAILED:", fails if fails else "none"); sys.exit(1 if fails else 0)
