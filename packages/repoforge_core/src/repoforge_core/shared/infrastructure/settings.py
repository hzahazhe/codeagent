"""
全局应用配置模块（基于 Pydantic Settings，遵循 Twelve-Factor App 配置外置原则）。

设计亮点（校招后端工程化高频考点）：
1. 强类型配置校验：继承 `pydantic_settings.BaseSettings`，启动时自动从环境变量和 `.env` 文件加载并做类型转换与校验（Fail-Fast）
2. 统一前缀隔离：`env_prefix="REPOFORGE_"`，避免与宿主机其他服务的环境变量冲突（如 `DATABASE_URL` -> `REPOFORGE_DATABASE_URL`）
3. 机密防泄漏保护：所有 API Key 字段均使用 `pydantic.SecretStr`，打印日志/repr 时自动脱敏为 `**********`，必须显式 `.get_secret_value()` 才能取明文
4. 优雅回退（Fallback）设计：Embedding 模型配置支持独立覆盖，未单独配置时通过 `@property` 自动沿用主对话模型配置，降低用户配置心智负担
5. 开箱即用的本地默认开发模式：默认指向本地 fake provider 与本地 DB/Redis，拉下代码零外部密钥即可启动调试与跑通测试
"""

# 延迟求值类型注解
from __future__ import annotations

