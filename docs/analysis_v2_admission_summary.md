# `analysis_v2` ETF Strategy Admission & Native Validation Summary (`v2.6.2`)

## 1. Scope & Audit Verdict

All 16 ETF strategy classes in `yuping322/analysis_v2` (strictly excluding pure-stock and ETF-to-stock hybrids) were audited for Point-in-Time (PIT) integrity, lookahead bias, data-feed liveness, execution friction, and redundancy against the 25 existing strategies on `etf-strategy-admission` (`50574d1`).

### Admitted into `etf-strategy-admission` (Registry: 25 → 28 strategies, `PASS`)

| Item | Strategy ID / Profile | Role & Notes | Extra Data Dependency |
| :--- | :--- | :--- | :--- |
| New Strategy 1 | `etf_lowvol_trend_beta` (`lowvol_trend_exfi_v1`, `lowvol_trend_v1`) | Inverse-volatility weighted trend rotation over deduplicated `analysis_v2_lowvol_beta_pool` (23 cataloged ETFs). `lowvol_trend_exfi_v1` strips fixed-income ETFs for pure risk-asset alpha. | None (ETF daily only) |
| New Strategy 2 | `etf_dual_ma_gated` (`dual_ma_bond_park_v1`) | CSI 300 dual-MA gate (`close > MA60 & MA20 > MA60`) + momentum rotation with `511010.SH` defensive bond parking. | `index_market_daily` (`000300.SH`) |
| New Strategy 3 | `etf_usd_trend_gated` (`usd_trend_gated_v1`) | USD/CNY 20D trend regime gate + momentum rotation with defensive parking. | `macro_fx_usdcny` |
| New `v2` Profile 1 | `etf_momentum_rsrs` (`dampened_rsrs_v2`) | Repairs `Strat03_RSRS_Timing` `iloc[0:n]` start-of-history bug; vectorized NumPy sliding OLS (`sliding_window_view`). | `index_market_daily` |
| New `v2` Profile 2 | `etf_epo_lowcorr` (`r2_monthly_v2`) | Monthly R²-weighted EPO variant (preserves existing `v1` profiles untouched). | None (ETF daily only) |

### Rejected / Disqualified from Admission

- **`Strat01_ETF_Premium`**: Duplicate of `etf_qdii_premium_guard`; PIT backtest negative (`-5.96%` to `-10.72%`).
- **`ETFKalmanRotationStrategy`**: Original RTS smoother has severe lookahead; causal Kalman degrades to `2.62%` CAGR / `-63.37%` MDD.
- **`ETFMomentumGatedStrategy`, `D4North`, `ETFTimingCompositeStrategy`, `ETFD4NorthCompositeStrategy`**: Northbound daily net inflow feed permanently discontinued on `2024-08-19`; composite classes also had `_top_n` runtime bug.
- **`ETFRotationRSRSStrategy`**: Unnormalized RSRS scaling bug.
- **`D1Donchian` (`3.78%`), `D5LargeSmall` (`4.26%`), `D7Pe` (Lockbox `-5.87%`)**: Failed admission performance/stability gates.

---

## 2. Engineering & Data Pipeline Additions

1. **End-to-End `macro_fx_usdcny` Pipeline**:
   - `scripts/fetch_macro_datasets_akshare.py`: Added `fetch_macro_fx_usdcny` with dual-source failover (**AkShare SAFE/CFETS central parity `currency_boc_safe` primary** → **FRED `DEXCHUS` CSV automatic failover**), per-100-USD normalization, `[4.0, 12.0]` sanity bounds, and conservative PIT `known_at = T+1 08:00:00+08:00`.
   - Wired `macro_fx_usdcny` across `config/data_catalog.yaml`, `data/bundle.py` (`OPTIONAL_TABLES`), `data/contracts.py` (`PLATFORM_OPTIONAL_DATASETS`), `data/parquet_provider.py`, `portfolio/backtest.py`, `daily_paper.py` (`_catalog_specs`), and `scripts/update_tencent_etf_bundle.py` (`CARRY_FORWARD_OPTIONAL_TABLES`).
2. **Vectorized `dampened_rsrs_v2` OLS**:
   - Replaced the daily 600-step Python OLS loop in `strategies/etf_momentum_rsrs/etf_momentum_rsrs.py` with `np.lib.stride_tricks.sliding_window_view`, reducing full 9-year native backtest runtime from >10 minutes to <1 minute with mathematically identical outputs.
