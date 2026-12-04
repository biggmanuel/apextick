# HyperFlow Reverse-Engineer (Futures + Spot only)

Scope: **no memecoins / live-zone**, **no admin/manual/copy trades**.  
Target stack: **`future_legacy`** (highest lifetime profit + best win rate).

Last updated: 2026-12-04 (WAT).

---

## 1. Protocol pick

| Protocol | Lifetime profit | WR | $/trade | SL bleed |
|---|---:|---:|---:|---:|
| **`future_legacy`** | **`$3814`** | **`90.0%`** | **`$2.10`** | **`-$73`** (tightest) |
| `future_protocol4` | `$3125` | `78.0%` | `$2.07` | `-$216` |
| `future_protocol3` | `$2738` | `81.4%` | `$1.87` | `-$251` |

**Build target = `future_legacy`.**  
Reference accounts: Jimmy jah 1/2, Elvies, Mohamed, Madiba.  
(Legacy avg TP% is also the fattest: ~`2.1%` price vs ~`0.8–1.4%` on other protocols.)

Spot is a **separate** skim/bag book (servers `protocol_2` / `protocol_3` / `main`), still in scope.

---

## 2. Futures — proven mechanics (pure bot only)

### Positioning
- Market: USDT-M perpetual  
- Margin: **cross**  
- Leverage: **10x–11x** (legacy often 10–11)  
- Ticket size: small margin (~`$3–$6` typical on Jimmy; keep risk tiny)  
- Bias: **SHORT-heavy** in current tape  
- Hold: usually **`20–90s`** (scalp), not hours  

### Exit state machine (shared family; legacy runs it best)

```
ENTER
  ├─ favorable move grows
  │    └─ arm PEAK ladder → trail / step TP  → PEAK_N_TP
  ├─ early adverse on candle rule
  │    └─ CANDLE_SL (tiny loss or flat)
  └─ deeper adverse
       └─ SL_RECOVERY wait for bounce → near BE / small loss
            or WEAK_RECOVERY (small green take)
```

### Inferred constants (best effort from public tape)

| Knob | Inferred value | Confidence | Notes |
|---|---|---|---|
| **PEAK_1 arm / exit zone** | **`~+2.2%–2.3%` price** | High | median PEAK_1 `move_pct` |
| **PEAK_2** | **`~+2.6%–2.7%`** | High | |
| **PEAK_3** | **`~+3.6%`** | High | |
| **PEAK_4+** | **`~+4.0% / +5.7%`…** | Medium | fewer samples |
| **Peak pullback** | **`~1.0%–1.1%` from peak** | Medium | 1m bars too coarse; one clean PEAK_4 path showed **`1.12%`**; UI/signals also mention spot pullback **`≥0.20%`** (spot only) |
| **CANDLE_SL distance** | **`~0.05%–0.50%` price** (rarely to `~1.4%`) | Medium | lifetime avg SL **`-0.06%`**; flash losses under ~4% leveraged |
| **CANDLE_SL timeframe** | **Sub-minute loop (tick / 1s–15s), not 15m** | Medium | durations often **`3–60s`**; not aligned to 15m closes |
| **SL_RECOVERY timer** | **`~25–45s` typical hold** | Medium | then exit near flat |
| **WEAK_RECOVERY** | Take **`~+1.8%–2.0%`** after stress | Medium | small green salvage |
| **Fees in UI** | Often `total_fees: 0` | — | treat exchange fees ourselves |

### Expectancy shape (why tiny-R works)
- Avg TP ~`+1.2%` to `+2.1%` price (legacy higher)  
- Avg SL ~`-0.06%` price  
- WR ~`90%` legacy lifetime → **one win covers many stops**

### Entry (still partially unknown — brainstorm baseline)
Public signals expose **buy/sell pressure** on **5m/15m**, BTC context, and “alt SHORT — perps only.”  
**Working entry hypothesis for v1 (to validate on 1m tape):**
1. Prefer **SHORT** when BTC short-term pressure is sell-dominant / down  
2. Alt shows short burst alignment (red pressure / lower highs on 1m)  
3. Enter market with tiny margin; manage exits immediately  
4. Skip if already in chop with no pressure edge  

We will refine entries by matching legacy bot fills to 1m/5m pressure once the exit engine is paper-live.

---

## 3. Spot — proven mechanics (no admin)

- **Never realize a loser** (bag through drawdown)  
- Skim winners around **`+0.8%–1.2%`** (recent p50 ~`+0.83%`)  
- Signal text: **peak lock with pullback ≥ `0.20%`**, TP1 zone **`+1.2%`**  
- Hold: minutes → hours (recent closed p50 ~**4.4h**); bags can last much longer  
- Dip-buy bias historically (entries often below higher-TF mean)  

---

## 4. Explicitly out of scope
- Memecoins / pretrend live-zone / copy-master  
- `ADMIN_COPY_*`, `ADMIN_MANUAL_*`, `MANUAL_CLOSE_EXCHANGE`  
- Using those fills in backtests or training  

---

## 5. Build plan (paper first)

1. **`legacy_scalp` Futures paper engine** — exits first (CANDLE_SL + PEAK ladder + SL_RECOVERY)  
2. **Simple pressure SHORT entries** — iterate with fill forensics  
3. **Spot skim engine** — +1.2% / 0.20% pullback lock; no forced loser exits  
4. **Side-by-side** with current MTF bot (flag), do not replace until paper expectancy looks HF-like  
5. **5m/1m backtest** before any live unlock  

### v1 config draft (Futures legacy clone)

```text
leverage: 10
margin_mode: cross
margin_usdt: 5.0          # fixed tiny ticket (Jimmy-like)
candle_sl_pct: 0.35       # price %
peak_levels_pct: [2.3, 2.7, 3.6, 4.0, 5.0, 5.7]
peak_pullback_pct: 1.07
sl_recovery_max_seconds: 45
sl_recovery_exit_pct: 0.10  # exit if back within 0.10% of entry
weak_recovery_min_pct: 1.80
loop_seconds: 1             # manage like a scalp
```

---

## 6. Open questions (still hunting)
1. Exact entry formula (pressure thresholds, filters, coin universe)  
2. Exact candle interval / OHLC rule for `CANDLE_SL`  
3. Whether PEAK levels are fixed % or ATR-scaled  
4. Per-account sizing curve inside legacy  
5. Spot bag hard rules (max bags, max DD, re-entry)  
