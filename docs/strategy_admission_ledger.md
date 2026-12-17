# ETF Strategy Admission & 12-Year Stress-Test Ledger

Last updated: `2026-12-17` (verified on `origin/main` `9042d7a` + 50-ETF 12-year clean bundle `2015-01-01..2026-12-14`, 2,902 trading days, 6 bps/side baseline & 20 bps/side stress).

## 1. Strategy Lifecycle Tiering (22 Formal Strategies)

| Tier | Strategy ID | Profile | 12Y CAGR | 12Y Sharpe | 12Y MDD | 2022 Bear | Role / Admission Notes |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| **CORE** | `etf_zero_eq_defensive_parity` | `zero_eq_def_5etf_v1` | +4.78% | **1.45** | -4.88% | **+7.08%** | Highest standalone 12Y PIT Sharpe in repo; 6/6 regimes positive (`SR 0.90–2.76`), 20bps `SR 1.31`, crisis corr `0.14–0.34`, flat `(40..100)x(40..80)` plateau (`SR 1.50–1.59`). |
| **CORE** | `etf_contrarian_fear_greed` | `fear_greed_daily_v1` | +7.57% | 0.96 | -9.69% | +16.3% | Primary orthogonal diversifier (crisis corr `0.08–0.24`); 20bps 8Y `+10.44%`. |
| **CORE** | `etf_lowvol_max_quality` | `lowvol_max_k4_monthly_v1` | +6.10% | 1.06 | -9.95% | -8.5% | Low-turnover (`3.9x/yr`) monthly defensive equity quality sleeve. |
| **CORE** | `etf_multi_sleeve_macd` | `macd_monthly_v1` | +5.39% | 0.93 | -11.58% | +1.8% | Slow cross-asset trend (`0.8x/yr`); positive in 2022 & 20bps 8Y `+6.17%`. |
| **CORE** | `etf_fixed_income_plus` | `fixed_income_static_v1` | +4.98% | 1.17 | -7.64% | -5.9% | Ultra-low-turnover (`0.2x/yr`) defensive ballast. |
| **CORE** | `etf_commodity_cta` | `commodity_cta_5etf_v1` | +3.66% | 0.68 | -9.59% | +0.6% | Inflation/commodity sleeve; positive in 2015–16 (`+6.7%`) and 2022 (`+0.6%`). |
| **SATELLITE** | `etf_cta_donchian` | `cta_dual_speed_v1` | +5.36%* | 1.63* | -3.72%* | +0.2%* | Broad parameter plateau (`SR 1.59–1.66` across 2x window range) & 50-ETF robust (*12Y vectorized diagnostic; 4Y engine `+15.59%`, SR `1.30`). |
| **SATELLITE** | `etf_vol_target_tsmom` | `tsmom_vol85_v1` | +4.79% | 0.61 | -15.01% | -9.0% | Survives 2015–16 (`+0.9%`), weaker in 2022; high overlap with `etf_cta_donchian`. |
| **SATELLITE** | `etf_trend_risk_parity` | `trp_7asset_monthly_v1` | +3.54% | 0.51 | -10.64% | -7.7% | Clean 50-ETF generalization (8Y SR `0.63 -> 0.53`), moderate 2022 drawdown. |
| **WATCH** | `etf_all_weather_es` | `es4_monthly_cap60_v1` | +1.48% | 0.42 | -8.73% | -3.0% | Ultra-conservative ballast; lower return efficiency than `etf_fixed_income_plus`. |
| **WATCH** | `etf_hrp_global` | `hrp_global_10etf_v1` | +0.96% | 0.51 | -5.00% | +0.6% | Very low drawdown (`-5.00%`) and positive in all 6 regimes, but low return. |
| **WATCH** | `etf_qdii_premium_guard` | `qdii_prem_guard_v1` | — | — | — | — | Requires live IOPV/NAV (`4Y +6.10%`, SR `0.60`); fail-closed pre-2023. |
| **WATCH** | `etf_momentum_return` (`v2`) | `analysis_v2_v2` | +2.15% (8Y) | 0.22 (8Y) | -41.88% (8Y) | -30.8% | Strong 4Y burst (`+16.86%`), but fragile to 20bps friction (`-5.65%` at `55x` TO). |
| **WATCH** | `etf_momentum_r2` | `core4_wls_v1` | — | — | — | — | High turnover (`56.6x`) & deep 4Y MDD (`-32.55%`). |
| **WATCH** | `etf_momentum_classic` | `jk2bt_v1` | — | — | — | — | Extreme turnover (`103.5x`) & deep 4Y MDD (`-31.59%`). |
| **MACRO-DEP** | `etf_erp_risk_parity` | `erp_rp_tilt_monthly_v1` | — | — | — | — | Requires `macro_bond_yield` + `index_valuation` (via `fetch_macro_datasets_akshare.py`). |
| **MACRO-DEP** | `etf_macro_rate_timing` | `macro_rate_cn_us10y_v1` | — | — | — | — | Requires `macro_bond_yield` (`cn_10y`, `us_10y`). |
| **INTRADAY-ONLY** | `etf_industry_rotation`, `etf_bbi_broad` | `jk2bt_v1` | — | — | — | — | Frozen unless intraday minute feed is provisioned. |
| **DEPRECATED** | `etf_momentum_rsrs` | `jk2bt_v1` | +1.82% | 0.06 | -58.50% | +48.9% | Uninvestable standalone (`-58.50%` MDD, 2025–26 `-18.2%`). |
| **DEPRECATED** | `etf_epo_lowcorr` | `epo_250d_pure` | +0.22% | 0.03 | -21.30% | -11.9% | Near-zero 12Y return & severe 50-ETF generalization drop (8Y SR `0.47 -> 0.20`). |
| **DEPRECATED** | `etf_premium_discount` | `jk2bt_v1` | — | — | — | — | Superseded by `etf_qdii_premium_guard` (4Y CAGR `-1.72%`, MDD `-37.86%`). |

