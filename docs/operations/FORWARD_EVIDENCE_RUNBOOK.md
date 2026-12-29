# ETF 组合前瞻工具运行手册

2026-12-29 · 独立研究工具。范围见[实施方案](../plans/ETF_FORWARD_EVIDENCE_PLAN.md)及 [ADR-023](../decisions/ADR-023-forward-evidence.md)。

## 先读结果

首轮本地验收目录为 `var/forward-evidence/20261229/`，属于本地忽略项。原账本、历史标签与定时任务没有修改。

| 路径 | 内容与解释 |
| --- | --- |
| `audit/coverage_summary.md` | A–R 和个人盘结算及互斥首因 |
| `audit/coverage.csv` 和 `coverage.parquet` | 按计划日分段，按次一开市日计收益。检查两笔任务、时效、资金、摘要及全链状态。第一天按已知首份计划登记，无法证明更早期间的完整性 |
| `audit/member_gaps.csv` | N/P 四套参数材料的定位和状态。MISSING 表示指定目录缺少可核验的封包，不能据此断言外部没有历史研究 |
| `audit/personal_baselines.csv` | 仅提供个人根目录时输出。按冻结引用的状态文件摘要查找历史运行并核对原始判决，发现 90 份 v2 冻结对应 v1/DataBlocked |
| `compare/bundles.csv` | M/N/O/P 同日快照差异。同名 bundle 有不同内容，比较命令非零退出是预期 |
| `review/board.md` | 三个计划日、两个已结算日。N 与 P 模拟损益相差约 664 元，移除豆粕单项归因后剩余约 −59 元。同期演练不足以证明策略优劣 |
| `review/pair.csv`、`review/engineering_difference.csv` | 每日配对标志及工程损益差。未通过资格时，两本账的差额不进入前瞻表现 |
| `recovered-review/` | 故意漏掉 12 月 25 日并恢复的另一份工程演练。仅用于故障验证 |
| `shadow/`、`gap/` | 独立归档，含每日数据、分账状态、来源文件、指纹及尝试记录。不能跨目录合并天数 |

## 准备和复现

从项目根目录运行，使用独立 Python 3.12 环境，macOS 或 Linux。审计和复评只需核心依赖。演练需要两个锁定的 Git 安装包与可读取的策略仓库。安装自行选择独立环境，避免替换已有运行环境。

```bash
export UV_PROJECT_ENVIRONMENT="$PWD/var/forward-dev-env"
uv sync --frozen --group dev --python 3.12
export PATH="$UV_PROJECT_ENVIRONMENT/bin:$PATH"
export PYTHONPATH=src:.
export PYTHONDONTWRITEBYTECODE=1
LAB_SHA="$(python -c 'import yaml; print(yaml.safe_load(open("dependency/etf_strategy_lab.lock.yaml",encoding="utf-8"))["commit_sha"])')"
uv pip install --python "$UV_PROJECT_ENVIRONMENT/bin/python" --no-deps \
  "git+https://github.com/yuping322/etf-strategy-lab.git@${LAB_SHA}" -r requirements-qdata.txt
etf-admission registry-verify --installed --lock dependency/strategy_registry.lock.yaml
```

`--repo` 指向含固定状态提交的完整 Git 仓库或裸库。浅克隆没有对应提交时需要先获取相应分支历史。审计使用 [books.yaml](../../config/forward/books.yaml) 中的不可变提交，日历与代码版本应随复评归档。要审计另一截点，请制作独立注册表，用 `--registry` 指向该文件。命令不会自动抓取远端最新账。

```bash
STORE="$PWD"
OUT="$(mktemp -d)"
python -m tools.forward audit --repo "$STORE" --out "$OUT/audit" \
  --personal "$HOME/.etf-strategy-admission/personal-state-v4"
python -m tools.forward rehearse --repo "$STORE" --archive "$OUT/shadow"
python -m tools.forward rehearse --repo "$STORE" --archive "$OUT/shadow"
python -m tools.forward verify --archive "$OUT/shadow"
python -m tools.forward review --archive "$OUT/shadow" --out "$OUT/review"
```

没有个人账时省略 `--personal`。相同输入重试只追加尝试记录。上例两次重放后仍应有 3 个归档日。每次审计和复评使用新输出目录。手动 [forward-rehearsal](../../.github/workflows/forward-rehearsal.yml) 仅在 GitHub Actions 临时目录重放固定历史，无写入仓库权限，无定时触发。

## 自动积累工程记录

独立 [forward-daily](../../.github/workflows/forward-daily.yml) 在 main 上运行，计划时间为上海周一至周五 22:53 和次日 07:37。只读 N 账本分支的 bundles，以最近收盘的 XSHG 交易日为准。两本新账共用同一份快照，定时任务不接收登记材料，无法转换成正式样本。它不调用线上调度、写回分支或发送原有通知。

- 在 Actions 的 ETF independent N-P observation 中查看摘要。下载 `np-review` 查看每日明细、复评和归因，保留 30 天。首次没有结算时没有归因数据。任务失败时查看失败步骤和最后成功的归档。没有启动的任务需要独立巡检。
- `np-state-v1` 按文件摘要去重，每次成功滚动保留 7 天。首个成功任务从空账开始，此后恢复同一仓库、同一工作流的 main 最新成功归档。若上次归档失效、数据迟到、发布变化或校验失败，停止发布。不能用手工上传的空包重置历史。
- 在全新工作目录将该归档解压至 `var/transfer/`，执行 `python -m tools.forward.daily restore`，再对 `var/observation` 执行 verify 和 review。保留独立备份及对应版本环境，尤其在长假、暂停或换版前。滚动产物不能替代长期、离线备份。
- 复跑同一日不增加计数。下一交易日发现中间缺口时自动执行工程恢复。两本组合和七本成员均须通过账本复放。任何异常先保留原件。新的发布或实验不得和旧批次相接。

