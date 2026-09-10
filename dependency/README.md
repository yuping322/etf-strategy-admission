# analysis_v2 依赖锁

`analysis_v2` 是 ETF 研究和通用计算的上游，不把相邻工作树直接放进正式运行路径。

`analysis_v2.lock.yaml` 当前已记录 clean wheel 的 `version`、`artifact_sha256`、API
contract 和 source commit。部署环境仍必须安装同一 wheel，并通过：

```bash
uv run etf-admission dependency-verify --lock dependency/analysis_v2.lock.yaml
```

该检查对未安装、版本不一致、hash 不一致或 pending lock 全部 fail closed。

策略 bundle 另由 `strategy_registry.lock.yaml` 锁定策略模块、Card/Profile/Data
Requirements hash 和函数入口；已安装 bundle 使用：

```bash
uv run etf-admission registry-verify --installed \
  --lock dependency/strategy_registry.lock.yaml
```

发布目录中的八个 wheel 还由 `strategy_wheels.lock.yaml` 锁定 distribution、version、
strategy id 和 wheel SHA256：

```bash
uv run etf-admission strategy-wheel-verify \
  --wheel-dir /release/etf-strategies \
  --lock dependency/strategy_wheels.lock.yaml
```

JK2BT 源文件的内容证据使用 `jk2bt_strategy_sources.yaml`，需要在源项目所在机器运行
`evidence-verify`；hash 通过不等于规则等价性复核完成。

外部 ETF 数据目录使用 `bundle_manifest.yaml` 锁定每张表的文件 hash、frame hash、行数、
列和日期范围。评估机用 `--require-bundle-manifest` 后，缺 manifest 或表漂移都会阻断。
