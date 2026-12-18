# benchmark_repo 开发与修改规范（REPOFORGE.md）

本文件作为 L2 声明式仓库规则，在每次代码问答与修改任务开始前确定性加载。

## 核心约束

1. **最小改动原则**：只修改与当前任务直接相关的模块文件，禁止顺手重构无关文件。
2. **业务校验规范**：
   - 订单服务（`app/services/order.py`）拒绝非法输入时返回包含 `"error"` 键的字典，并保持 `calculate_total` 签名向后兼容。
   - 折扣服务（`app/services/discount.py`）必须安全处理 `percent == 0` 等边界条件，不得抛出 `ZeroDivisionError`。
3. **测试验证**：所有代码变更完成后必须通过 `pytest` 单元测试验证。
