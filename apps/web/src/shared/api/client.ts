const API_BASE = "/api/v1";

export interface ApiError {
  code: string;
  message: string;
  details?: unknown;
  requestId?: string;
  status: number;
}

export class ApiClientError extends Error {
  code: string;
  status: number;
  details?: unknown;
  requestId?: string;

  constructor(error: ApiError) {
    super(error.message);
    this.name = "ApiClientError";
    this.code = error.code;
    this.status = error.status;
    this.details = error.details;
    this.requestId = error.requestId;
  }
}

export async function apiRequest<T>(
  method: string,
  path: string,
  options?: { body?: unknown; signal?: AbortSignal },
): Promise<T> {
  const url = `${API_BASE}${path}`;
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };

  const response = await fetch(url, {
    method,
    headers,
    body: options?.body ? JSON.stringify(options.body) : undefined,
    signal: options?.signal,
    credentials: "include",
  });

  if (!response.ok) {
    const errorBody = await response.json().catch(() => ({}));
    const apiError: ApiError = {
      code: errorBody.error?.code ?? "unknown_error",
      message: errorBody.error?.message ?? response.statusText,
      details: errorBody.error?.details,
      requestId: errorBody.error?.request_id,
      status: response.status,
    };
    throw new ApiClientError(apiError);
  }

  return response.json() as Promise<T>;
}

// GET helper
export async function apiGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  return apiRequest<T>("GET", path, { signal });
}

// POST helper
export async function apiPost<T>(
  path: string,
  body: unknown,
  signal?: AbortSignal,
): Promise<T> {
  return apiRequest<T>("POST", path, { body, signal });
}

// PATCH helper
export async function apiPatch<T>(
  path: string,
  body: unknown,
  signal?: AbortSignal,
): Promise<T> {
  return apiRequest<T>("PATCH", path, { body, signal });
}

// DELETE helper
export async function apiDelete<T>(path: string, signal?: AbortSignal): Promise<T> {
  return apiRequest<T>("DELETE", path, { signal });
}