## 本地运行与独立巡检

1. 在首个计划日前把实验版本、首个 T 和观察根目录写入运维登记。研究时点、基线和可见数据截止日都要早于新观察。固定运行环境与输入政策。不要使用历史演练目录。以同一发布、同一输入运行两本独立现金账。
2. 生产端先做好当天只读数据包。输入目录包括清单、行情、标的、公司行动、净值及既有核心必需表。若有多个来源，先运行 `compare`，出现差异先查原因。该工具不决定冲突来源谁正确，也不负责联网采集。
3. 设置 `OBS`、`FIRST`、`T`、`BUNDLE`、`EVIDENCE` 环境变量，分别指定独立归档目录、首日、计划日、快照目录和成员材料根目录。日期格式为 YYYY-MM-DD。

```bash
python -m tools.forward gaps --day "$T" --evidence "$EVIDENCE" --out "$OUT/member-$T"
python -m tools.forward run --day "$T" --archive "$OBS" --bundle "$BUNDLE" --evidence "$EVIDENCE"
python -m tools.forward watch --first-plan "$FIRST" --archive "$OBS" --out "$OUT/watch-$T"
python -m tools.forward verify --archive "$OBS"
python -m tools.forward review --archive "$OBS" --out "$OUT/review-$T"
```

4. `watch` 独立从首日检查到当前上海时间已收盘日，发现漏日、迟到或损坏退出 2。单独安排巡检才能发现生产任务完全没有启动的情况。复评截止到最后归档计划日，不含此后未生成计划的日期，须与巡检一起读。首日缺失时保留原登记和失败记录，不向过去补发信号。
5. 缺少中间交易日时默认拒绝继续。在确认最近归档可复放、当前数据覆盖缺日后，仅在当日 `run` 添加 `--recover`。内核结清原计划，空窗只持有或保留现金。所有成员和组合都必须出现工程缺失占位。补记无前瞻资格。归档连续性、发布或日期摘要冲突时禁止覆写，保留原目录并从已验证备份恢复。
6. 事故使用 `incident --archive "$OBS" open --id 编号 --reason 原因`，处理完成用 `incident --archive "$OBS" resolve --id 编号 --reason 处理结果 --proof 核验文件`。原始核验文件需随备份保留，记录仅保存摘要。版本变化采用新目录。定期复制到干净环境，使用相同锁和 `verify` 复放，另存链尾摘要防止误覆盖。

## 预登记独立研究批次

当前四份原件未齐。见 `audit/member_gaps.csv` 中的策略、版本、profile 和摘要。gaps 检查已签发的材料，register 检查签发前的原始输入。策略实验室提供原始试验和信号，准入维护人核对来源与运行清单。缺少原件时保留工程记录，不能用历史演练、单一状态文件或测试夹具替代。

按[组合证据规范](../../schema/portfolio_forward.schema.md)将输入放入 `$SOURCE/<strategy_id>/v1/<profile_id>/`。用全新目录 NEW，首个计划日 FIRST 须晚于实验观察截止日，UNTIL 为最后一次允许采集的交易日。登记必须在 FIRST 上海时间 15:00 之前完成。终点要为预期的最后一笔结算留出交易日，终点当日新计划超出本批次结算范围。

```bash
python -m tools.forward register --source "$SOURCE" --archive "$NEW" --first-plan "$FIRST" --until "$UNTIL"
# 每个 T 收盘后至下一开市前执行，首日 T 必须等于 FIRST
python -m tools.forward run --archive "$NEW" --day "$T" --bundle "$BUNDLE"
python -m tools.forward verify --archive "$NEW"
python -m tools.forward review --archive "$NEW" --out "$OUT/registered-$T"
```

登记冻结输入与发布。run 校验快照后按日生成四套成员证据和两个组合凭证。遗漏首日重开，后续漏日按上文恢复。复评时预登记批次会把未运行的应到期日纳入分母。核验计划、结算两侧的采集窗口，不能证明上游每条记录的实际发布时间。20 日预警，60 日首评，120 日检查送审条件。未解决事故、账务异常、数据有效率不足、成交率不达标或有效配对不足均阻断送审。送审标记不更改策略生命周期。

## 怎样读研究结果

`review.json` 保存分母、分段计数、完整账风险、合格日表现、订单执行和最新宏观桶暴露。`pair.csv` 列出两侧状态、目标、成交和持仓是否不同，连续配对目标分歧合为一段。`paired_difference.csv` 只保留共同有效日，存在配对后另出月表。`bucket_difference.csv` 是完整账的分桶损益差。滑点加倍固定原成交量，移除单桶固定其他归因，利率上行 80 bp 仅按有久期配置的持仓线性估算，缺映射标的另列。上述估算不重做成交或改变原净值。

复评时保留实验假设、批次和截止日，记录支持与反驳证据、留观或停止原因及重开条件。个人动量、R 风险控制和其他组合继续单独观察，不能共用 N/P 的证据或累计天数。

## 切换前只读检查

使用同一窗口的独立 audit 和个人复评输入，分别统计原账标记、技术通过与审计认可。先核对日期和每日净收益。按 [ADR-025](../decisions/ADR-025-baseline-binding.md) 核实冻结，另查四份登记来源。

```bash
python -m tools.forward.readiness --audit "$OUT/audit" --pnl "$REVIEW/input_daily_pnl.parquet" --source "$SOURCE" --out "$OUT/preflight"
```

退出 2 表示存在阻断，查看 review.json、disputes.csv 和 required_sources.csv。退出 0 也只表示可以继续检查。历史差异不会阻止独立的 N/P 新登记。个人账不得沿用未绑定的 run_status.json。
