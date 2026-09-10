# ETF Strategy Admission 发布就绪审计

更新时间：2026-07-31

## 已验证

| 项目 | 证据 | 结果 |
|---|---|---|
| Core 单元/集成契约 | `uv run pytest -q` | 90 tests: 89 passed, 1 skipped |
| 静态质量 | `uv run ruff check .`, `uv run mypy src`, `uv lock --check` | PASS |
| Source 文件完整性 | `var/evidence/jk2bt_source_integrity_20260731/evidence_report.json` | 6/6 PASS |
| 策略 registry lock | `registry-verify` | 8/8 PASS |
| 策略 wheels | `strategy-wheel-verify` | 8/8 PASS |
| 外部 ETF bundle | `var/evidence/etf_real_tencent_20260731_full_v4_bundle/bundle_manifest.yaml` | 6/6 tables PASS（含完整 NAV、tracking benchmark、regime；NAV source v2） |
| analysis_v2 精确 wheel | `var/evidence/analysis_v2_exact_wheel_20260801/analysis_v2-2.0.1-py3-none-any.whl` | SHA256 与 lock 完全一致；`dependency-verify` PASS |
| source 等价性 | `var/evidence/analysis_v2_momentum_tencent_exact_card_v2_v29_20260801.json` | PASS / candidate；precision、recall、Jaccard=1 |
| installed-registry 真实链路 | `analysis_v2_momentum_return_tencent_exact_installed_v30_20260801` | COMPLETE；精确 analysis_v2 wheel、registry/strategy wheels 验证通过 |
| 最新真实 admission | `analysis_v2_momentum_return_tencent_exact_installed_v30_20260801` | COMPLETE；data PASS，regime/tracking/NAV review PASS，Decision Watch/Experimental |

## 尚不能宣称发布/准入通过

逐项 artifact、验收命令和责任边界见
[EXTERNAL_GATES_20260731.md](EXTERNAL_GATES_20260731.md)。

1. Tencent bundle 尚未完成数据源许可、PIT 和质量人工签字。
2. source 等价性报告虽然自动指标 PASS，但仍是 `candidate`，缺人工复核。
3. IOPV（当前只有 NAV）、lockbox、trial census 和七类 JK2BT 的真实行为等价性证据尚未齐备；最新 Decision 仍保留 source equivalence、lockbox 和 trial-census soft-gate 缺口。

以下项目是准入硬门槛，不可由收益、容量或已有 fixture 结果覆盖。补齐后应使用
新的 immutable run id 重新评估，不修改既有 run。
