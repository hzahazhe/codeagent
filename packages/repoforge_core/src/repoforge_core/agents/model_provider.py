"""
模型协议与 Provider 实现（Model Protocol & Providers）─────────────

定义 Agent 与语言模型交互的抽象接口，并提供两类实现：
1. FakeChatModel / FakeEmbeddingModel：离线确定性替身，供单测和 CI 使用
2. OpenAICompatibleChatModel / OpenAICompatibleEmbeddingModel：
   基于 httpx 直接对接 OpenAI Chat Completions / Embeddings 兼容协议，
   开箱支持 DeepSeek、通义千问（DashScope）、OpenAI、硅基流动、Ollama 等。
"""

from __future__ import annotations  # 延迟解析类型注解，允许前向引用与新式联合类型语法

import asyncio  # 用于异步休眠（指数退避重试时使用）
import hashlib  # FakeEmbeddingModel 用 SHA-256 生成确定性伪向量
import inspect  # embed_one 用于判断底层方法是同步还是异步（isawaitable）
import json  # 序列化/反序列化 JSON 请求体与工具参数
from collections.abc import AsyncIterator  # 流式输出 stream() 的异步迭代器返回类型
from dataclasses import dataclass, field  # 数据类及可变字段默认值工厂
from typing import Any, Protocol, runtime_checkable  # 泛型与运行时可检查的协议接口

import httpx  # 轻量异步 HTTP 客户端，不绑死特定模型厂商 SDK

# ═════════════════════════════════════════════════════════════════
# 数据结构（与具体厂商 SDK 解耦的统一消息与响应模型）
# ═════════════════════════════════════════════════════════════════


@dataclass
class ToolCall:
    """模型请求的一次工具调用。"""

    id: str  # 此次工具调用的唯一 ID（后续 role="tool" 消息必须原样回传）
    name: str  # 内部命名空间工具名（如 "workspace.edit_file"）
    arguments: dict[str, Any]  # 已解析好的工具参数字典
    raw_arguments: str | None = None  # 模型返回的原始 JSON 字符串（回传上下文时保留原文）
    parse_error: str | None = None  # 参数 JSON 畸形时的错误说明（供 Harness 喂回模型自纠）


@dataclass
class ModelMessage:
    """一条对话消息（兼容 system / user / assistant / tool 四种角色）。"""

    role: str  # 消息角色："system" | "user" | "assistant" | "tool"
    content: str  # 消息正文文本
    name: str | None = None  # 工具名（仅 role="tool" 时填充）
    tool_call_id: str | None = None  # 关联的 tool_call.id（OpenAI 协议对 tool 消息强制要求）
    tool_calls: list[ToolCall] = field(default_factory=list)  # assistant 本轮请求调用的工具列表


@dataclass
class ModelRequest:
    """一次模型推理请求。"""

    messages: list[ModelMessage]  # 完整对话上下文（含系统提示词、历史问答与工具观测）
    tools: list[dict[str, Any]] = field(default_factory=list)  # 允许调用的工具 JSON Schema 列表
    output_schema: dict[str, Any] | None = None  # 期望的结构化输出 schema（存在时开启 json_object）
    params: dict[str, Any] = field(default_factory=dict)  # 额外采样参数（temperature / max_tokens 等）


@dataclass
class ModelResponse:
    """模型推理响应。"""

    content: str = ""  # 模型直接输出的文本内容
    tool_calls: list[ToolCall] = field(default_factory=list)  # 模型要求执行的工具调用列表
    structured_output: dict[str, Any] | None = None  # 可选的结构化输出字典
    finish_reason: str = "stop"  # 结束原因（stop / tool_calls / length）
    usage: dict[str, int] = field(default_factory=dict)  # Token 用量统计（prompt/completion/total）


@dataclass
class ModelDelta:
    """流式输出的单个增量片段（用于 SSE 实时打字机展示）。"""

    content: str = ""  # 本次增量文本
    finish_reason: str | None = None  # 流结束时携带结束原因，否则为 None


# ═════════════════════════════════════════════════════════════════
# 模型接口（Protocol：鸭子类型协议，无需显式继承）
# ═════════════════════════════════════════════════════════════════


