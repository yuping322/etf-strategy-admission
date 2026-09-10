# 配置目录

目标配置分为四类：

```text
admission config       本次运行范围、策略、场景和期间
strategy bundle profile 已批准的资金与风险档案
execution scenario     ETF 成交、成本和容量假设
roster                 paper/shadow/live 正式集合
```

规则：

- Card 定义策略是什么；
- Profile 位于对应策略 bundle 内，只定义该策略已批准的运行参数和资金风险倍率；
- Admission config 只定义本次怎样评估；
- Roster 定义哪些冻结版本参与哪种运行；
- CLI 不得临时覆盖公式、Gate、Top-K、调仓或执行时点；
- 正式运行保存完整配置快照和 hash。
