import os
from pathlib import Path
from dotenv import load_dotenv
import ccxt

# ==============================================================================
# APEXTICK: INSTITUTIONAL SCALPING & QUANTITATIVE ENGINE
# (Upgraded for 75/25 SMC Sniper Architecture)
# ==============================================================================

# --- ENVIRONMENT SETUP ---
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=BASE_DIR / ".env")

# --- DASHBOARD & SYSTEM CREDENTIALS ---
BOT_NAME = os.getenv("BOT_NAME", "ApexTick")
ADMIN_KEY = os.getenv("ADMIN_KEY", "secret_key_here")

# --- DATABASE CONFIGURATION ---
DATABASE_URL = os.getenv("DATABASE_URL", "")
SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH", str(BASE_DIR / "apextick.db"))

# --- LIVE TRADING CREDENTIALS ---
# (PAPER_TRADING master toggle has been moved to the live SQLite 'bot_settings' table for UI God-Mode control).
BINANCE_API_KEY = os.getenv("BINANCE_API_KEY", "")
BINANCE_SECRET_KEY = os.getenv("BINANCE_SECRET_KEY", "")

# --- ECONOMIC NLP API (For the Macro Kill-Switch) ---
FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY", "") # Will be used by macro_calendar.py

# --- CCXT LIVE BINANCE CLIENT ---
exchange = ccxt.binance({
    "apiKey": BINANCE_API_KEY,
    "secret": BINANCE_SECRET_KEY,
    "enableRateLimit": True,
    "options": {
        "defaultType": "swap",  # Prioritizes LIVE USDT-M Futures market
        "adjustForTimeDifference": True,
        "recvWindow": 10000,
    },
})

# --- SPOT TRADING ENGINE CONFIGURATION (Macro-Gated Bull Breakout + Trailing Runner) ---
SPOT_CONFIG = {
    "capital_cap_usdt": 150.0,       # Base capital limit
    "trade_size_pct": 15.0,          # 15% of available capital per entry (~$22.50 on $150)
    "max_trade_pct": 15.0,           # Hard cap % of available balance (fixes uncapped calm-coin sizing bug)
    "max_trade_usdt": 25.0,          # Hard dollar cap per spot position
    "min_trade_usdt": 12.0,          # Guarantees fractional scale-outs remain valid on Binance
    "max_open_positions": 4,
    "fee_pct": 0.1,

    # Tiered TP1 + Breakeven + ATR Trailing Runner
    "tp1_close_ratio": 0.40,         # Secure 40% at TP1 and move SL to breakeven (+0.3% fee cover)
    "runner_close_ratio": 1.0,       # Market close the remaining 60% on trailing stop
    "risk_reward_multiplier": 2.0,   # Dynamic TP1 = 2.0x ATR stop distance
    "trailing_atr_multiplier": 3.0,  # Runner trails peak by 3.0x 1h ATR
    "trailing_buffer_pct": 3.5,      # Fallback % trail if ATR is unavailable
    "never_close_below_tp": False,   # Active stop-loss and macro bear protection enabled

    # --- Macro-Gated Bull Breakout & Risk Controls (verified across 180d bull+chop+bear) ---
    "use_macro_breakout_strategy": True,
    "min_btc_macro_spread_pct": 1.8, # Require BTC 1h EMA50 > EMA200 by >= 1.8%
    "min_coin_macro_spread_pct": 1.8,# Require Coin 1h EMA50 > EMA200 by >= 1.8%
    "min_adx": 25.0,                 # Require real directional conviction (ADX14 >= 25)
    "macro_bear_exit_enabled": False, # Do not force-close open spot bags when BTC flips bearish (each bag manages its own SL/TP)
    "macro_flip_exit_spread_pct": -0.5, # Threshold used only if macro_bear_exit_enabled is True
    "sl_atr_multiplier": 2.5,        # Structural SL = max(min_stop_pct, 2.5 * 1h ATR)
    "min_stop_pct": 2.5,
    "max_stop_pct": 7.0,
    "hard_sl_multiplier": 1.5,       # Emergency intra-candle wick circuit-breaker (1.5x SL)
    "candle_close_sl_enabled": True, # Evaluate normal SL on 15m candle close to dodge wicks
    "candle_close_sl_seconds": 900,
    "block_if_held_in_futures": True,# Do not stack correlated exposure with open Futures
    "min_tp_pct": 2.0,               # TP is never closer than 2.0%
    "max_tp_pct": 14.0,              # Cap TP1 at 14% for legacy SMC fallback
    "max_drawdown_pct": 7.0,         # Fallback drawdown stop if a legacy row has no current_sl
    "pause_on_btc_ranging": True,    # Sit in USDT during BTC ranging/chop
    "pair_cooldown_after_loss_seconds": 14400,  # After a losing close, do not re-buy that coin for 4h
    "skip_log_interval_seconds": 300,
}