@runtime_checkable
class ChatModel(Protocol):
    """对话模型统一接口——所有 LLM Provider（真实或 Fake）都需满足此协议。"""

    async def complete(self, request: ModelRequest) -> ModelResponse:
        """一次性非流式推理，等待模型返回完整响应。"""
        ...

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelDelta]:
        """流式推理，逐步 yield 文本增量。"""
        ...


@runtime_checkable
class EmbeddingModel(Protocol):
    """嵌入模型统一接口——将文本编码为高维浮点数向量。"""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """批量将多条文本转换为等长向量列表。"""
        ...

    async def embed_one(self, text: str) -> list[float]:
        """单条文本转向量（检索查询最常用）。"""
        ...


async def embed_one(model: Any, text: str) -> list[float]:
    """兼容不同 Embedding 实现（同步/异步、embed/embed_one）的单条编码统一入口。"""
    single = getattr(model, "embed_one", None)  # 先检查模型是否直接提供了 embed_one 方法
    if callable(single):  # 如果提供了 embed_one
        result = single(text)  # 调用它
        if inspect.isawaitable(result):  # 如果是协程/Future，则 await 拿到结果
            result = await result
        return [float(x) for x in result]  # 统一转为标准 Python float 列表

    vectors = model.embed([text])  # 否则退化为调用批量接口 embed([text])
    if inspect.isawaitable(vectors):  # 兼容异步 embed
        vectors = await vectors
    return [float(x) for x in vectors[0]] if vectors else []  # 取出第 0 条向量并转 float


# ═════════════════════════════════════════════════════════════════
# 工具名编码 / 解码（解决 OpenAI 兼容网关不允许函数名带点号 `.` 的问题）
# ═════════════════════════════════════════════════════════════════


def encode_tool_name(name: str) -> str:
    """把内部命名空间工具名（workspace.edit_file）编码为 API 安全名（workspace__edit_file）。"""
    return name.replace(".", "__")  # OpenAI/DeepSeek/Qwen 普遍限制工具名仅含 [a-zA-Z0-9_-]


def decode_tool_name(api_name: str, known_map: dict[str, str] | None = None) -> str:
    """把模型返回的 API 工具名无损还原回内部命名空间名称。"""
    if known_map and api_name in known_map:  # 优先查本次请求构建的精确映射表
        return known_map[api_name]
    if "__" in api_name and "." not in api_name:  # 兜底规则：把第一个双下划线还原为点号
        return api_name.replace("__", ".", 1)
    return api_name  # 本身不含双下划线则原样返回


def _parse_tool_arguments(raw: Any) -> tuple[dict[str, Any], str | None, str | None]:
    """
    健壮解析模型返回的 tool arguments，返回 `(parsed_dict, raw_text, parse_error)`。
    """
    if isinstance(raw, dict):  # 某些兼容网关直接返回 dict，免去再次 json.loads
        return raw, json.dumps(raw, ensure_ascii=False), None

    if raw is None or raw == "":  # 无参工具允许返回空字符串或 None
        return {}, "", None

    raw_text = str(raw).strip()  # 统一转为字符串并去掉首尾空白
    candidate = raw_text  # 待解析的候选 JSON 字符串

    if candidate.startswith("```"):  # 容错：部分模型会把 JSON 参数包在 ```json ... ``` 代码块里
        lines = candidate.splitlines()  # 按行拆分
        if len(lines) >= 2 and lines[-1].strip() == "```":  # 确认首尾都是代码块围栏
            candidate = "\n".join(lines[1:-1]).strip()  # 剥离首尾围栏行

    try:
        parsed = json.loads(candidate)  # 尝试解析 JSON
    except json.JSONDecodeError as exc:  # 解析失败不抛崩溃异常，返回 parse_error 交给模型自纠
        return {}, raw_text, f"Invalid JSON arguments: {exc}"

    if not isinstance(parsed, dict):  # 工具参数必须是 JSON 对象（键值对），不能是数组或标量
        return {}, raw_text, f"Tool arguments must be a JSON object, got {type(parsed).__name__}"

    return parsed, raw_text, None  # 正常解析完成，parse_error 为 None


