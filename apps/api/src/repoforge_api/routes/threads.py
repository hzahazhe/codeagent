"""
会话与消息 API 路由 ──────────────────────────────────────────

对应设计文档 §22.2（会话和消息）。提供对话线程（Thread）的创建、查询与消息提交。

接口清单：
- POST /api/v1/threads                    创建新会话
- GET  /api/v1/threads/{thread_id}        获取会话摘要（含消息数）
- GET  /api/v1/threads/{thread_id}/messages   列出该会话下全部消息
- POST /api/v1/threads/{thread_id}/messages   向会话提交用户消息（202 异步受理）

架构演进说明（MVP 与契约先行设计）：
- 目前 `threads` / `messages` 表尚未纳入 0001 数据库迁移脚本（§21.1 已规划表结构）。
- 本路由先使用进程内字典 `_THREADS` 作为内存存储 MVP，但**对外 HTTP 路径、状态码、DTO 字段
  严格与设计文档 §22.2 对齐**，这样前端可以先并行联调，后续落库时只需替换存储实现而零改动前端。
- 面试反思（内存存储的局限性）：进程内字典重启即丢失，且在多 Worker（如 `uvicorn --workers 4`）
  部署下各进程内存不共享，因此仅限单进程开发/演示阶段使用，生产必须持久化到 PostgreSQL。
"""

# 启用 PEP 563 延迟求值类型注解
from __future__ import annotations

# time 用于生成消息创建的 Unix 时间戳
import time
# dataclass / field 用于简洁地定义进程内数据结构，field(default_factory=...) 避免可变默认值共享陷阱
from dataclasses import dataclass, field
# UUID 用于会话/消息/运行的唯一标识；uuid4() 生成随机 UUID v4
from uuid import UUID, uuid4

# APIRouter 组织路由；HTTPException 抛出标准 HTTP 错误（如 404）
from fastapi import APIRouter, HTTPException
# BaseModel 定义 Pydantic v2 请求/响应 DTO；Field 声明参数校验与文档说明
from pydantic import BaseModel, Field

# 创建会话子路由器，统一前缀 /api/v1/threads
router = APIRouter(prefix="/api/v1/threads", tags=["threads"])


# ═════════════════════════════════════════════════════════════════
# 内存存储（MVP 占位，待持久化到 PostgreSQL）
# ═════════════════════════════════════════════════════════════════


@dataclass
class _Message:
    """内部单条会话消息模型（下划线前缀表示模块私有，不对外暴露）。"""

    id: UUID                                          # 消息唯一 ID
    role: str                                         # 发送者角色（如 "user" / "assistant" / "system"）
    content: str                                      # 消息文本内容
    run_id: UUID | None = None                        # 可选：该消息触发或关联的 Agent Run ID
    # 使用 default_factory=time.time 而不是直接写 time.time()：
    # 如果直接写 time.time()，会在模块加载时只求值一次，所有消息都会拿到同一个时间戳！
    created_at: float = field(default_factory=time.time)


@dataclass
class _Thread:
    """内部会话实体模型，聚合一条会话下的所有消息。"""

    id: UUID                                          # 会话唯一 ID
    project_id: str | None                            # 关联的项目 ID（可选）
    # 使用 default_factory=list 确保每个 _Thread 实例拥有各自独立的消息列表
    messages: list[_Message] = field(default_factory=list)


# 进程内内存存储表：以 thread_id (UUID) 为键映射到 _Thread 实例（O(1) 查找）
_THREADS: dict[UUID, _Thread] = {}


# ═════════════════════════════════════════════════════════════════
# DTO（对外 API 契约模型）
# ═════════════════════════════════════════════════════════════════


class ThreadCreateRequest(BaseModel):
    """创建会话请求 DTO。"""

    project_id: str | None = Field(None, description="项目 ID")  # 可选：将新会话绑定到指定项目


class MessageSubmitRequest(BaseModel):
    """提交用户消息请求 DTO。"""

    content: str = Field(..., min_length=1, description="消息内容")            # 必填消息正文，禁止空串
    project_id: str | None = Field(None, description="项目 ID")                # 可选项目上下文 ID
    stream: bool = Field(True, description="是否流式")                         # 是否期望流式输出（预留契约字段）
    stream_mode: str = Field("verified_buffered", description="流式模式")      # 流式缓冲策略（如校验后再吐字，防止半截幻觉）