3. **Routine Combo Configs (`COMBO J` & `COMBO K`)**:
   - Named `combo_j` and `combo_k` to avoid any collision with `COMBO A–G` on `50574d1` or `COMBO H/I` in `v2.5.3`.
   - Added `config/portfolio_policy_combo_j.yaml`, `config/daily_paper_combo_j.yaml`, `config/portfolio_policy_combo_k.yaml`, `config/daily_paper_combo_k.yaml`, and registered both policy schemas in `tools/release_integrity.py`.

---

## 3. Native `run_portfolio_backtest` Results (`2018-01-01` ~ `2026-12-17`)

Executed on 50 catalog ETFs + 6 indexes + live AkShare macro datasets (`macro_bond_yield`, `index_valuation`, `macro_fx_usdcny`) under `raw_with_adj_factor`, `lot_size=100`, `min_trade_notional=10000`, `participation_rate=0.02`, and T+1 settlement.

| Portfolio / Strategy | Full CAGR | Sharpe | MaxDD | Calmar | 2022 | Lockbox CAGR (SR) | Max Underwater | Prob >3y UW | 3Y Win Rate | Worst 3Y |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `COMBO F` (Baseline All-Weather 5) | 7.09% | 1.638 | -4.93% | 1.44 | +1.86% | 6.75% (1.411) | 0.83y | 0.0% | 100.0% | +12.73% |
| `COMBO G` (Baseline Zero-EQ 4) | 6.50% | 1.445 | -6.58% | 0.99 | +4.25% | 6.76% (1.492) | 1.91y | 0.0% | 100.0% | +7.72% |
| `solo_lowvol_exfi` (`lowvol_trend_exfi_v1`) | 11.85% | 1.007 | -21.21% | 0.56 | -1.32% | 14.63% (1.097) | 3.27y | 1.1% | 98.8% | -2.75% |
| `solo_rsrs_v2` (`dampened_rsrs_v2`) | 9.13% | 0.603 | -32.32% | 0.28 | +4.85% | 15.91% (0.752) | 3.60y | 1.3% | 98.5% | -3.89% |
| `solo_dual_ma` (`dual_ma_bond_park_v1`) | 5.97% | 0.420 | -35.82% | 0.17 | -5.08% | 2.29% (0.213) | 5.39y | 16.1% | 99.5% | -1.62% |
| `solo_usd_gated` (`usd_trend_gated_v1`) | 2.15% | 0.208 | -33.94% | 0.06 | +5.04% | 3.06% (0.245) | 7.70y | 49.9% | 78.7% | -12.39% |
| **`COMBO J`** (`G 70% + lowvol_exfi 30%`) | **8.22%** | **1.386** | **-7.60%** | **1.08** | **+1.46%** | **9.15% (1.483)** | 2.52y | **0.0%** | **100.0%** | **+4.28%** |
| **`COMBO K`** (`G 55% + exfi 20% + gates 25%`) | **9.15%** | **1.274** | **-12.94%** | 0.71 | **+2.46%** | **8.66% (1.041)** | **1.63y** | **0.0%** | **100.0%** | **+10.89%** |

- **Entry-Timing Risk Takeaway**: Single-strategy equity rotation faces 3–7y underwater risk if entered near a peak, whereas combining low-correlation satellites (`0.16–0.41` daily correlation to `COMBO G`) with the defensive base in **COMBO J** and **COMBO K** reduces `>3y` underwater probability to **0.0%** and lifts 3-year rolling win rate to **100.0%**.

---

## 4. Local Verification & Rollout Checklist

```bash
# 1. Verify registry lock & unit tests
PYTHONPATH=src python3 -m etf_strategy_admission.cli registry-verify --lock dependency/strategy_registry.lock.yaml
PYTHONPATH=src pytest -q

# 2. Refresh macro datasets (adds macro_fx_usdcny.parquet and rebuilds bundle manifest)
PYTHONPATH=src python3 scripts/fetch_macro_datasets_akshare.py \
  --output-dir <LOCAL_PIT_BUNDLE> \
  --start-date 20170101 \
  --rebuild-manifest

# 3. Local daily-paper smoke test for COMBO J (zero extra macro deps) and COMBO K
PYTHONPATH=src python3 -m etf_strategy_admission.cli daily-paper-run \
  --config config/daily_paper_combo_j.yaml \
  --parquet-root <LOCAL_PIT_BUNDLE>

PYTHONPATH=src python3 -m etf_strategy_admission.cli daily-paper-run \
  --config config/daily_paper_combo_k.yaml \
  --parquet-root <LOCAL_PIT_BUNDLE>
```

Once verified locally across several sessions, copy `.github/workflows/paper-combo-g-*.yml` to schedule `combo_j` / `combo_k` with non-overlapping cron minutes.
