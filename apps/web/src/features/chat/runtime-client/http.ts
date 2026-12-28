import { z } from "zod";

import {
  resolveRuntimeConnection,
  assertRuntimeRequestContext,
  type RuntimeConnection,
  type RuntimeRequestContext,
} from "../runtimeEndpoint";

export type RuntimeResponseParser<Result> = {
  parse(input: unknown): Result;
};

export function runtimeParser<Result>(
  parse: (input: unknown) => Result,
): RuntimeResponseParser<Result> {
  return { parse };
}

const runtimeErrorSchema = z
  .object({
    detail: z
      .union([z.string(), z.object({ error: z.object({ code: z.string() }) })])
      .optional(),
  })
  .passthrough();

export const mutationReceiptSchema = z.object({}).passthrough();

export interface RuntimeRequestInit extends RequestInit {
  timeoutMs?: number;
  expectedContext?: RuntimeRequestContext;
}

export class RuntimeRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "RuntimeRequestError";
  }
}

export async function requestRuntime<Result>(
  path: string,
  parser: RuntimeResponseParser<Result>,
  init?: RuntimeRequestInit,
): Promise<Result> {
  const {
    timeoutMs = 8_000,
    signal: callerSignal,
    expectedContext,
    ...requestInit
  } = init ?? {};
  const connection = await waitForRuntimeConnection(callerSignal);
  if (expectedContext) assertRuntimeRequestContext(expectedContext, connection);
  const controller = new AbortController();
  let timedOut = false;
  const aborted = new Promise<never>((_resolve, reject) => {
    controller.signal.addEventListener(
      "abort",
      () => reject(abortReason(controller.signal)),
      { once: true },
    );
  });
  const abortFromCaller = () => controller.abort(callerSignal?.reason);
  if (callerSignal?.aborted) abortFromCaller();
  else callerSignal?.addEventListener("abort", abortFromCaller, { once: true });
  const timer = window.setTimeout(() => {
    timedOut = true;
    controller.abort(
      new DOMException("Runtime request timed out", "TimeoutError"),
    );
  }, timeoutMs);
  try {
    return await Promise.race([
      performRuntimeRequest(
        connection,
        path,
        parser,
        requestInit,
        controller.signal,
        expectedContext,
      ),
      aborted,
    ]);
  } catch (error: unknown) {
    if (timedOut)
      throw new Error(`Runtime 请求超时：${path}`, { cause: error });
    throw error;
  } finally {
    window.clearTimeout(timer);
    callerSignal?.removeEventListener("abort", abortFromCaller);
  }
}

async function waitForRuntimeConnection(
  signal: AbortSignal | null | undefined,
): Promise<RuntimeConnection> {
  if (signal?.aborted) throw abortReason(signal);
  const resolution = resolveRuntimeConnection();
  if (!signal) return resolution;

  let abortListener: (() => void) | undefined;
  const cancelled = new Promise<never>((_resolve, reject) => {
    abortListener = () => reject(abortReason(signal));
    signal.addEventListener("abort", abortListener, { once: true });
  });
  try {
    return await Promise.race([resolution, cancelled]);
  } finally {
    if (abortListener) signal.removeEventListener("abort", abortListener);
  }
}

async function performRuntimeRequest<Result>(
  connection: RuntimeConnection,
  path: string,
  parser: RuntimeResponseParser<Result>,
  init: RequestInit,
  signal: AbortSignal,
  expectedContext?: RuntimeRequestContext,
): Promise<Result> {
  if (signal.aborted) throw abortReason(signal);
  if (expectedContext) assertRuntimeRequestContext(expectedContext, connection);
  const headers = new Headers(init.headers);
  if (!headers.has("Content-Type"))
    headers.set("Content-Type", "application/json");
  if (connection.token && !headers.has("Authorization")) {
    headers.set("Authorization", `Bearer ${connection.token}`);
  }
  const response = await fetch(`${connection.baseUrl}${path}`, {
    ...init,
    signal,
    headers,
  });
  const payload = await readJson(response);
  if (expectedContext) assertRuntimeRequestContext(expectedContext);
  if (!response.ok) {
    const detail = runtimeErrorSchema.safeParse(payload);
    const value = detail.success ? detail.data.detail : undefined;
    let message = `Runtime request failed (${response.status})`;
    if (typeof value === "string") message = value;
    else if (value?.error.code === "channel_secure_store_unavailable")
      message =
        "运行后端的设备尚未配置或解锁安全凭据库，暂时无法绑定微信。请先配置后端凭据库，再重试。";
    else if (value?.error.code === "channel_provider_unavailable")
      message = "微信授权服务暂时不可用，请稍后重试。";
    throw new RuntimeRequestError(message, response.status);
  }
  try {
    return parser.parse(payload);
  } catch (error: unknown) {
    throw new Error(`Runtime 返回了无效响应：${path}`, { cause: error });
  }
}