## 2. COMBO D (`combo_d_all_weather_5_v1`) 12-Year Validation Summary

Composition: `0.25 etf_contrarian_fear_greed` + `0.20 etf_lowvol_max_quality` + `0.20 etf_multi_sleeve_macd` + `0.20 etf_fixed_income_plus` + `0.15 etf_commodity_cta` (monthly rebalanced across strategies).

- **12Y Full Cycle (`2015-01-01..2026-12-14`)**: CAGR **`+5.60%`**, Sharpe **`1.41`**, MDD **`-4.40%`**, Calmar **`1.27`**.
- **All 6 Macro Regimes Positive**: `15–16 +2.4%` | `17–18 +4.6%` | `19–21 +32.7%` | `2022 +1.5%` | `23–24 +19.9%` | `25–26 +11.2%`.
- **Crisis Correlation Resilience**: Pairwise correlations during 2015 crash + 2020.03 + 2022 bear stayed low (`0.08–0.51`; `fear_greed` vs `commodity_cta` `0.08`, `lowvol_max` vs `commodity_cta` `0.38`).
- **1,000-Trial Circular Block Bootstrap (20-day blocks)**: Median MDD `-5.07%`, 95%-tail MDD **`-7.70%`**, 99%-tail MDD `-9.27%`, 5th-percentile Sharpe `0.98`.
## 3. COMBO E (`combo_e_zero_eq_all_weather_4_v1`) 12-Year Pareto Breakthrough Summary

Composition: `0.25 etf_contrarian_fear_greed` + `0.20 etf_lowvol_max_quality` + `0.20 etf_multi_sleeve_macd` + `0.35 etf_zero_eq_defensive_parity` (zero weight re-optimization on equity/trend sleeves; direct structural consolidation of COMBO D's `0.20 fixed_income_plus + 0.15 commodity_cta` into `0.35 zero_eq_defensive_parity`).

- **12Y Full Cycle (`2015-01-01..2026-12-14`, 2,902d PIT engine)**: CAGR **`+5.96%`** (vs COMBO D `+5.84%`), Sharpe **`1.61`** (vs `1.41`, **`+0.20`**), MDD **`-4.09%`** (vs `-4.41%`), Calmar **`1.46`** (vs `1.32`).
- **Walk-Forward Out-of-Sample Split**:
  - Train (`2015–2021`): Sharpe **`1.67`** (vs COMBO D `1.49`).
  - Lockbox OOS (`2022–2026`): CAGR **`+7.30%`** (vs `+6.62%`), Sharpe **`1.61`** (vs `1.36`, **`+0.25`**), MDD **`-4.09%`** (vs `-4.12%`).
- **Three Historical Crises — All Positive**: `2015–16 Crash +0.9%` (COMBO D `-1.7%`) | `2018 Bear +2.2%` (COMBO D `+0.9%`) | `2022 Stock+Bond Bear +5.0%` (COMBO D `+1.4%`).
- **1,000-Trial Circular Block Bootstrap (20-day blocks)**: 95%-tail MDD **`-6.16%`** (vs COMBO D `-7.66%`, **150 bps tighter**), 5th-percentile Sharpe **`1.19`** (vs `0.98`, **`+0.21`**).
