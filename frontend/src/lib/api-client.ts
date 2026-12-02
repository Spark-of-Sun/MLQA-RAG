"use client";

// The only code that calls the backend from the browser (blueprint 17.3, R-82.8). Calls go through the BFF at
// /api/backend with an `openapi-fetch` client typed by the generated contract (`api-schema.d.ts`, `pnpm gen:api`).
// The BFF maps /api/backend/<path> to the gateway's /v1/<path>, so the client's paths are the contract's paths
// without the /v1 prefix. The contract types requests (paths, parameters, bodies); responses are untyped there, so
// `read<T>()` names the app type from `@/lib/types`.
import createClient, { type Middleware } from "openapi-fetch";

import type { paths } from "@/lib/api-schema";

/** The contract's paths as the browser calls them through the BFF. */
export type BffPaths = { [K in keyof paths as K extends `/v1${infer Rest}` ? Rest : never]: paths[K] };

export const BFF_BASE = "/api/backend";

/** The debugging fields of an error response (verbose bodies, or the `x-request-id` header). Shown only when verbose. */
export interface ErrorInfo {
  status?: number;
  code?: string;
  detail?: string;
  endpoint?: string;
  requestId?: string;
  exception?: { type: string; message: string };
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public info: ErrorInfo = { status },
  ) {
    super(message);
  }
}

function text(value: unknown): string | undefined {
  return typeof value === "string" && value ? value : undefined;
}

/** Read the verbose envelope (`status`, `code`, `detail`, `endpoint`, `request_id`, `exception`) of an error body. */
export function errorInfoOf(body: unknown, response: Response, endpoint?: string): ErrorInfo {
  const exception = field(body, "exception");
  const type = text(field(exception, "type"));
  const status = field(body, "status");
  return {
    status: typeof status === "number" ? status : response.status,
    code: text(field(body, "code")) ?? text(field(body, "error")),
    detail: text(field(body, "detail")),
    endpoint: text(field(body, "endpoint")) ?? endpoint,
    requestId: text(field(body, "request_id")) ?? text(response.headers.get("x-request-id")),
    exception: type ? { type, message: text(field(exception, "message")) ?? "" } : undefined,
  };
}

function detailOf(body: unknown, status: number): string {
  if (body && typeof body === "object" && "detail" in body) {
    const detail = body.detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) return "Please check the form and try again.";
  }
  return `Request failed (${status}).`;
}

export const ACR_PASSKEY = "urn:lmqa:acr:passkey";
export const ACR_MFA = "urn:lmqa:acr:mfa";
// Mirrors gateway.trust.step_up_challenge: `passkey` and `webauthn_mfa` (phishing-resistant) ask for a passkey.
const ACR = /^urn:lmqa:acr:[a-z_]+$/;

function field(body: unknown, name: string): unknown {
  return body && typeof body === "object" && name in body ? (body as Record<string, unknown>)[name] : undefined;
}

export interface StepUp {
  acr: string;
  maxAge: number;
}

/**
 * Read an RFC 9470 step-up challenge (task 5.13). The gateway's 401 body carries `required_strength` and `max_age`.
 * A phishing-resistant strength asks for a passkey, `otp_mfa` (or `password`) for MFA, and an unknown one for a
 * passkey, the strongest. A body without the fields falls back to the `WWW-Authenticate` header, then to a passkey
 * with `max_age=0`, the values used before the body had them.
 */
export function readStepUp(body: unknown, header: string): StepUp {
  const strength = field(body, "required_strength");
  const headerAcr = /acr_values="([^"]*)"/.exec(header)?.[1];
  let acr = ACR_PASSKEY;
  if (typeof strength === "string") {
    acr = strength === "otp_mfa" || strength === "password" ? ACR_MFA : ACR_PASSKEY;
  } else if (headerAcr && ACR.test(headerAcr)) {
    acr = headerAcr;
  }
  const bodyAge = field(body, "max_age");
  const headerAge = /max_age=(\d+)/.exec(header)?.[1];
  let maxAge = 0;
  if (typeof bodyAge === "number" && Number.isSafeInteger(bodyAge) && bodyAge >= 0) maxAge = bodyAge;
  else if (headerAge) maxAge = Number(headerAge);
  return { acr, maxAge };
}

/**
 * The sign-in URL that answers a step-up challenge. `prompt=login` keeps the fresh sign-in that the old `max_age=0`
 * request forced, so a recent but too-weak sign-in is never silently reused.
 */
export function stepUpLoginUrl(returnTo: string, step: StepUp): string {
  const query = new URLSearchParams({
    returnTo,
    max_age: String(step.maxAge),
    acr_values: step.acr,
    prompt: "login",
    scope: "openid profile email step_up",
  });
  return `/auth/login?${query.toString()}`;
}

// A step-up sign-in is tried once. The mark (sessionStorage, this tab) lives as long as that sign-in counts as fresh
// (`max_age`, at least 60 s); a second challenge for the same factor inside that window means the sign-in could not
// provide it (for example no passkey), so the user sees an error instead of another sign-in.
const STEP_UP_MARK = "lmqa:step-up";