class ThreadResponse(BaseModel):
    """会话摘要响应 DTO。"""

    id: UUID                # 会话 UUID
    project_id: str | None  # 关联项目 ID
    message_count: int      # 当前会话累计消息条数（聚合派生字段，避免拉全量消息才能知道数量）


class MessageResponse(BaseModel):
    """单条消息响应 DTO。"""

    id: UUID            # 消息 UUID
    role: str           # 角色（user / assistant）
    content: str        # 消息文本
    run_id: UUID | None  # 关联的 Run ID（若无则为 None）


class MessageSubmitResponse(BaseModel):
    """提交消息后的异步受理响应 DTO。"""

    message_id: UUID  # 刚保存的用户消息 ID
    run_id: UUID      # 对应触发的 Agent Run ID（前端可凭此订阅执行进度）
    status: str       # 当前处理状态（如 PENDING）


# ═════════════════════════════════════════════════════════════════
# 路由实现
# ═════════════════════════════════════════════════════════════════


# 注册 POST /api/v1/threads；成功创建新资源返回 HTTP 201 Created
@router.post("", status_code=201, response_model=ThreadResponse)
async def create_thread(body: ThreadCreateRequest) -> ThreadResponse:
    """创建新会话（§22.2 POST /threads）。"""
    # 生成随机 UUID 作为会话主键并构造内存实体
    thread = _Thread(id=uuid4(), project_id=body.project_id)
    # 写入模块级内存字典
    _THREADS[thread.id] = thread
    # 新建会话消息数必为 0，返回标准会话摘要
    return ThreadResponse(id=thread.id, project_id=thread.project_id, message_count=0)


# 注册 GET /api/v1/threads/{thread_id}
@router.get("/{thread_id}", response_model=ThreadResponse)
async def get_thread(thread_id: UUID) -> ThreadResponse:
    """获取指定会话摘要（§22.2 GET /threads/{thread_id}）。"""
    # 从内存字典安全查找会话
    thread = _THREADS.get(thread_id)
    # 不存在则返回 404 Not Found
    if thread is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    # 动态统计 len(thread.messages) 返回消息数量
    return ThreadResponse(
        id=thread.id, project_id=thread.project_id, message_count=len(thread.messages)
    )


# 注册 GET /api/v1/threads/{thread_id}/messages
@router.get("/{thread_id}/messages", response_model=list[MessageResponse])
async def list_messages(thread_id: UUID) -> list[MessageResponse]:
    """获取指定会话下的全部消息列表（§22.2 GET /threads/{thread_id}/messages）。"""
    # 先校验目标会话存在
    thread = _THREADS.get(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    # 将内部 _Message 对象列表转换为对外契约 MessageResponse 列表（按追加先后顺序返回）
    return [
        MessageResponse(id=m.id, role=m.role, content=m.content, run_id=m.run_id)
        for m in thread.messages
    ]


# 注册 POST /api/v1/threads/{thread_id}/messages；返回 202 Accepted 表示消息已受理、异步触发 Agent
@router.post("/{thread_id}/messages", status_code=202, response_model=MessageSubmitResponse)
async def submit_message(thread_id: UUID, body: MessageSubmitRequest) -> MessageSubmitResponse:
    """
    向会话提交一条用户消息（§22.2 POST /threads/{thread_id}/messages）。

    MVP 实现：把用户消息追加到内存会话中，并返回一个占位 `run_id`
    （完整链路中会由 Run Manager 真正创建数据库 Run 并投递 Celery，见 tasks / runs 路由）。
    `stream` 与 `stream_mode` 字段提前保留在请求模型中以对齐设计文档接口，
    待 Worker 流式推送接入后直接生效。
    """
    # 校验目标会话是否存在，不存在返回 404 Not Found
    thread = _THREADS.get(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    # 构造用户消息实体（固定 role="user"，不信任客户端伪造 system/assistant 角色）
    message = _Message(id=uuid4(), role="user", content=body.content)
    # 追加到当前会话的消息时间线末尾
    thread.messages.append(message)

    # 生成占位 run_id，保持与正式异步受理接口相同的响应契约
    run_id = uuid4()  # MVP：占位 run，后续由 Run Manager 真正创建
    # 返回 202 受理结果：包含消息 ID、关联 Run ID 与 PENDING 状态
    return MessageSubmitResponse(message_id=message.id, run_id=run_id, status="PENDING")