# --- USDT-M FUTURES TRADING ENGINE CONFIGURATION (MTF Trend/Breakout Sniper) ---
FUTURES_CONFIG = {
    "capital_cap_usdt": 150.0,       # Base capital limit
    "leverage": 10,                  # Lowered from 15x -> 10x for wider ATR stops & liquidation safety
    "margin_size_pct": 2.0,          # (legacy) fixed-margin sizing, no longer used for entries
    "min_margin_usdt": 0.4,
    "max_open_positions": 4,
    "fee_pct": 0.05,
    "withdraw_split_pct": 0.70,

    # Tiered Peak TPs (40% TP1 -> Breakeven, 25% TP2, 35% ATR Trailing Runner)
    "tp1_close_ratio": 0.40,         # Secure 40% of margin at TP1 & move SL to breakeven
    "tp2_close_ratio": 0.25,         # Secure another 25% of original margin at TP2
    "runner_close_ratio": 1.0,
    "risk_reward_multiplier": 2.2,   # Pullback TP1 = 2.2R (Breakout TP1 = 2.5R)
    "tp2_risk_reward_multiplier": 4.5, # Pullback TP2 = 4.5R (Breakout TP2 = 5.0R)
    "breakout_tp1_multiplier": 2.5,
    "breakout_tp2_multiplier": 5.0,
    "trailing_atr_multiplier": 2.8,  # Remaining 35% runner trails peak by 2.8x 1h ATR
    "trailing_buffer_pct": 2.5,      # Fallback % trail if ATR is unavailable
    "max_hold_hours": 120,           # 5-day time stop so stalled trades free up slots

    # --- MTF Per-Coin Trend & Breakout Strategy (verified across 180d bull+chop+bear) ---
    "use_mtf_trend_strategy": True,
    "min_btc_macro_spread_pct": 1.8, # Require |(BTC EMA50 - EMA200)/EMA200| >= 1.8%
    "min_coin_macro_spread_pct": 1.8,# Require |(Coin EMA50 - EMA200)/EMA200| >= 1.8%
    "min_adx": 20.0,                 # Futures-only: ADX14 >= 20 (more pullback entries inside real trends; Spot stays at 25)
    "sl_atr_multiplier": 1.8,        # Pullback SL = max(1.5%, 1.8 * 1h ATR)
    "breakout_sl_atr_multiplier": 2.0,# Breakout SL = max(1.8%, 2.0 * 1h ATR)
    "hard_sl_multiplier": 1.6,       # Emergency intra-candle hard SL = 1.6x SL distance
    "candle_close_sl_enabled": True, # 15m candle-close SL avoids wick stop-outs
    "candle_close_sl_seconds": 900,
    "pause_on_btc_chop": True,       # Sit in cash during BTC CHOP instead of bleeding
    "block_if_held_in_spot": True,   # Cross-engine guard: don't double-expose same coin
    "powder_keg_score_bonus": 10.0,  # Priority boost when oi_spot_ratio >= POWDER_KEG min
    "smc_confluence_bonus": 5.0,     # Priority boost when an aligned SMC zone is at price
    # A zone improves the stop when price is sitting in one. It does not block a
    # valid trend: five days of no_trend_structure_setup was the book sitting on +$21.
    "require_market_structure": False,
    "structure_stop_preferred": True,

    # --- Risk Controls ---
    "min_stop_pct": 1.5,             # Raised from 0.5% -> 1.5% to stop intra-candle wick slaughter
    "max_stop_pct": 5.5,             # Wide enough for 1.8x-2.0x 1h ATR on volatile altcoins
    "risk_per_trade_usdt": 1.00,     # Floor dollar risk per trade (1.5% of $150 = $2.25 dynamically)
    "risk_per_trade_pct": 1.5,       # Scales risk cleanly with equity (0 = fixed risk_per_trade_usdt)
    "max_margin_pct_per_trade": 10.0,# Allows 10x leverage with realistic 1.5%-5% stops
    "pair_stop_cooldown_seconds": 14400,  # After a stop-out, wait 4h before re-entering that pair
    "pair_close_cooldown_seconds": 3600,  # After any other close, wait 1h on that pair
    "min_volume_24h_usd": 20_000_000,     # Skip thin coins (BREV/MMT-style gaps)
    "skip_log_interval_seconds": 300,     # One "why entries were skipped" summary per 5 min
    "paper_slippage_pct": 0.02,           # Paper fills are 0.02% worse than the quote (entry and every exit)
    "live_slippage_buffer_pct": 0.04,     # Round-trip slippage buffer used when sizing LIVE trades

    # --- SELF-AWARENESS: probation & regime caution ---
    "probation_loss_streak": 3,           # Consecutive closed losses before entering PROBATION (0 = disabled)
    "probation_risk_multiplier": 0.50,    # Risk multiplier during PROBATION (50% risk; avoids tiny-win trap)
    "probation_max_positions": 2,         # Max simultaneous open futures slots during PROBATION
    "probation_wins_to_recover": 3,       # Require 3 consecutive wins to exit PROBATION (fixes 1-win asymmetry)
    "caution_risk_multiplier": 0.50,      # Risk multiplier during BTC SHOCK
    "caution_max_positions": 2,           # Max simultaneous open futures slots during CAUTION
    "throttle_on_btc_chop": True,         # Enter CAUTION when BTC 1h structure is choppy
    "throttle_on_btc_shock": True,        # Enter CAUTION when BTC 4h move is a shock
}