# ═════════════════════════════════════════════════════════════════
# 真实 Provider：OpenAI 兼容协议（支持 DeepSeek / Qwen / OpenAI / Ollama）
# ═════════════════════════════════════════════════════════════════

# 常见 OpenAI 兼容厂商的默认 Base URL 映射表（未手动配 base_url 时自动填入）
PROVIDER_DEFAULT_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "openai_compatible": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
    "ollama": "http://127.0.0.1:11434/v1",
}

# 允许自动指数退避重试的瞬态 HTTP 状态码（限流 429 / 服务端 5xx / 超时 408 / 冲突 409）
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({408, 409, 429, 500, 502, 503, 504})


class ModelProviderError(RuntimeError):
    """调用远端模型 API 失败时抛出的结构化异常（保留 HTTP status_code）。"""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)  # 保存人类可读错误说明
        self.status_code = status_code  # 记录 HTTP 状态码（网络异常时为 None）


class OpenAICompatibleChatModel:
    """OpenAI Chat Completions 兼容协议异步客户端。"""

    def __init__(
        self,
        model_name: str,  # 模型标识（如 deepseek-chat / qwen-plus / gpt-4o-mini）
        api_key: str = "",  # API 密钥（本地 Ollama 可为空）
        base_url: str = "https://api.openai.com/v1",  # API 根地址
        timeout_seconds: float = 90.0,  # 单次 HTTP 请求超时秒数
        max_retries: int = 3,  # 遇到 429/5xx/网络抖动时的最大重试次数
        retry_backoff_seconds: float = 0.8,  # 指数退避基数（0.8s -> 1.6s -> 3.2s）
        transport: httpx.AsyncBaseTransport | None = None,  # 可注入 MockTransport 供离线单测
    ) -> None:
        self.model_name = model_name  # 保存模型名
        self.api_key = api_key  # 保存密钥
        self.base_url = base_url.rstrip("/")  # 去除末尾斜杠，防止拼路径时出现双斜杠
        self.timeout_seconds = timeout_seconds  # 保存超时设置
        self.max_retries = max(0, max_retries)  # 确保重试次数不为负
        self.retry_backoff_seconds = retry_backoff_seconds  # 保存退避基数
        self._transport = transport  # 保存可选测试传输层

    @property
    def name(self) -> str:
        """返回模型标识，用于日志、事件与用量追踪。"""
        return self.model_name

    def _headers(self) -> dict[str, str]:
        """构造 HTTP 请求头（仅在配置了 api_key 时附带 Bearer 鉴权头）。"""
        headers = {"Content-Type": "application/json"}  # 声明 JSON 请求体
        if self.api_key:  # 有 API Key 时附带 Authorization 头
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _build_payload(
        self, request: ModelRequest, *, stream: bool = False
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """把内部 ModelRequest 序列化为 OpenAI Chat Completions JSON，并返回工具名反向映射表。"""
        tool_name_map: dict[str, str] = {}  # 记录 api_name -> internal_name，收到响应时还原
        encoded_tools: list[dict[str, Any]] = []  # 编码后的工具定义列表
        for tool in request.tools:  # 遍历每个允许调用的工具 schema
            if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
                fn = dict(tool["function"])  # 浅拷贝 function 字典，不污染调用方原对象
                orig_name = str(fn.get("name", ""))  # 取出原始命名空间名（如 workspace.edit_file）
                safe_name = encode_tool_name(orig_name)  # 编码为 API 安全名（workspace__edit_file）
                tool_name_map[safe_name] = orig_name  # 记入反向映射表
                fn["name"] = safe_name  # 替换 schema 中的工具名
                encoded_tools.append({"type": "function", "function": fn})  # 放入编码后工具列表
            else:
                encoded_tools.append(tool)  # 非 function 类型工具原样透传

        serialized_messages: list[dict[str, Any]] = []  # OpenAI messages 数组
        for msg in request.messages:  # 逐条转换对话历史
            item: dict[str, Any] = {"role": msg.role, "content": msg.content}  # 基础字段
            if msg.role == "assistant" and msg.tool_calls:  # 带工具调用的 assistant 消息
                item["content"] = msg.content or None  # OpenAI 协议允许空文本时传 null
                item["tool_calls"] = [  # 按规范序列化本轮发出的 tool_calls
                    {
                        "id": tc.id,  # 工具调用 ID（与后续 tool 消息的 tool_call_id 严格对应）
                        "type": "function",
                        "function": {
                            "name": encode_tool_name(tc.name),  # 编码工具名
                            "arguments": (
                                tc.raw_arguments  # 优先保留原始 JSON 字符串
                                if tc.raw_arguments is not None
                                else json.dumps(tc.arguments, ensure_ascii=False)
                            ),
                        },
                    }
                    for tc in msg.tool_calls
                ]
                for tc in msg.tool_calls:  # 把历史消息中的工具名也登记进映射表
                    tool_name_map.setdefault(encode_tool_name(tc.name), tc.name)
            elif msg.role == "tool":  # 工具执行结果消息
                if msg.tool_call_id:  # 必填关联 ID（缺少会导致真实 API 返回 400）
                    item["tool_call_id"] = msg.tool_call_id
                if msg.name:  # 编码后的工具名
                    item["name"] = encode_tool_name(msg.name)
            serialized_messages.append(item)  # 追加到消息数组

        payload: dict[str, Any] = {
            "model": self.model_name,  # 目标模型名
            "messages": serialized_messages,  # 完整对话消息
            "stream": stream,  # 是否启用 SSE 流式返回
        }
        if encoded_tools:  # 有工具时附带 tools 与 tool_choice="auto"
            payload["tools"] = encoded_tools
            payload["tool_choice"] = "auto"

        for param_key in ("temperature", "max_tokens", "top_p", "stop", "response_format"):
            if param_key in request.params and request.params[param_key] is not None:
                payload[param_key] = request.params[param_key]  # 仅透传白名单内的合法推理参数

        if request.output_schema and "response_format" not in payload:
            payload["response_format"] = {"type": "json_object"}  # 请求结构化输出时启用 JSON 模式

        return payload, tool_name_map

    async def complete(self, request: ModelRequest) -> ModelResponse:
        """发起非流式推理请求（内置 429/5xx/超时指数退避重试）。"""
        payload, tool_name_map = self._build_payload(request, stream=False)  # 构造请求体与名称映射
        url = f"{self.base_url}/chat/completions"  # 拼接标准 OpenAI 推理端点

        last_exc: Exception | None = None  # 记录最近一次网络异常以便重试耗尽时抛出
        async with httpx.AsyncClient(
            timeout=self.timeout_seconds, transport=self._transport
        ) as client:  # 使用上下文管理器确保底层连接池及时释放
            for attempt in range(self.max_retries + 1):  # 首次请求 + 最多 max_retries 次重试
                try:
                    resp = await client.post(url, headers=self._headers(), json=payload)  # 发 POST
                except (httpx.TimeoutException, httpx.TransportError) as exc:  # 捕获超时或网络断开
                    last_exc = exc
                    if attempt < self.max_retries:  # 还有重试次数则指数退避休眠
                        await asyncio.sleep(self.retry_backoff_seconds * (2**attempt))
                        continue
                    raise ModelProviderError(f"LLM 请求网络/超时异常: {exc}") from exc

                if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                    await asyncio.sleep(self.retry_backoff_seconds * (2**attempt))  # 限流/5xx 退避重试
                    continue

                if resp.status_code >= 400:  # 400/401/403 等不可重试错误直接抛出结构化异常
                    raise ModelProviderError(
                        f"LLM API 返回错误 HTTP {resp.status_code}: {resp.text[:500]}",
                        status_code=resp.status_code,
                    )

                data = resp.json()  # 解析响应 JSON
                return _parse_chat_completion_response(data, tool_name_map)  # 转为统一 ModelResponse

        raise ModelProviderError(f"LLM 请求重试耗尽: {last_exc}")  # 理论兜底

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelDelta]:
        """流式推理——逐行解析 OpenAI SSE `data: {...}` 响应并产出 ModelDelta。"""
        payload, _ = self._build_payload(request, stream=True)  # 构造 stream=True 请求体
        url = f"{self.base_url}/chat/completions"  # 推理端点

        async with (
            httpx.AsyncClient(timeout=self.timeout_seconds, transport=self._transport) as client,
            client.stream("POST", url, headers=self._headers(), json=payload) as resp,
        ):
            if resp.status_code >= 400:  # 流式建连阶段报错则读取错误体并抛异常
                body = (await resp.aread()).decode("utf-8", errors="replace")
                raise ModelProviderError(
                    f"LLM 流式 API 返回错误 HTTP {resp.status_code}: {body[:500]}",
                    status_code=resp.status_code,
                )

            async for line in resp.aiter_lines():  # 逐行读取 SSE 响应流
                stripped = line.strip()  # 去掉空白与回车
                if not stripped or not stripped.startswith("data:"):  # 跳过空行与心跳注释
                    continue
                raw_data = stripped[len("data:") :].strip()  # 剥掉 "data:" 前缀
                if raw_data == "[DONE]":  # OpenAI 流式结束标记
                    yield ModelDelta(content="", finish_reason="stop")
                    return
                try:
                    chunk = json.loads(raw_data)  # 解析单帧增量 JSON
                except json.JSONDecodeError:  # 忽略偶发不完整帧
                    continue
                choices = chunk.get("choices") or []  # 取出候选列表
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}  # 取出增量内容对象
                finish = choices[0].get("finish_reason")  # 取出可能的结束原因
                text = delta.get("content") or ""  # 取出文本增量
                if text or finish:  # 有文本或结束标记才向下游 yield
                    yield ModelDelta(content=text, finish_reason=finish)


