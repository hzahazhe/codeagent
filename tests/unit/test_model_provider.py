"""
真实 Model Provider（OpenAI 兼容协议）单元测试 ───────────────────

使用 httpx.MockTransport 在 100% 离线环境下验证：
1. 工具名带点号（workspace.write_file <-> workspace__write_file）的双向透明映射
2. assistant.tool_calls 与 tool.tool_call_id 的完整协议序列化
3. 畸形 tool arguments 的容错解析（不崩溃，生成 parse_error 供 Harness 自纠）
4. HTTP 429 / 503 自动指数退避重试
5. SSE 流式响应增量解析
6. Embedding 批量分片与顺序还原
7. 工厂函数（deepseek / qwen / openai / ollama / fake）与缺失 Key 校验
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from repoforge_core.agents.model_provider import (
    ModelMessage,
    ModelProviderError,
    ModelRequest,
    OpenAICompatibleChatModel,
    OpenAICompatibleEmbeddingModel,
    ToolCall,
    create_embedding_model,
    create_model,
    decode_tool_name,
    encode_tool_name,
)


def test_tool_name_roundtrip() -> None:
    encoded = encode_tool_name("workspace.write_file")
    assert encoded == "workspace__write_file"
    assert decode_tool_name(encoded, {encoded: "workspace.write_file"}) == "workspace.write_file"
    assert decode_tool_name("repository__read_file") == "repository.read_file"


async def test_chat_model_tool_call_mapping_and_protocol_serialization() -> None:
    captured_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer test-key"
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_abc",
                                    "type": "function",
                                    "function": {
                                        "name": "workspace__write_file",
                                        "arguments": json.dumps(
                                            {"path": "a.py", "content": "print(1)"}
                                        ),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
            },
        )

    model = OpenAICompatibleChatModel(
        model_name="deepseek-chat",
        api_key="test-key",
        base_url="https://api.deepseek.com/v1",
        transport=httpx.MockTransport(handler),
    )

    req = ModelRequest(
        messages=[
            ModelMessage(role="system", content="你是代码助手"),
            ModelMessage(role="user", content="修复 bug"),
            ModelMessage(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_prev", name="repository.read_file", arguments={"path": "a.py"}
                    )
                ],
            ),
            ModelMessage(
                role="tool",
                content='{"ok": true}',
                name="repository.read_file",
                tool_call_id="call_prev",
            ),
        ],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "workspace.write_file",
                    "description": "写文件",
                    "parameters": {"type": "object"},
                },
            }
        ],
    )

    resp = await model.complete(req)
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].id == "call_abc"
    assert resp.tool_calls[0].name == "workspace.write_file"
    assert resp.tool_calls[0].arguments == {"path": "a.py", "content": "print(1)"}
    assert resp.tool_calls[0].parse_error is None
    assert resp.usage["total_tokens"] == 70

    sent = captured_payloads[0]
    # 发出给 API 的工具名必须不含点号
    assert sent["tools"][0]["function"]["name"] == "workspace__write_file"
    # assistant.tool_calls 与 tool.tool_call_id 严格对齐
    assert sent["messages"][2]["tool_calls"][0]["id"] == "call_prev"
    assert sent["messages"][2]["tool_calls"][0]["function"]["name"] == "repository__read_file"
    assert sent["messages"][3]["tool_call_id"] == "call_prev"


async def test_chat_model_malformed_tool_arguments_sets_parse_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_bad",
                                    "type": "function",
                                    "function": {
                                        "name": "workspace__write_file",
                                        "arguments": "{not valid json",
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"total_tokens": 30},
            },
        )

    model = OpenAICompatibleChatModel(
        model_name="qwen-plus",
        api_key="k",
        transport=httpx.MockTransport(handler),
    )
    resp = await model.complete(ModelRequest(messages=[ModelMessage(role="user", content="hi")]))
    assert resp.tool_calls[0].parse_error is not None
    assert resp.tool_calls[0].arguments == {}


async def test_chat_model_retries_on_429_and_503() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(429, text="rate limit")
        if attempts["count"] == 2:
            return httpx.Response(503, text="upstream busy")
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                "usage": {"total_tokens": 12},
            },
        )

    model = OpenAICompatibleChatModel(
        model_name="gpt-4o-mini",
        api_key="k",
        max_retries=3,
        retry_backoff_seconds=0.001,
        transport=httpx.MockTransport(handler),
    )
    resp = await model.complete(ModelRequest(messages=[ModelMessage(role="user", content="ping")]))
    assert resp.content == "ok"
    assert attempts["count"] == 3


async def test_chat_model_raises_on_400_without_retrying() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(400, text="bad request")

    model = OpenAICompatibleChatModel(
        model_name="gpt-4o-mini",
        api_key="k",
        max_retries=3,
        retry_backoff_seconds=0.001,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ModelProviderError) as exc:
        await model.complete(ModelRequest(messages=[ModelMessage(role="user", content="ping")]))
    assert exc.value.status_code == 400
    assert attempts["count"] == 1


async def test_chat_model_stream_parses_sse_chunks() -> None:
    sse_body = (
        'data: {"choices":[{"delta":{"content":"你"},"finish_reason":null}]}\n\n'
        'data: {"choices":[{"delta":{"content":"好"},"finish_reason":null}]}\n\n'
        "data: [DONE]\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_body.encode("utf-8"))

    model = OpenAICompatibleChatModel(
        model_name="deepseek-chat",
        api_key="k",
        transport=httpx.MockTransport(handler),
    )
    chunks = [
        delta
        async for delta in model.stream(
            ModelRequest(messages=[ModelMessage(role="user", content="hi")])
        )
    ]
    assert "".join(c.content for c in chunks) == "你好"
    assert chunks[-1].finish_reason == "stop"


async def test_embedding_model_batches_and_preserves_order() -> None:
    batch_sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        inputs = body["input"]
        batch_sizes.append(len(inputs))
        # 故意倒序返回 index，验证客户端按 index 正确还原顺序
        data = [
            {"index": i, "embedding": [float(len(text)), float(i)]}
            for i, text in reversed(list(enumerate(inputs)))
        ]
        return httpx.Response(200, json={"data": data})

    emb = OpenAICompatibleEmbeddingModel(
        model_name="text-embedding-v3",
        api_key="k",
        batch_size=2,
        dim=2,
        transport=httpx.MockTransport(handler),
    )
    vectors = await emb.embed(["a", "bb", "ccc"])
    assert batch_sizes == [2, 1]
    assert vectors == [[1.0, 0.0], [2.0, 1.0], [3.0, 0.0]]


def test_create_model_and_embedding_factories() -> None:
    chat = create_model("deepseek", "deepseek-chat", api_key="sk-test")
    assert isinstance(chat, OpenAICompatibleChatModel)
    assert chat.base_url == "https://api.deepseek.com/v1"

    ollama_chat = create_model("ollama", "qwen2.5-coder:7b")
    assert isinstance(ollama_chat, OpenAICompatibleChatModel)
    assert ollama_chat.base_url == "http://127.0.0.1:11434/v1"

    emb = create_embedding_model("qwen", "text-embedding-v3", api_key="sk-test", dim=1536)
    assert isinstance(emb, OpenAICompatibleEmbeddingModel)

    with pytest.raises(ValueError, match="API Key"):
        create_model("deepseek", "deepseek-chat")

    with pytest.raises(ValueError, match="Unknown model provider"):
        create_model("nonexistent", "x")