function abortReason(signal: AbortSignal): Error {
  const reason: unknown = signal.reason;
  if (reason instanceof DOMException || reason instanceof Error) return reason;
  if (reason && typeof reason === "object") {
    const candidate = reason as { message?: unknown; name?: unknown };
    if (
      typeof candidate.message === "string" &&
      typeof candidate.name === "string"
    )
      return new DOMException(candidate.message, candidate.name);
  }
  return new DOMException("Runtime request aborted", "AbortError");
}

async function readJson(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text) return {};
  try {
    return JSON.parse(text) as unknown;
  } catch (error: unknown) {
    if (!response.ok) return {};
    throw new Error(`Runtime 返回了非 JSON 响应 (${response.status})`, {
      cause: error,
    });
  }
}

export const LIBRARY_IMAGE_LIMIT = 5 * 1024 * 1024;

/** The caller resolves the scoped path and owns the returned object URL. */
export async function requestLibraryImage(
  context: RuntimeRequestContext,
  path: string,
  kind: "photo" | "sticker",
  signal?: AbortSignal,
  timeoutMs = 8_000,
): Promise<string> {
  signal?.throwIfAborted();
  assertRuntimeRequestContext(context);
  const label = kind === "photo" ? "照片" : "表情图片";
  const { baseUrl, token } = context.connection;
  const controller = new AbortController();
  const abort = () => controller.abort(signal?.reason);
  signal?.addEventListener("abort", abort, { once: true });
  const timeout = new DOMException("Image request timed out", "TimeoutError");
  const timer = window.setTimeout(() => controller.abort(timeout), timeoutMs);
  try {
    const response = await fetch(baseUrl + path, {
      method: "GET",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      cache: "no-store",
      signal: controller.signal,
    });
    controller.signal.throwIfAborted();
    assertRuntimeRequestContext(context);
    if (!response.ok) throw new Error(`获取${label}失败 (${response.status})`);
    const type = response.headers.get("Content-Type")?.split(";")[0]?.trim();
    if (kind === "photo" && type !== "image/png" && type !== "image/jpeg")
      throw new Error(`照片格式错误 (${type || "缺失"})，仅支持 PNG/JPEG`);
    if (kind === "sticker" && type && type !== "image/png")
      throw new Error(`表情图片类型错误 (${type})，仅支持 PNG`);
    const tooLarge = `${label}体积超出上限（最大支持 5MB）`;
    if (Number(response.headers.get("Content-Length")) > LIBRARY_IMAGE_LIMIT)
      throw new Error(tooLarge);
    if (!response.body) throw new Error("响应体为空");
    const reader = response.body.getReader();
    const chunks: ArrayBuffer[] = [];
    let total = 0;
    try {
      while (true) {
        const { done, value } = await reader.read();
        controller.signal.throwIfAborted();
        if (done) break;
        total += value.byteLength;
        if (total > LIBRARY_IMAGE_LIMIT) throw new Error(tooLarge);
        if (value.byteLength) chunks.push(new Uint8Array(value).buffer);
      }
    } catch (error) {
      void reader.cancel(error).catch(() => undefined);
      throw error;
    } finally {
      reader.releaseLock();
    }
    if (!total) throw new Error(`${label}为空`);
    assertRuntimeRequestContext(context);
    return URL.createObjectURL(new Blob(chunks, { type: type ?? "" }));
  } catch (error) {
    if (controller.signal.reason === timeout)
      throw new Error(`${label}请求超时`, { cause: error });
    throw error;
  } finally {
    controller.abort();
    window.clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
  }
}
