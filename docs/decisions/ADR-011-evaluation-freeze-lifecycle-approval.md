# ADR-011：Evaluation Freeze 与生命周期审批分离

## 决定

运行前创建 `evaluation_freeze_record`，运行后生成系统 `admission_decision`，生命周期迁移另需人工 `lifecycle_approval`。Decision 不再把 `lockbox_available` 当作 Promote 的循环前置条件。Activation 必须同时验证 Promote、approval、健康状态和推荐资金上限。

## 兼容

旧 `lockbox-approve` 制品保持只读兼容；v2 新 run 使用 freeze record，不能回写旧 run。