# --- HYPERFLOW future_legacy CLONE (paper experiment; OFF by default) ---
# See HYPERFLOW_RE.md. No memecoins, no admin/copy. Does not replace MTF engines until enabled.
LEGACY_SCALP_CONFIG = {
    "enabled": True,                     # Paper HyperFlow-style scalp book (separate account)
    "protocol_target": "future_legacy",
    "account_id": "Legacy_Scalp_Paper_150",
    "display_name": "Legacy Scalp ($150)",
    "capital_cap_usdt": 150.0,
    "leverage": 10,
    "margin_mode": "cross",
    "fixed_margin_usdt": 5.0,            # Jimmy-like tiny ticket
    "max_open_positions": 1,             # One idea. Four shorts was the same BTC bet four times.
    "fee_pct": 0.05,
    "paper_slippage_pct": 0.02,
    "prefer_short": False,               # Their bot takes the coin's side. Longs paid on the same exit.
    "loop_seconds": 1,
    "max_hold_seconds": 90,              # HF holds are usually 20–90s, not hours
    "timeout_min_fav_pct": 0.40,         # after max hold, exit if not already clearly green
    # BTC only vetoes. A coin short is blocked when BTC's last 30s is ripping up.
    "btc_block_if_up_pct": 0.15,
    "paper_only": True,                  # Never place LIVE orders from this engine
    "min_volume_24h_usd": 20_000_000,
    "account_entry_cooldown_seconds": 45,
    "pair_cooldown_seconds": 180,
    "pair_stop_ban_count": 2,            # Two candle stops and that coin is benched
    "pair_stop_ban_seconds": 900,        # 15 minutes — a scalp pause, not a swing timeout
    "skip_bases": ["BTC", "ETH", "BNB"],
    # Exits (price %, not leveraged)
    "candle_sl_pct": 0.35,
    "hard_cut_pct": 0.55,                # Past this, the bounce thesis is dead — cut now, no 45s wait
    "peak_levels_pct": [2.3, 2.7, 3.6, 4.0, 5.0, 5.7],
    "peak_pullback_pct": 1.07,
    "sl_recovery_max_seconds": 45,
    "sl_recovery_exit_abs_pct": 0.10,    # back within 0.10% of entry → recovery exit
    "weak_recovery_min_pct": 1.80,
    # Coin 5m/15m pressure, measured on that coin. Their published shorts were
    # 68–98% sell with the 15m blend already down 1.3–3.9%. Longs were the mirror.
    "coin_sell_min_pct": 75.0,
    "coin_buy_min_pct": 75.0,
    "coin_blend_min_pct": 1.0,
    "entry_min_sell_pressure_pct": 70.0,  # unused by the coin entry; kept so old callers don't break
    "entry_max_buy_pressure_pct": 30.0,
    "entry_min_buy_pressure_pct": 70.0,
    "coin_confirm_seconds": 30,          # chase check only: last 30 seconds
    "coin_confirm_min_pct": 0.12,
    "coin_confirm_max_pct": 1.20,        # last 30s already ran this far — don't chase
    "pressure_max_age_seconds": 30,
}

LEGACY_SPOT_SKIM_CONFIG = {
    "enabled": False,                    # Spot skim/bag clone — OFF by default
    "capital_cap_usdt": 150.0,
    "max_open_bags": 8,
    "trade_usdt": 20.0,
    "tp1_pct": 1.20,                     # HyperFlow spot TP1 zone
    "peak_pullback_pct": 0.20,           # lock after peak pullback ≥ 0.20%
    "never_close_below_entry": True,     # bag losers; only skim winners
    "fee_pct": 0.10,
}