def _parse_chat_completion_response(
    data: dict[str, Any], tool_name_map: dict[str, str]
) -> ModelResponse:
    """将 OpenAI Chat Completions JSON 响应转换为内部统一的 ModelResponse。"""
    choices = data.get("choices") or []  # 取出回复候选数组
    if not choices:  # 缺少 choices 属于异常响应
        raise ModelProviderError("LLM 响应中缺少 choices 字段")

    choice = choices[0]  # 取第一条回复
    message = choice.get("message") or {}  # 取出 assistant 消息体
    content = message.get("content") or ""  # 提取回复文本（None 兜底为空串）
    finish_reason = str(choice.get("finish_reason") or "stop")  # 提取结束原因

    tool_calls: list[ToolCall] = []  # 解析模型请求的工具调用列表
    for idx, raw_tc in enumerate(message.get("tool_calls") or []):
        fn = raw_tc.get("function") or {}  # 取出 function 描述
        api_name = str(fn.get("name") or "")  # 模型返回的 API 工具名
        internal_name = decode_tool_name(api_name, tool_name_map)  # 还原回内部点号命名空间名
        parsed_args, raw_args, parse_err = _parse_tool_arguments(fn.get("arguments"))  # 容错解析参数
        tool_calls.append(
            ToolCall(
                id=str(raw_tc.get("id") or f"call_{idx}"),  # 缺失 id 时自动补一个稳定 ID
                name=internal_name,  # 内部工具名
                arguments=parsed_args,  # 解析后的字典
                raw_arguments=raw_args,  # 原始字符串
                parse_error=parse_err,  # 若 JSON 畸形则附带错误信息
            )
        )

    raw_usage = data.get("usage") or {}  # 提取 Token 用量统计
    prompt_tokens = int(raw_usage.get("prompt_tokens") or 0)  # 输入 Token 数
    completion_tokens = int(raw_usage.get("completion_tokens") or 0)  # 输出 Token 数
    total_tokens = int(raw_usage.get("total_tokens") or (prompt_tokens + completion_tokens))  # 总计
    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }

    return ModelResponse(
        content=str(content),
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        usage=usage,
    )


