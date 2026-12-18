/**
 * API 客户端测试 ───────────────────────────────────────────────
 *
 * 这里测的不是"能不能发请求"，而是**错误怎么变成异常**：
 * 后端返回的错误体是 `{error: {code, message, details, request_id}}`，
 * 前端必须把它转成 `ApiClientError` 并把 code 保住——
 * 否则页面只能显示一个 "请求失败"，用户完全不知道发生了什么。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiClientError, apiDelete, apiGet, apiPost } from "./client";

const originalFetch = globalThis.fetch;

function mockFetch(response: Partial<Response> & { json?: () => Promise<unknown> }) {
  const calls: Array<{ url: string; init?: RequestInit }> = [];
  globalThis.fetch = vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url, init });
    return response as Response;
  }) as unknown as typeof fetch;
  return calls;
}

afterEach(() => {
  globalThis.fetch = originalFetch;
});

describe("apiRequest", () => {
  it("GET 会拼上 /api/v1 前缀", async () => {
    const calls = mockFetch({ ok: true, status: 200, json: async () => ({ items: [] }) });
    await apiGet("/runs");

    expect(calls[0]?.url).toBe("/api/v1/runs");
    expect(calls[0]?.init?.method).toBe("GET");
  });

  it("POST 会把 body 序列化成 JSON", async () => {
    const calls = mockFetch({ ok: true, status: 201, json: async () => ({ id: "x" }) });
    await apiPost("/repositories", { name: "demo" });

    expect(calls[0]?.init?.method).toBe("POST");
    expect(calls[0]?.init?.body).toBe(JSON.stringify({ name: "demo" }));
  });

  it("DELETE 不发送 body", async () => {
    const calls = mockFetch({ ok: true, status: 204, json: async () => ({}) });
    await apiDelete("/runs/1");
    expect(calls[0]?.init?.body).toBeUndefined();
  });
});

describe("错误映射", () => {
  it("把后端的错误信封转成 ApiClientError", async () => {
    mockFetch({
      ok: false,
      status: 404,
      statusText: "Not Found",
      json: async () => ({
        error: {
          code: "repository_not_found",
          message: "仓库不存在",
          details: { repository_id: "abc" },
          request_id: "req-1",
        },
      }),
    });

    await expect(apiGet("/repositories/abc")).rejects.toBeInstanceOf(ApiClientError);

    const error = await apiGet("/repositories/abc").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiClientError);
    const apiError = error as ApiClientError;
    expect(apiError.code).toBe("repository_not_found");
    expect(apiError.message).toBe("仓库不存在");
    expect(apiError.status).toBe(404);
    expect(apiError.requestId).toBe("req-1");
    expect(apiError.details).toEqual({ repository_id: "abc" });
  });

  it("错误体不是 JSON 时退化成 statusText，而不是再抛一次解析异常", async () => {
    // 真实场景：网关直接返回 HTML 错误页（502）
    mockFetch({
      ok: false,
      status: 502,
      statusText: "Bad Gateway",
      json: async () => {
        throw new SyntaxError("Unexpected token <");
      },
    });

    const error = (await apiGet("/runs").catch((e: unknown) => e)) as ApiClientError;
    expect(error).toBeInstanceOf(ApiClientError);
    expect(error.code).toBe("unknown_error");
    expect(error.message).toBe("Bad Gateway");
    expect(error.status).toBe(502);
  });
});
