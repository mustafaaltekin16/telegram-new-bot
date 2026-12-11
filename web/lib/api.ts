// API istemcisi. Hata durumunda yalnızca ApiFailure fırlatır; ekrana ne yazılacağına errors.ts karar verir.

export type FailureKind = "http" | "network" | "timeout" | "parse";

export class ApiFailure extends Error {
  constructor(
    readonly kind: FailureKind,
    readonly status = 0,
    readonly code: string | null = null,
    readonly fields: string[] = [],
    readonly reference: string | null = null,
  ) {
    super(`api ${kind} ${status} ${code ?? ""}`.trim());
    this.name = "ApiFailure";
  }
}

const TIMEOUT_MS = 15_000;

type Options = { method?: string; body?: unknown; signal?: AbortSignal };

export async function api<T>(path: string, options: Options = {}): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS);
  const onCallerAbort = () => controller.abort();
  options.signal?.addEventListener("abort", onCallerAbort);
  const hasBody = options.body !== undefined;

  let response: Response;
  try {
    response = await fetch(`/api/v1${path}`, {
      method: options.method ?? "GET",
      credentials: "same-origin",
      cache: "no-store",
      headers: hasBody ? { "Content-Type": "application/json" } : undefined,
      body: hasBody ? JSON.stringify(options.body) : undefined,
      signal: controller.signal,
    });
  } catch (err) {
    if (options.signal?.aborted) throw err; // çağıran vazgeçti; ekrana yansımaz
    if (controller.signal.aborted) throw new ApiFailure("timeout");
    throw new ApiFailure("network");
  } finally {
    clearTimeout(timer);
    options.signal?.removeEventListener("abort", onCallerAbort);
  }

  if (response.status === 204) return undefined as T;
  let data: unknown = null;
  try {
    data = await response.json();
  } catch {
    if (response.ok) throw new ApiFailure("parse", response.status);
  }
  if (!response.ok) {
    const body = (data ?? {}) as { code?: unknown; fields?: unknown; reference?: unknown };
    throw new ApiFailure(
      "http",
      response.status,
      typeof body.code === "string" ? body.code : null,
      Array.isArray(body.fields) ? body.fields.filter((f): f is string => typeof f === "string") : [],
      typeof body.reference === "string" ? body.reference : null,
    );
  }
  return data as T;
}

export function isAbort(err: unknown): boolean {
  return err instanceof DOMException && err.name === "AbortError";
}