class OpenAICompatibleEmbeddingModel:
    """OpenAI Embeddings 兼容协议异步客户端（支持自动分片与顺序还原）。"""

    def __init__(
        self,
        model_name: str,  # 嵌入模型名（如 text-embedding-v3 / text-embedding-3-small）
        api_key: str = "",  # API 密钥
        base_url: str = "https://api.openai.com/v1",  # API 根地址
        dim: int | None = None,  # 可选输出向量维度（Ollama 等不支持时可传 None）
        batch_size: int = 32,  # 每批最多编码的文本条数（防大仓库建索引时单次请求超限）
        timeout_seconds: float = 60.0,  # 请求超时秒数
        max_retries: int = 3,  # 最大重试次数
        retry_backoff_seconds: float = 0.8,  # 退避基数
        transport: httpx.AsyncBaseTransport | None = None,  # 可注入测试传输层
    ) -> None:
        self.model_name = model_name
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.dim = dim
        self.batch_size = max(1, batch_size)
        self.timeout_seconds = timeout_seconds
        self.max_retries = max(0, max_retries)
        self.retry_backoff_seconds = retry_backoff_seconds
        self._transport = transport

    @property
    def name(self) -> str:
        """返回嵌入模型名称（会写入索引元数据，确保检索与索引使用同一向量空间）。"""
        return self.model_name

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """批量编码文本列表，自动按 batch_size 分批请求并拼接结果。"""
        if not texts:  # 空列表直接返回，避免无意义的空请求
            return []

        url = f"{self.base_url}/embeddings"  # 标准 Embeddings 端点
        all_vectors: list[list[float]] = []  # 汇总所有批次的向量

        async with httpx.AsyncClient(
            timeout=self.timeout_seconds, transport=self._transport
        ) as client:
            for start in range(0, len(texts), self.batch_size):  # 按 batch_size 切片
                batch = texts[start : start + self.batch_size]
                payload: dict[str, Any] = {
                    "model": self.model_name,
                    "input": batch,
                }
                if self.dim is not None and self.dim > 0:  # 显式指定了维度则透传
                    payload["dimensions"] = self.dim

                batch_vectors = await self._embed_batch(client, url, payload)  # 请求单批
                all_vectors.extend(batch_vectors)  # 合并到总列表

        return all_vectors

    async def _embed_batch(
        self, client: httpx.AsyncClient, url: str, payload: dict[str, Any]
    ) -> list[list[float]]:
        """发送单个批次的 Embedding 请求（带指数退避重试与 index 顺序还原）。"""
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = await client.post(url, headers=self._headers(), json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(self.retry_backoff_seconds * (2**attempt))
                    continue
                raise ModelProviderError(f"Embedding 请求网络/超时异常: {exc}") from exc

            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                await asyncio.sleep(self.retry_backoff_seconds * (2**attempt))
                continue

            if resp.status_code >= 400:
                raise ModelProviderError(
                    f"Embedding API 返回错误 HTTP {resp.status_code}: {resp.text[:500]}",
                    status_code=resp.status_code,
                )

            data = resp.json().get("data") or []  # 取出向量对象数组
            # 某些兼容 API 不保证返回顺序与 input 顺序一致，必须按 index 字段重排还原
            ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
            return [[float(v) for v in item["embedding"]] for item in ordered]

        raise ModelProviderError(f"Embedding 请求重试耗尽: {last_exc}")

    async def embed_one(self, text: str) -> list[float]:
        """单条文本编码（复用批量接口）。"""
        vectors = await self.embed([text])
        return vectors[0] if vectors else []


# ═════════════════════════════════════════════════════════════════
# Fake Model Provider（离线单元测试、集成测试与 CI 替身）
# ═════════════════════════════════════════════════════════════════


class FakeChatModel:
    """确定性假对话模型——按预设序列返回响应，并记录每次收到的请求便于测试断言。"""

    def __init__(
        self, responses: list[ModelResponse] | None = None, model_name: str = "fake-v1"
    ) -> None:
        self._responses = responses or []  # 预设的脚本化响应队列
        self._index = 0  # 当前消费下标
        self.call_count = 0  # 累计被调用次数（用于测试断言）
        self.recorded_requests: list[ModelRequest] = []  # 保存每次收到的完整请求
        self.model_name = model_name  # 假模型标识

    @property
    def name(self) -> str:
        return self.model_name

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.call_count += 1  # 调用计数 +1
        self.recorded_requests.append(request)  # 记录本次请求内容
        if self._index < len(self._responses):  # 还有预设响应就按顺序弹出一条
            response = self._responses[self._index]
            self._index += 1
            return response

        # 预设队列消费完毕时返回一个通用成功回复兜底
        return ModelResponse(
            content="任务已完成。所有检查通过。",
            finish_reason="stop",
            usage={"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        )

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelDelta]:
        words = ["正在", "分析", "代码...", "发现", "问题。"]  # 模拟流式吐词
        for word in words:
            yield ModelDelta(content=word)
        yield ModelDelta(content="", finish_reason="stop")


class FakeEmbeddingModel:
    """确定性假嵌入模型——基于文本 SHA-256 哈希循环填充生成伪向量，仅用于无外部依赖的测试。"""

    def __init__(self, dim: int = 1536, model_name: str = "fake-embedding-v1") -> None:
        self.dim = dim  # 向量维度
        self.model_name = model_name  # 模型名

    @property
    def name(self) -> str:
        return self.model_name

    async def embed(self, texts: list[str]) -> list[list[float]]:
        result: list[list[float]] = []
        for text in texts:
            hash_bytes = hashlib.sha256(text.encode()).digest()  # 相同文本永远得到相同 32 字节摘要
            vec = [(hash_bytes[i % len(hash_bytes)] / 256.0) for i in range(self.dim)]  # 归一化到 [0,1)
            result.append(vec)
        return result

    async def embed_one(self, text: str) -> list[float]:
        vectors = await self.embed([text])
        return vectors[0] if vectors else []


# ═════════════════════════════════════════════════════════════════
# 模型 Provider 工厂（统一按配置字符串创建对应模型实例）
# ═════════════════════════════════════════════════════════════════


def create_model(provider: str, model_name: str, **kwargs: Any) -> ChatModel:
    """根据 provider 名称创建 ChatModel 实例（fake 或任意 OpenAI 兼容真实模型）。"""
    normalized = provider.strip().lower()  # 归一化大小写与空白
    if normalized == "fake":  # 离线测试模式
        return FakeChatModel(model_name=model_name)

    if normalized in PROVIDER_DEFAULT_BASE_URLS:  # 支持的所有 OpenAI 兼容厂商
        api_key = str(kwargs.get("api_key") or "").strip()  # 读取 API Key
        base_url = str(kwargs.get("base_url") or PROVIDER_DEFAULT_BASE_URLS[normalized]).strip()
        if normalized != "ollama" and not api_key:  # 除本地 Ollama 外均强制校验 API Key
            raise ValueError(
                f"Provider '{provider}' 需要配置 API Key（请设置 REPOFORGE_MODEL_API_KEY）"
            )
        return OpenAICompatibleChatModel(
            model_name=model_name,
            api_key=api_key,
            base_url=base_url,
            timeout_seconds=float(kwargs.get("timeout_seconds", 90.0)),
            max_retries=int(kwargs.get("max_retries", 3)),
            transport=kwargs.get("transport"),
        )

    raise ValueError(f"Unknown model provider: {provider}")  # 未知厂商直接 Fail-Fast 报错


def create_embedding_model(
    provider: str, model_name: str, dim: int = 1536, **kwargs: Any
) -> EmbeddingModel:
    """根据 provider 名称创建 EmbeddingModel 实例。"""
    normalized = provider.strip().lower()
    if normalized == "fake":
        return FakeEmbeddingModel(dim=dim, model_name=model_name)

    if normalized in PROVIDER_DEFAULT_BASE_URLS:
        api_key = str(kwargs.get("api_key") or "").strip()
        base_url = str(kwargs.get("base_url") or PROVIDER_DEFAULT_BASE_URLS[normalized]).strip()
        if normalized != "ollama" and not api_key:
            raise ValueError(
                f"Embedding provider '{provider}' 需要配置 API Key"
                "（请设置 REPOFORGE_EMBEDDING_API_KEY 或 REPOFORGE_MODEL_API_KEY）"
            )
        return OpenAICompatibleEmbeddingModel(
            model_name=model_name,
            api_key=api_key,
            base_url=base_url,
            dim=kwargs.get("dimensions", dim) if normalized != "ollama" else None,
            timeout_seconds=float(kwargs.get("timeout_seconds", 60.0)),
            max_retries=int(kwargs.get("max_retries", 3)),
            transport=kwargs.get("transport"),
        )

    raise ValueError(f"Unknown embedding provider: {provider}")
