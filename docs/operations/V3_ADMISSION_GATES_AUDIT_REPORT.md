# ETF Strategy Admission v3.0 Gate Audit & Core Engine Shortlist

- **Base Commit**: `c247b91` (`yuping322/etf-strategy-admission`)
- **Rule Set**: `config/etf_decision_rules/3.0/rules.yaml` (`etf_decision_rules/3.0`)
- **Macro Bucket SSOT**: `config/instrument_macro_buckets.yaml` (`instrument_macro_buckets/1.0`)

## 1. Instrument Catalog & Late-Listing Proxy Audit

Audited all **50** instruments in `config/instrument_catalog.yaml`:
- **29 / 50** are late-listed (`listing_date > '2015-01-01'`), including key strategy sleeves:
  - `512100.SH` (CSI 1000, listed `2016-11-04`, proxy `000852.SH`) — directly causes the 2015 crash blind spot in `etf_contrarian_fear_greed`.
  - `511260.SH` (10Y Treasury, listed `2017-08-24`, proxy `000012.SH`) & `511090.SH` (30Y Treasury, listed `2023-06-13`, proxy `950175.CSI`).
  - `159985.SZ` / `159980.SZ` / `159981.SZ` (Soybean Meal / Nonferrous / Energy-Chem commodity ETFs, listed `2019-12` to `2020-01`) — pre-2020 backtests silently collapse into CGB + Gold.
- **37 / 50** had `tracking_index: null` in `instrument_catalog.yaml`. All 50 instruments are now mapped to canonical `macro_bucket`, `proxy_index_code`, `duration_years`, and `annual_drag_bps` in `config/instrument_macro_buckets.yaml`.

## 2. COMBO G / H / I Look-Through Concentration Audit

Verified directly from `config/portfolio_policy_combo_{g,h,i}.yaml`:

| Combo | Strategy Weights | `etf_contrarian_fear_greed` | CGB-Eligible Budget | Gold-Eligible Budget | Nasdaq-Eligible Budget | `exempt_defensive_from_concentration_caps` |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **COMBO G** | 35% `etf_zero_eq_defensive_parity`, 25% `etf_contrarian_fear_greed`, 20% `etf_lowvol_max_quality`, 20% `etf_multi_sleeve_macd` | **25.0%** | **100.0%** | **75.0%** | 40.0% | `true` |
| **COMBO H** | 40% `etf_zero_eq_defensive_parity`, 35% `etf_contrarian_fear_greed`, 25% `etf_cta_donchian` | **35.0%** | **100.0%** | **65.0%** | 25.0% | `true` |
| **COMBO I** | 70% `etf_global_offensive_trend`, 30% `etf_contrarian_fear_greed` | **30.0%** | **100.0%** | **70.0%** | **70.0%** | `true` |

Across all 12 active combos (`COMBO A–L`), **COMBO D–K** allocate **100%** of strategy budgets to sleeves eligible to hold CGB, and **8 / 12** combos (`B, C, F, G, H, I, J, K`) share `etf_contrarian_fear_greed`.

## 3. Recommended Core Engine Basket (`core_engine_ids`)

Configured in `config/etf_decision_rules/3.0/rules.yaml` as the reference basket for G2 (Look-Through Overlap) and G3 (Multivariate Residual Sharpe):

1. `etf_zero_eq_defensive_parity` (`zero_eq_def_5etf_v2`) — zero-equity defensive real-asset/bond parity with MA120 bond guard (must still pass G1 pre-2020 commodity proxy splice + G4 low-rate haircut).
2. `etf_cta_donchian` (`cta_dual_speed_liquid_v2`) — broad 13-ETF cross-asset Donchian trend breakout + ATR sizing.
3. `etf_lowvol_max_quality` (`lowvol_max_k4_monthly_v1`) — low-turnover monthly equity low-vol/low-MAX quality rotation.
4. `etf_global_offensive_trend` (`global_off_4etf_ma200_v2`) — global offensive trend sleeve with 8% QDII premium hard gate.

**Quarantine note**: `etf_contrarian_fear_greed` is intentionally excluded from `core_engine_ids` until it passes G1 on a full `000852.SH` → `512100.SH` spliced panel across `crash_2015` (with explicit stop-loss / right-side confirmation).

## 4. Verification Command

```bash
python3 tools/run_v3_gate_diagnostic.py --self-check
pytest tests/unit/test_v3_g1_splice.py tests/unit/test_v3_g2_lookthrough.py \
       tests/unit/test_v3_g3_residual.py tests/unit/test_v3_g4_counterfactual.py \
       tests/unit/test_v3_admission_gates.py
```
