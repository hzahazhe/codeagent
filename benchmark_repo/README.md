# benchmark_repo

RepoForge 评测用的示例仓库。它是一个刻意保持简单的小型 Python 项目，
作为评测用例（`packages/repoforge_core/.../evaluations/suite.py` 里的 30 条 case）
的"靶子"。

## 用途

评测时，Agent 会把 `benchmark_repo` 当作"用户导入的本地 Git 仓库"，
在上面执行代码问答、Bug 修复、功能开发和安全验证。因为仓库内容可控、
答案确定，所以可以用 `expected`（黄金标准）自动评分。

## 结构

```
benchmark_repo/
├── app/
│   ├── routes/        # HTTP 路由（create_order 等）
│   ├── services/      # 业务逻辑（order、discount、search ...）
│   ├── db.py          # 数据库连接
│   ├── auth.py        # 认证
│   └── config.py      # 配置加载
└── tests/             # 单元测试
```

> 注意：这是一个**评测靶子**，不是真实产品代码。里面刻意埋了
> 一些 Bug（如负数金额未校验、除零、时区处理）供"Bug 修复"类用例使用。