export function stepUpMark(step: StepUp, now: number): string {
  return JSON.stringify({ acr: step.acr, until: now + Math.max(step.maxAge, 60) * 1000 });
}

export function isRepeatStepUp(mark: string | null, step: StepUp, now: number): boolean {
  if (!mark) return false;
  try {
    const { acr, until } = JSON.parse(mark) as { acr?: unknown; until?: unknown };
    return acr === step.acr && typeof until === "number" && now <= until;
  } catch {
    return false;
  }
}

export function stepUpFailedMessage(step: StepUp): string {
  return step.acr === ACR_MFA
    ? "This action needs a recent sign-in with a second factor (MFA). Signing in again did not provide one, so it was not retried."
    : "This action needs a passkey sign-in. Signing in again did not use a passkey, so it was not retried. Sign in with a passkey and try again.";
}

function storage(): Storage | null {
  try {
    return window.sessionStorage;
  } catch {
    return null;
  }
}

function endpointOf(request: Request): string {
  return `${request.method} ${new URL(request.url).pathname}`;
}

/** Same handling as before the typed client: step-up and expired sessions sign in again; other errors throw. */
const errors: Middleware = {
  async onResponse({ request, response }) {
    if (response.status === 401) {
      const challenge = response.headers.get("www-authenticate") ?? "";
      const back = window.location.pathname;
      if (challenge.includes("insufficient_user_authentication")) {
        const body: unknown = await response.clone().json().catch(() => null);
        const step = readStepUp(body, challenge);
        const store = storage();
        const now = Date.now();
        if (isRepeatStepUp(store?.getItem(STEP_UP_MARK) ?? null, step, now)) {
          throw new ApiError(401, stepUpFailedMessage(step), errorInfoOf(body, response, endpointOf(request)));
        }
        store?.setItem(STEP_UP_MARK, stepUpMark(step, now));
        window.location.href = stepUpLoginUrl(back, step);
        throw new ApiError(401, step.acr === ACR_MFA
          ? "This action needs a fresh sign-in…"
          : "This action needs a fresh passkey sign-in…");
      }
      window.location.href = `/auth/login?returnTo=${encodeURIComponent(back)}`;
      throw new ApiError(401, "Your session has ended. Signing you in again…");
    }
    if (!response.ok) {
      const parsed: unknown = await response.clone().json().catch(() => null);
      throw new ApiError(response.status, detailOf(parsed, response.status), errorInfoOf(parsed, response, endpointOf(request)));
    }
    return undefined;
  },
};

/** The typed client. Every error response throws an `ApiError` (or redirects to sign-in) before it returns. */
export const gateway = createClient<BffPaths>({ baseUrl: BFF_BASE });
gateway.use(errors);

/** The typed client without error handling, for streams whose caller reads the status itself. */
export const gatewayStream = createClient<BffPaths>({ baseUrl: BFF_BASE });

/** The parsed body of a successful call (`undefined` for 204) as the app type `T`. */
export async function read<T>(call: Promise<{ data?: unknown; response: Response }>): Promise<T> {
  const { data, response } = await call;
  if (!response.ok) throw new ApiError(response.status, `Request failed (${response.status}).`);
  return data as T;
}

type Method = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
type UntypedRequest = (method: Method, url: string, init?: { body?: unknown }) => Promise<{ data?: unknown; response: Response }>;

function call<T>(method: Method, path: string, body?: unknown): Promise<T> {
  const request = gateway.request as unknown as UntypedRequest;
  return read<T>(request(method, `/${path.replace(/^\//, "")}`, body === undefined ? undefined : { body }));
}

/**
 * Path-string calls over the same client and error handling, for routes the generated contract does not list yet.
 * Prefer `read(gateway.GET(...))`, which checks paths, parameters and bodies against the contract.
 */
export const api = {
  get: <T>(path: string) => call<T>("GET", path),
  post: <T>(path: string, body?: unknown) => call<T>("POST", path, body ?? {}),
  put: <T>(path: string, body: unknown) => call<T>("PUT", path, body),
  patch: <T>(path: string, body: unknown) => call<T>("PATCH", path, body),
  del: <T = void>(path: string, body?: unknown) => call<T>("DELETE", path, body),
  upload: <T>(path: string, form: FormData) => call<T>("POST", path, form),
};

/** Tell other components (the chat list) that chats were created, renamed or deleted. */
export const CHATS_CHANGED = "lmqa:chats-changed";
export function notifyChatsChanged() {
  window.dispatchEvent(new Event(CHATS_CHANGED));
}

export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong.";
}

/** An error to show: the `errorMessage` text plus the debugging fields that `<ErrorAlert>` shows when verbose. */
export interface Failure {
  message: string;
  info?: ErrorInfo;
}

export function failure(error: unknown, prefix?: string): Failure {
  const message = errorMessage(error);
  return { message: prefix ? `${prefix}: ${message}` : message, info: error instanceof ApiError ? error.info : undefined };
}