# --- MARKET REGIME / CHOP-SHOCK CLASSIFIER ---
REGIME_CONFIG = {
    "bbw_ranging_threshold_pct": 2.5,
    "er_lookback_candles": 12,            # 12h Kaufman Efficiency Ratio window
    "er_chop_threshold": 0.25,            # ER below 0.25 = choppy/directionless whip-saw
    "shock_4h_move_pct": 3.5,             # |4h move| >= 3.5% = sudden shock/impulse regime
    "ohlcv_fetch_limit": 250,             # 250 x 1h bars for exact EMA200, EMA50, ADX14, 24h hi/lo
}

# --- DYNAMIC RISK MANAGEMENT (ATR SIZING) ---
DYNAMIC_RISK_CONFIG = {
    "enabled": True,
    "atr_lookback": 14,              # 14-period True Range for volatility check
    "max_margin_pct": 4.0,           # Max exposure when market is calm/predictable
    "min_margin_pct": 0.5,           # Min exposure when volatility is extremely high
}

# --- THE POWDER KEG DETECTOR (Liquidation Hunter) ---
POWDER_KEG_CONFIG = {
    "enabled": True,
    "min_oi_spot_ratio": 5.0,        # Trigger if Open Interest is 5x larger than Spot Volume
    "liquidation_trap_distance": 1.5 # Wait for price to drop 1.5% to confirm margin calls have started
}

# --- SMART MONEY CONCEPTS (SMC) MAPPING ---
SMC_CONFIG = {
    "enabled": True,
    "lookback_candles": 40,          # Rolling array size for structural mapping
    "min_fvg_pct_gap": 0.2,          # Minimum size required to register a Fair Value Gap
    "ob_mitigation_buffer": 0.1,     # Tolerance % for price hitting an Order Block
    "max_ob_lookback_candles": 10,   # Order Block must be within 10 candles of the impulse
    "zone_max_age_hours": 24,        # Zones older than this expire
    "prune_after_hours": 48,         # Dead zones are deleted after this long
}

# --- MACRO CALENDAR (The NLP Kill-Switch) ---
MACRO_CALENDAR_CONFIG = {
    "enabled": True,
    "flatten_before_minutes": 5,     # Market-sell all positions 5 minutes before high-impact news
    "resume_after_minutes": 15,      # Keep execution engines paused until 15 minutes after news
    # Used when the Finnhub calendar is unavailable (it is a paid endpoint). Format: "YYYY-MM-DD HH:MM|Name" in UTC.
    # You can also set MACRO_MANUAL_EVENTS in .env, separated by semicolons.
    "manual_events": [],
}

# --- BTC MACRO GATE SETTINGS (The 1H Trend Bias) ---
BTC_GATE_CONFIG = {
    "enabled": True,
    "min_buy_pressure_pct": 20.0,
    "max_sell_pressure_pct": 80.0,
    
    # Required by btc_decline_signal.py eval_decline_from_closes()
    "min_bars": 5,           
    "baseline_bars": 24,     
    "tail": 5,               
    "vol_mult": 1.5,         
    "red_look": 5,           
    "red_need": 3,           
    "nuclear_4h": -8.0,      
    "soft_4h": -4.0,         
    "soft_1h": -2.0,         
    
    # Required by btc_decline_signal.py _recalc_pressure()
    "window_ms": 60000       
}

# --- DYNAMIC MARKET SCANNER SETTINGS ---
MARKET_SCANNER_CONFIG = {
    "enabled": True,
    "refresh_interval_minutes": 0.5,     # 30 seconds tick rate
    "min_24h_volume_usdt": 3_000_000,    
    "top_n_coins": 50,                   
    
    # Order-Flow / Volatility Micro-Triggers
    "min_momentum_pct": 1.5,             
    "max_overextended_pct": 25.0,        
    "vwap_tolerance_pct": 100.0,         # Wide for testing, restricted by SMC engine
    "volume_spike_multiplier": 0.0,

    # Tokenized stocks / equity tokens (market hours, gaps, thin books). Add more tickers here.
    "excluded_bases": [
        "SPCXB", "SOXLB", "NVDAB", "QQQB", "INTCB", "KORUB", "MUB", "SNXXB",
        "COINB", "NBISB", "GOOGLB", "SOXSB", "ANTB", "AAPLB", "AMZNB", "MSFTB",
        "TSLAB", "METAB", "PLTRB", "MSTRB", "SPYB", "CRCLB", "HOODB", "AMDB",
        "ORCLB", "NFLXB",
    ],
}
