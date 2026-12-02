import "server-only";

// FRONTEND_VERBOSE_ERRORS, resolved on the server only (R-16.10, R-99), with the same rules as the gateway
// (lmqa_models.settings.verbose_errors): always off for APP_ENV=production; otherwise the value when set; the
// default is on for APP_ENV=local and off for every other environment. Never a NEXT_PUBLIC_* variable.
type Env = Record<string, string | undefined>;

export function verboseErrorsEnabled(env: Env = process.env): boolean {
  const appEnv = (env.APP_ENV ?? "").trim().toLowerCase() || "local";
  if (appEnv === "production") return false;
  const value = (env.FRONTEND_VERBOSE_ERRORS ?? "").trim().toLowerCase();
  if (!value) return appEnv === "local";
  return !["off", "false", "0", "no"].includes(value);
}
