# Round 1–4 PASS Candidate Strategy Bundles & v4 Overlays

This directory stages the 5 self-contained `PASS` strategy bundles discovered across Rounds 1–4 (40 strategies tested on local PIT data) **without modifying any existing formal strategies (`strategies/*`), existing combos (`COMBO A–P`), `config/*`, or `dependency/strategy_registry.lock.yaml`**.

## What Was Added (100% Additive)

### 1. Candidate Strategy Bundles (`strategies_candidates/`)
| Bundle Directory | Discovery ID | Role & Key Characteristics |
|---|---|---|
| `etf_rate_curve_duration_v2/` | `#36` (`#7 v2`) | Rate curve 4-quadrant (level × slope + Shibor3M) biweekly duration rotation across 10Y/5Y/short CGB + MMF; cuts turnover -56% vs `#7 v1` (`20bps` Sharpe `1.30`). |
| `etf_sector_ir_ensemble_vt/` | `#21_no_dedup` | Pure domestic A-share 20-sector multi-horizon IR ensemble (`10/20/60d`) + CSI300 200d gate + vol-targeting; pairs cleanly with `#38` PCA hysteresis damper (`#38b`). |
| `etf_dividend_duration_dumbbell/` | `#26` | Zero-gold A-share dividend + bond duration dumbbell (low-beta defensive sleeve; G4 +250bp bond shock Sharpe `0.95`). |
| `etf_tsmom_ewma_multi_horizon/` | `#27a` / `#27b` | Continuous TSMOM × EWMA multi-horizon trend (`profiles/` includes both zero-US/zero-gold `#27a` and all-asset `<=20%` cap `#27b`). |
| `etf_pure_commodity_futures_vt/` | `#29` (+ `#39a`) | Pure 3 domestic commodity futures ETFs (`159980/159981/159985`) + MMF with vol-targeting and optional `#39a` DXY/USDCNH USD guard profile. |

### 2. Portfolio Overlays & Zero-Leverage Meta-Allocators (`src/etf_strategy_admission/portfolio/overlays_v4.py`)
- **`#38` `apply_pca_absorption_hysteresis_overlay`**: Weekly `K=3` PCA absorption ratio hysteresis damper (`z > 1.5 -> 0.50`, `z < 0.3 -> 1.00`, strict `t-1` causal shift).
- **`#10` `apply_crowding_cap_and_corr_breaker`**: Top-3 factor crowding cap (`<= 0.65`) + realized vol targeting + pairwise correlation circuit breaker.
- **`#24` `apply_pit_qdii_premium_guard`**: Point-in-time (`ann_date`-gated) QDII premium filter (`> 2.0%` skip/reroute to cash or fallback sleeve).
- **`#40B` / `A2` / `B2` / `B4` Meta-Allocators**: Zero-leverage (`sum(w) = 1, w >= 0`, `t-1` causal) capped-HRP, inverse-correlation (`A2`), equal-weight bond-capped (`B2`), and PCA-damped growth (`B4`) allocators.

### 3. Candidate Universe Pools (`strategies_candidates/universe_memberships_candidates.yaml`)
- Holds the 6 candidate universe definitions so existing catalog integrity tests against `config/instrument_catalog.yaml` stay 100% untouched.

### 4. Unit & End-to-End Verification (`tests/unit/test_round1_4_pass_strategies_and_overlays.py`)
- 10 unit/E2E tests covering all 5 candidate bundles (including `#27a/#27b` and `#29/#39a` profiles) and all `overlays_v4.py` overlays/meta-allocators.

## How to Promote a Candidate Bundle Later
1. Move the desired bundle folder from `strategies_candidates/<strategy_id>/` to `strategies/<strategy_id>/`.
2. Add any missing ETF codes (from `universe_memberships_candidates.yaml`) to `config/instrument_catalog.yaml` and merge the universe block into `config/universe_memberships.yaml`.
3. Run the standard admission pipeline (`admit-check` / passport generation) and update `dependency/strategy_registry.lock.yaml` once approved.
