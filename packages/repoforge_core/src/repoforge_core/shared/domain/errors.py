"""
Base domain errors.

领域异常体系基类（DDD 分层架构解耦最佳实践）：

为什么要单独定义领域异常，而不是在业务代码里直接抛 FastAPI 的 `HTTPException(status_code=404)`？
1. **领域层与传输层解耦**：`repoforge_core` 同时服务于 HTTP API、Celery Worker、MCP Server 和 CLI；
   如果领域层依赖 HTTP 状态码，Worker 和单测就会被迫耦合 Web 框架。
2. **统一映射与稳定错误码**：每个领域异常自带机器可读的 `code`（如 `"not_found"`、`"conflict"`），
   在 API 网关/全局异常处理器中可统一映射为标准 HTTP 状态码与结构化 JSON 响应：
   - `NotFoundError`      -> 404 Not Found
   - `ValidationError`    -> 400 / 422 Unprocessable Entity
   - `ConflictError`      -> 409 Conflict（如乐观锁版本冲突、唯一键冲突）
   - `UnauthorizedError`  -> 401 / 403 Forbidden
"""


class DomainError(Exception):
    """所有领域业务异常的抽象基类，便于上层统一捕获 `except DomainError:`。"""

    # 机器可读的稳定错误码（类属性），供前端国际化提示或自动化调用方做分支判断
    code: str = "domain_error"


class NotFoundError(DomainError):
    """目标领域实体不存在时抛出（例如按不存在的 run_id 或 repository_id 查询）。"""

    # 对应常见 HTTP 404 语义
    code: str = "not_found"


class ValidationError(DomainError):
    """领域输入校验失败或不满足业务前置条件时抛出（例如非法参数、越界配置）。"""

    # 对应常见 HTTP 400 / 422 语义
    code: str = "validation_error"


class ConflictError(DomainError):
    """资源状态冲突时抛出（例如乐观锁版本号冲突、并发重复创建、非法状态机迁移）。"""

    # 对应常见 HTTP 409 Conflict 语义
    code: str = "conflict"


class UnauthorizedError(DomainError):
    """当前主体无权执行该操作时抛出（例如越权访问他人资源、审批未通过、沙箱权限拒绝）。"""

    # 对应常见 HTTP 401 / 403 语义
    code: str = "unauthorized"