# SecretStr 是 Pydantic 提供的机密字符串封装类型，防止在日志、堆栈追踪或 JSON 序列化中意外泄露明文 API Key
from pydantic import SecretStr
# BaseSettings 自动按优先级（环境变量 > .env 文件 > 代码默认值）加载配置；SettingsConfigDict 用于配置加载行为
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables.（从环境变量与 .env 加载的应用全局配置类）"""

    # Pydantic Settings 配置项：控制环境变量读取规则
    model_config = SettingsConfigDict(
        env_prefix="REPOFORGE_",  # 所有字段自动加前缀映射环境变量，如 api_port 对应 REPOFORGE_API_PORT
        env_file=".env",  # 默认读取当前工作目录下的 .env 文件（环境变量优先级高于 .env）
        env_file_encoding="utf-8",  # 强制 UTF-8 编码，避免 Windows 默认 GBK 读取中文注释报错
        extra="ignore",  # 忽略 .env 中未在 Settings 类里声明的多余键，避免部署脚本注入额外变量时报错崩溃
    )

    # ── 应用基础运行环境与 API 监听配置 ────────────────────────────
    # 当前运行环境标识（如 "development" / "staging" / "production"），用于控制调试开关与安全策略
    env: str = "development"
    # FastAPI 监听地址，默认仅绑定回环地址 127.0.0.1（最小暴露面，生产容器可覆盖为 0.0.0.0）
    api_host: str = "127.0.0.1"
    # FastAPI 监听端口
    api_port: int = 8000

    # ── 数据存储与异步任务队列连接配置 ─────────────────────────────
    # PostgreSQL 连接串（使用 psycopg v3 驱动，同时兼容同步与异步模式）
    database_url: str = "postgresql+psycopg://repoforge:repoforge@127.0.0.1:5432/repoforge"
    # Redis DB 0：用于业务缓存、SSE Pub/Sub 实时消息广播等
    redis_url: str = "redis://127.0.0.1:6379/0"
    # Redis DB 1：专用作 Celery 任务队列 Broker（与业务缓存分库隔离，避免误清空缓存时把队列任务一起删掉）
    celery_broker_url: str = "redis://127.0.0.1:6379/1"
    # Redis DB 2：专用作 Celery 任务执行结果存储 Backend（逻辑分库进一步隔离数据生命周期）
    celery_result_backend: str = "redis://127.0.0.1:6379/2"

    # ── 本地文件系统安全边界与数据落盘目录 ─────────────────────────
    # 允许导入的本地 Git 仓库根目录白名单（防止用户/恶意请求导入 C:\Windows 或系统敏感目录）
    allowed_repo_roots: str = r"D:\code"
    # 隔离 Git worktree 工作区的宿主机存放根目录
    workspace_root: str = r"D:\repoforge-data\workspaces"
    # 任务产成品（补丁 diff、测试报告、日志文件等）的持久化根目录
    artifact_root: str = r"D:\repoforge-data\artifacts"

    # ── Repository MCP Server 服务监听与外部 MCP 接入配置 ──────────
    # 代码仓库 MCP 工具服务绑定地址（仅供本地 Agent 进程调用）
    repository_mcp_host: str = "127.0.0.1"
    # 代码仓库 MCP 工具服务端口
    repository_mcp_port: int = 5100
    # 外部 MCP Server 列表 JSON（兼容数组或 Claude Code/Cursor `{"mcpServers": {...}}` 格式；留空则仅使用内置工具）
    mcp_servers_json: str = ""

    # ── 主对话 LLM 模型配置 ────────────────────────────────────────
    # 模型提供方（默认 "fake" 表示内置确定性假模型，无需外网/付费 Key 即可跑本地联调与自动化测试；生产可切 openai 等）
    model_provider: str = "fake"
    # 默认模型名称（fake-deterministic-v1 保证可复现输出）
    model_name: str = "fake-deterministic-v1"
    # OpenAI 兼容网关的自定义 Base URL（如接入中转代理、DeepSeek、本地 vLLM/Ollama）
    model_base_url: str = ""
    # 模型 API Key（使用 SecretStr 防止日志明文泄露）
    model_api_key: SecretStr = SecretStr("")
    # 单次 LLM 请求超时时间（秒），防止上游推理服务假死长期卡住 Worker
    model_timeout_seconds: float = 90.0
    # LLM 请求遭遇瞬时网络错误或 429 限流时的最大自动重试次数
    model_max_retries: int = 3

    # ── 向量嵌入（Embedding）模型配置 ──────────────────────────────
    # Embedding 提供方；留空字符串表示自动回退复用 model_provider
    embedding_provider: str = ""
    # Embedding 模型名称（默认本地确定性假向量，便于离线跑通检索链路）
    embedding_model: str = "fake-embedding-v1"
    # Embedding 专用 Base URL；留空则自动复用 model_base_url（支持对话与向量分走不同厂商网关）
    embedding_base_url: str = ""
    # Embedding 专用 API Key；同样使用 SecretStr 脱敏保护，留空则复用 model_api_key
    embedding_api_key: SecretStr = SecretStr("")
    # 向量输出维度（默认 1536，需与 CodeChunk.embedding 的 pgvector Vector(1536) 列定义严格匹配）
    embedding_dimensions: int = 1536

    @property
    def resolved_embedding_provider(self) -> str:
        """未单独配置 embedding_provider 时，沿用 model_provider（并去除首尾空白符防配置手误）。"""
        # 利用 Python `or` 短路求值：embedding_provider 为空串时回退至 model_provider
        return (self.embedding_provider or self.model_provider).strip()

    @property
    def resolved_embedding_base_url(self) -> str:
        """未单独配置 embedding_base_url 时，沿用 model_base_url。"""
        # 允许用户只配一份代理地址即可同时驱动对话模型和向量模型
        return (self.embedding_base_url or self.model_base_url).strip()

    @property
    def resolved_embedding_api_key(self) -> str:
        """未单独配置 embedding_api_key 时，沿用 model_api_key。"""
        # 仅在真正发起 HTTP 鉴权请求时通过 get_secret_value() 取出明文密钥，并清理可能误粘贴的换行/空格
        return (
            self.embedding_api_key.get_secret_value() or self.model_api_key.get_secret_value()
        ).strip()

    # ── Worker、日志、前端跨域与可观测性配置 ───────────────────────
    # Celery Worker 默认并发度（同时处理的 Run/索引任务数，本地开发默认 2 避免吃满 CPU/内存）
    worker_concurrency: int = 2
    # 全局日志级别（DEBUG / INFO / WARNING / ERROR）
    log_level: str = "INFO"
    # 前端 Web 开发服务器源地址，用于 FastAPI CORS 白名单放行（Vite 默认 5173 端口）
    web_origin: str = "http://localhost:5173"

    # OpenTelemetry OTLP 链路追踪上报地址；留空表示关闭远程追踪上报（便于本地零依赖启动）
    otel_exporter_otlp_endpoint: str = ""


# 模块级单例配置对象：应用启动时加载一次环境变量并供全项目直接 `from ...settings import settings` 复用
settings = Settings()  # singleton instance
