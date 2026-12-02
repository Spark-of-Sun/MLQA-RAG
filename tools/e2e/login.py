"""Headless real-login checks through Auth0 Universal Login (local/testing only).

    uv run python tools/e2e/login.py login  --role superadmin [--fresh]   # sign in, save the session
    uv run python tools/e2e/login.py claims --role superadmin             # NAMES of the BFF token's claims
    uv run python tools/e2e/login.py org-code                             # repro: Generate code as Super Admin
    uv run python tools/e2e/login.py flow                                 # whole onboarding flow, 3 accounts
    uv run python tools/e2e/login.py ask-doc                              # admin uploads a document; both ask

Roles: superadmin | admin | member. Credentials come from `.env` (TEST_USER_<ROLE>_EMAIL / _PASSWORD, created by
tools/e2e/test_users.py) and are never printed. Sessions are saved as Playwright storage state in
`data/e2e/<role>.json` (gitignored, mode 600) and reused while `/api/backend/me` answers 200. Every `/api/backend/*`
response is recorded (method, path, status; `detail`/`error` and `WWW-Authenticate` for 4xx) and printed, and written
to `data/e2e/<command>-<time>.jsonl`. Response bodies are never printed otherwise (a new code is a secret).

`claims` reads the dev-only route `/api/dev/token-claims` (frontend/src/app/api/dev/token-claims/route.ts), which
answers 404 unless APP_ENV=local and returns claim names, presence booleans and ages in seconds only.

Needs the app at APP_BASE_URL (`make start`) and Chromium for Playwright (`uv run playwright install chromium`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from playwright.sync_api import BrowserContext, Page, Response, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from lmqa_models.envfile import ROOT, merged_env

STATE = ROOT / "data" / "e2e"
ROLES = ("superadmin", "admin", "member")
CONNECTION = "lmqa-dev-users"
ORG_NAME = "TestOrg E2E"
WORKSPACE_NAME = "E2E Workspace"
QUESTION = "What is the limitation period for a breach of contract claim?"

# Redaction for everything the harness prints or writes. Playwright's errors carry a call log with the request
# headers, session cookie included, so header values, cookie pairs, bearer tokens, JWTs and long opaque strings go.
_SECRET_HEADER = re.compile(
    r"(?im)\b((?:set-)?cookie|authorization|proxy-authorization|x-[\w-]*token)(\s*[:=]\s*).*$"
)
_SECRET_PAIR = re.compile(
    r"(?i)\b([\w.-]*(?:session|token|sid|auth|csrf|code_verifier)[\w.-]*)=[^;\s\"'&,]+"
)
_SECRET_VALUE = re.compile(
    r"Bearer\s+\S+|eyJ[\w-]+\.[\w-]+(?:\.[\w-]*)*|AIza[\w-]{20,}|AQ\.[\w-]{20,}|(?<![\w-])[A-Za-z0-9_-]{40,}"
)


def redact(text: str) -> str:
    """`text` with header values, cookie pairs and token-looking values replaced by `<redacted>`."""
    text = _SECRET_HEADER.sub(r"\1\2<redacted>", str(text))
    text = _SECRET_PAIR.sub(r"\1=<redacted>", text)
    return _SECRET_VALUE.sub("<redacted>", text)


def _scrub(value: Any) -> Any:
    """`value` with `redact` applied to every string inside it (keys included)."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {_scrub(k): _scrub(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_scrub(v) for v in value]
    return value


class Recorder:
    """Every /api/backend/* response: method, path, status, and for 4xx `detail`/`error`/`WWW-Authenticate`."""

    def __init__(self, label: str) -> None:
        STATE.mkdir(parents=True, exist_ok=True)
        os.chmod(STATE, 0o700)
        self.rows: list[dict[str, Any]] = []
        self.file = STATE / f"{label}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
        self.captured: dict[
            str, Any
        ] = {}  # in-memory only (for example a new code for the next step)

    def attach(self, page: Page, role: str) -> None:
        page.on("response", lambda response: self._on_response(response, role))

    def _on_response(self, response: Response, role: str) -> None:
        path = urlparse(response.url).path
        if not path.startswith("/api/backend/"):
            return
        method = response.request.method
        row: dict[str, Any] = {
            "role": role,
            "method": method,
            "path": path,
            "status": response.status,
        }
        body: Any = None
        try:
            if "json" in (response.headers.get("content-type") or ""):
                body = response.json()
        except Exception:
            body = None
        if 400 <= response.status < 500:
            if isinstance(body, dict):
                row.update(
                    {
                        k: body[k]
                        for k in ("detail", "error", "required_strength", "max_age")
                        if k in body
                    }
                )
            if challenge := response.headers.get("www-authenticate"):
                row["www_authenticate"] = challenge
        if (
            response.ok
            and method == "POST"
            and isinstance(body, dict)
            and isinstance(body.get("code"), str)
        ):
            # Generate (`.../code`) and rotate (`.../code/rotate`) both return the new code (§15.4, §15.6).
            self.captured[path.removesuffix("/rotate")] = body["code"]  # never printed or written
        self.note(row)

    def note(self, row: dict[str, Any]) -> None:
        """Print and append one row (metadata only: statuses, counts, model names; never answer or document text)."""
        row = _scrub(row)
        self.rows.append(row)
        print("  " + json.dumps(row), flush=True)
        with self.file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({**row, "t": round(time.time(), 3)}) + "\n")


def _env() -> dict[str, str]:
    env = merged_env()
    env.setdefault("APP_BASE_URL", "http://localhost:3000")
    env["APP_BASE_URL"] = env["APP_BASE_URL"].rstrip("/")
    return env


def _credentials(env: dict[str, str], role: str) -> tuple[str, str]:
    email = env.get(f"TEST_USER_{role.upper()}_EMAIL")
    password = env.get(f"TEST_USER_{role.upper()}_PASSWORD")
    if not email or not password:
        raise SystemExit(
            f"TEST_USER_{role.upper()}_EMAIL/_PASSWORD are not set in .env (run tools/e2e/test_users.py)"
        )
    return email, password


def _state_file(role: str) -> Path:
    return STATE / f"{role}.json"


def _save_state(context: BrowserContext, role: str) -> None:
    path = _state_file(role)
    context.storage_state(path=str(path))
    os.chmod(path, 0o600)


def _visible(page: Page, selector: str) -> bool:
    try:
        return page.locator(selector).first.is_visible()
    except Exception:
        return False


def _submit(page: Page) -> None:
    for selector in (
        'button[type="submit"][name="action"][value="default"]',
        'button[type="submit"][data-action-button-primary="true"]',
        'button[type="submit"]',
    ):
        if _visible(page, selector):
            page.locator(selector).first.click()
            return
    page.keyboard.press("Enter")


def universal_login(  # noqa: C901, PLR0912, PLR0915 - one loop over the Universal Login screens
    page: Page, env: dict[str, str], role: str, *, timeout: float = 60
) -> None:
    """Complete Auth0 Universal Login as `role` until the browser is back at APP_BASE_URL."""
    email, password = _credentials(env, role)
    app = env["APP_BASE_URL"]
    deadline = time.time() + timeout
    seen: list[str] = []
    while time.time() < deadline:
        if (
            seen.count("password") + seen.count("identifier+password") >= 1
            and _visible(page, 'input[name="password"]')
            and page.get_by_text(re.compile("wrong|incorrect|blocked", re.IGNORECASE)).count()
        ):
            # Never retry a password: a second wrong one counts towards Auth0's brute-force block (10 attempts).
            _shot(page, f"login-rejected-{role}")
            raise SystemExit(f"Universal Login rejected the password for {role} (steps: {seen})")
        page.wait_for_load_state("domcontentloaded")
        if page.url.startswith(app) and "/auth/" not in page.url:
            return
        if page.url.startswith(app):  # /auth/login or /auth/callback in flight
            page.wait_for_timeout(300)
            continue
        error = page.locator('[id^="error-element"], .ulp-input-error-message, #prompt-alert').first
        if _visible(page, '[id^="error-element"], .ulp-input-error-message, #prompt-alert'):
            text = (error.inner_text() or "").strip()
            if text:
                _shot(page, f"login-error-{role}")
                raise SystemExit(f"Universal Login error for {role}: {text}")
        step = None
        user_box = page.locator('input[name="username"], input#username, input[name="email"]').first
        if (
            _visible(page, 'input[name="username"], input#username, input[name="email"]')
            and not user_box.input_value()
        ):
            user_box.fill(email)
            step = "identifier"
            if _visible(page, 'input[name="password"]'):
                page.locator('input[name="password"]').first.fill(password)
                step = "identifier+password"
            _submit(page)
        elif _visible(page, 'input[name="password"]'):
            if "password" in seen or "identifier+password" in seen:
                page.wait_for_timeout(500)  # never submit a password twice (brute-force protection)
                continue
            page.locator('input[name="password"]').first.fill(password)
            step = "password"
            _submit(page)
        elif _visible(page, 'button[value="accept"]'):
            step = "consent"
            page.locator('button[value="accept"]').first.click()
        else:
            for text in (
                "Remind me later",
                "Not now",
                "Skip",
                "Continue without passkey",
                "Continue with password",
                "Use password",
                "Try another method",
            ):
                button = page.get_by_role("button", name=re.compile(text, re.IGNORECASE))
                link = page.get_by_role("link", name=re.compile(text, re.IGNORECASE))
                target = button if button.count() else link
                if target.count() and target.first.is_visible():
                    step = text
                    target.first.click()
                    break
        if step:
            seen.append(step)
            page.wait_for_timeout(800)
        else:
            page.wait_for_timeout(500)
    _shot(page, f"login-stuck-{role}")
    raise SystemExit(
        f"Universal Login did not return to the app for {role} (steps: {seen}, at {urlparse(page.url).path})"
    )


def _shot(page: Page, name: str) -> None:
    path = STATE / f"{name}.png"
    try:
        page.screenshot(path=str(path), full_page=True)
        os.chmod(path, 0o600)
        print(f"  screenshot: {path.relative_to(ROOT)}", file=sys.stderr)
    except Exception as exc:
        print(f"  screenshot failed: {type(exc).__name__}", file=sys.stderr)


def _me(context: BrowserContext, env: dict[str, str]) -> tuple[int, dict[str, Any] | None]:
    resp = context.request.get(f"{env['APP_BASE_URL']}/api/backend/me", max_redirects=0)
    return resp.status, (resp.json() if resp.ok else None)


def _pin_connection(context: BrowserContext, env: dict[str, str]) -> None:
    """Send every /auth/login (including the app's step-up redirect) with `connection=lmqa-dev-users`.

    The BFF client also has `Username-Password-Authentication` enabled, and Universal Login sends a password to that
    default directory, where the test accounts do not exist. The SDK forwards `connection` to /authorize."""

    def handle(route: Any) -> None:
        url = route.request.url
        if "connection=" in url:
            route.continue_()
            return
        route.fulfill(
            status=302,
            headers={"location": url + ("&" if "?" in url else "?") + f"connection={CONNECTION}"},
        )

    context.route(re.compile(re.escape(env["APP_BASE_URL"]) + r"/auth/login(\?.*)?$"), handle)


def session(
    browser: Any, env: dict[str, str], role: str, rec: Recorder, *, fresh: bool = False
) -> tuple[BrowserContext, Page]:
    """A signed-in context for `role`: the saved storage state when it still works, else a real login."""
    path = _state_file(role)
    context = browser.new_context(storage_state=str(path) if path.is_file() and not fresh else None)
    _pin_connection(context, env)
    page = context.new_page()
    rec.attach(page, role)
    status, _ = _me(context, env)
    if status == 200 and not fresh:
        print(f"[{role}] reused saved session")
        return context, page
    print(f"[{role}] signing in through Universal Login")
    page.goto(f"{env['APP_BASE_URL']}/auth/login?returnTo=/home")
    universal_login(page, env, role)
    status, _ = _me(context, env)
    if status != 200:
        raise SystemExit(f"[{role}] signed in, but /api/backend/me answered {status}")
    _save_state(context, role)
    print(f"[{role}] signed in; session saved to {path.relative_to(ROOT)}")
    return context, page


def membership(context: BrowserContext, env: dict[str, str]) -> dict[str, Any] | None:
    _, me = _me(context, env)
    return (me or {}).get("membership")


def print_claims(context: BrowserContext, env: dict[str, str], role: str) -> dict[str, Any] | None:
    resp = context.request.get(f"{env['APP_BASE_URL']}/api/dev/token-claims")
    if not resp.ok:
        print(
            f"[{role}] /api/dev/token-claims answered {resp.status} (dev-only; APP_ENV must be local)"
        )
        return None
    info = resp.json()
    print(f"[{role}] access-token claim names: {', '.join(info['names'])}")
    print(
        f"[{role}] namespace auth_time present={info['namespace_auth_time_present']} "
        f"standard auth_time present={info['auth_time_present']} auth_time age={info['auth_time_age_seconds']}s "
        f"iat age={info['iat_age_seconds']}s expires in={info['expires_in_seconds']}s"
    )
    return info


def click_with_step_up(
    page: Page,
    env: dict[str, str],
    role: str,
    click: Callable[[], None],
    matches: Callable[[str], bool],
) -> int:
    """Click, wait for the matching POST; on a step-up redirect sign in again (fresh) and click once more."""
    status = 0
    for attempt in (1, 2):
        with page.expect_response(
            lambda r: matches(urlparse(r.url).path) and r.request.method == "POST", timeout=20_000
        ) as info:
            click()
        status = info.value.status
        if status != 401:
            return status
        try:
            page.wait_for_url(
                lambda u: not u.startswith(env["APP_BASE_URL"]) or "/auth/login" in u, timeout=5_000
            )
        except PlaywrightTimeout:
            print(
                f"[{role}] 401 without a step-up redirect (attempt {attempt}); the page shows: "
                f"{_alert_text(page)}"
            )
            return status
        if attempt == 2:
            break
        print(f"[{role}] step-up redirect (attempt {attempt}): fresh sign-in")
        universal_login(page, env, role)
        page.wait_for_load_state("networkidle")
        _save_state(page.context, role)
        print_claims(page.context, env, role)
    return status


def _alert_text(page: Page) -> str:
    alert = page.locator('[role="alert"]')
    return alert.first.inner_text().strip() if alert.count() else "(no alert)"


def ensure_org(page: Page, env: dict[str, str]) -> None:
    m = membership(page.context, env)
    if m is not None:
        print(f"[superadmin] membership: role={m.get('role')} status={m.get('status')}")
        return
    print("[superadmin] no organization: onboarding -> Create an organization")
    page.goto(f"{env['APP_BASE_URL']}/onboarding")
    page.get_by_role("button", name=re.compile("Create an organization")).click()
    page.locator("#org-name").fill(ORG_NAME)
    with page.expect_response(
        lambda r: urlparse(r.url).path == "/api/backend/onboarding/organization"
    ):
        page.get_by_role("button", name="Create organization").click()
    page.wait_for_url(re.compile(r"/home"), timeout=30_000)
    m = membership(page.context, env)
    print(
        f"[superadmin] membership after onboarding: {None if m is None else (m.get('role'), m.get('status'))}"
    )


def generate_code(page: Page, env: dict[str, str], role: str, kind: str) -> int:
    url, api_path = (
        ("/manage-admins", "/api/backend/org/code")
        if kind == "org"
        else ("/manage-tenants", "/api/backend/workspace/code")
    )
    page.goto(f"{env['APP_BASE_URL']}{url}")
    page.wait_for_load_state("networkidle")
    button = page.get_by_role("button", name=re.compile(r"^(Generate code|Rotate code)$"))

    def click() -> None:
        if page.url.split("?")[0] != f"{env['APP_BASE_URL']}{url}":
            page.goto(f"{env['APP_BASE_URL']}{url}")
            page.wait_for_load_state("networkidle")
        button.first.click()

    status = click_with_step_up(
        page, env, role, click, lambda path: path.removesuffix("/rotate") == api_path
    )
    print(f"[{role}] POST {api_path} -> {status}")
    return status


def approve(page: Page, env: dict[str, str], role: str, kind: str, email: str) -> int:
    url, prefix = (
        ("/manage-admins", "/api/backend/org/admins/")
        if kind == "admin"
        else ("/manage-tenants", "/api/backend/workspace/tenants/")
    )

    def click() -> None:
        if page.url.split("?")[0] != f"{env['APP_BASE_URL']}{url}":
            page.goto(f"{env['APP_BASE_URL']}{url}")
        page.wait_for_load_state("networkidle")
        row = page.locator("tr", has_text=email)
        row.get_by_role("button", name=re.compile(r"^Approve$")).first.click()

    page.goto(f"{env['APP_BASE_URL']}{url}")
    status = click_with_step_up(
        page,
        env,
        role,
        click,
        lambda path: path.startswith(prefix) and path.endswith("/approve"),
    )
    print(f"[{role}] approve {kind} -> {status}")
    return status


def join(page: Page, env: dict[str, str], role: str, kind: str, code: str) -> int:
    page.goto(f"{env['APP_BASE_URL']}/onboarding")
    page.wait_for_load_state("networkidle")
    if kind == "admin":
        page.get_by_role("button", name=re.compile("Join as an admin")).click()
        page.locator("#code").fill(code)
        page.locator("#ws-name").fill(WORKSPACE_NAME)
        with page.expect_response(
            lambda r: urlparse(r.url).path == "/api/backend/onboarding/join-admin"
        ) as info:
            page.get_by_role("button", name="Send request").click()
        status = info.value.status
    else:
        page.get_by_role("button", name=re.compile("Join a workspace")).click()
        page.locator("#code").fill(code)
        with page.expect_response(
            lambda r: urlparse(r.url).path == "/api/backend/onboarding/join-tenant/preview"
        ) as info:
            page.get_by_role("button", name="Continue").click()
        if info.value.status != 200:
            return info.value.status
        with page.expect_response(
            lambda r: urlparse(r.url).path == "/api/backend/onboarding/join-tenant"
        ) as info:
            page.get_by_role("button", name="Request to join").click()
        status = info.value.status
    print(f"[{role}] join as {kind} -> {status}")
    return status


def ask(page: Page, env: dict[str, str], role: str) -> int:
    page.goto(f"{env['APP_BASE_URL']}/chat")
    page.wait_for_load_state("networkidle")
    box = page.locator("textarea").first
    box.fill(QUESTION)
    with page.expect_response(
        lambda r: (
            r.request.method == "POST"
            and urlparse(r.url).path.startswith("/api/backend/")
            and ("quer" in r.url or "chat" in r.url or "ask" in r.url)
        ),
        timeout=30_000,
    ) as info:
        box.press("Enter")
    status = info.value.status
    page.wait_for_timeout(15_000)  # let the answer stream; its requests are recorded
    print(f"[{role}] ask -> {status}")
    return status


def _check(step: str, status: int, ok: set[int]) -> None:
    if status not in ok:
        raise SystemExit(f"FLOW STOPPED at '{step}': HTTP {status}")
    print(f"STEP OK  {step}: {status}")


# ---------------------------------------------------------------------------------------------- ask-doc
# The admin uploads one fictional text document through the BFF (`POST /api/backend/documents`, the one-step upload
# while `object_store` is off), waits until it is indexed, and then the member and the admin each ask one question it
# answers. Visibility is `private` only while `workspace_visibility` and `named_shares` are off (db/policies/
# 11_access.sql rules 1-8; ingestion/documents.py), so the member is expected not to see the admin's document.
# Recorded: HTTP statuses, document status and lifecycle (API and DB row), the answer outcome and sentence counts, the
# V-check that removed each sentence, and from data/e2e/app.log the Gemini calls (model, method, status) and any
# local model load. No answer or document text is printed.
FIXTURE = STATE / "fixtures" / "tenancy-agreement.txt"
DOC_TITLE = "E2E Tenancy Agreement"
DOC_QUESTION = "What is the notice period?"
APP_LOG = STATE / "app.log"
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_GEMINI = re.compile(
    r"HTTP Request: POST https://generativelanguage\.googleapis\.com/\S*?/models/"
    r'(?P<model>[^:/?" ]+):(?P<method>\w+)\S* "HTTP/[\d.]+ (?P<status>\d{3})'
)
_LOCAL_MODEL = re.compile(
    r"loading local embedding model|loading re-ranker|NLI model loaded|fastembed|onnxruntime|CrossEncoder"
    r"|sentence_transformers",
    re.IGNORECASE,
)
_PROBLEM = re.compile(r"\b(WARNING|ERROR)\b\s+(?P<logger>[\w.]+):\s*(?P<msg>.*)")
_STARTUP = "V6 by LLM entailment"  # gateway_inprocess.entailment logs it once per process start


def _clip(text: str, n: int = 200) -> str:
    text = " ".join(redact(str(text)).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _log_offset() -> int:
    return APP_LOG.stat().st_size if APP_LOG.is_file() else 0


def _log_since(offset: int) -> list[str]:
    if not APP_LOG.is_file():
        return []
    with APP_LOG.open("rb") as fh:
        fh.seek(offset)
        return [_ANSI.sub("", line) for line in fh.read().decode("utf-8", "replace").splitlines()]


def _gemini_calls(lines: list[str]) -> list[dict[str, str]]:
    return [
        {"model": m["model"], "method": m["method"], "status": m["status"]}
        for line in lines
        if (m := _GEMINI.search(line))
    ]


def _problems(lines: list[str]) -> list[str]:
    """WARNING/ERROR lines of the model, embedding and pipeline loggers: logger name and a clipped, redacted message."""
    out = []
    for line in lines:
        m = _PROBLEM.search(line)
        if m and not m["logger"].startswith(("uvicorn", "httpx")):
            out.append(f"{m['logger']}: {_clip(m['msg'], 240)}")
    return out


def _api(
    context: BrowserContext, env: dict[str, str], method: str, path: str, **kw: Any
) -> tuple[int, Any]:
    """One BFF call with the context's cookies; `origin` satisfies the BFF's same-origin check for writes."""
    headers = {"origin": env["APP_BASE_URL"], **kw.pop("headers", {})}
    resp = context.request.fetch(
        f"{env['APP_BASE_URL']}/api/backend{path}",
        method=method,
        headers=headers,
        timeout=kw.pop("timeout", 30_000),
        max_redirects=0,
        **kw,
    )
    try:
        body = resp.json() if "json" in (resp.headers.get("content-type") or "") else None
    except Exception:
        body = None
    return resp.status, body


_DB: list[Any] = []  # one lmqa_db.Database (lmqa_app pool only), opened on first use


def _db(sql: str, params: list[Any], user_id: str) -> list[dict[str, Any]] | str:
    """Rows as `user_id` under RLS on lmqa_app (the gateway's own role); the error class name on failure."""
    import psycopg

    from lmqa_db import Database
    from lmqa_models.settings import load_settings

    try:
        if not _DB:
            db = Database(load_settings(), services=())
            db.open()
            _DB.append(db)
        with _DB[0].scoped(user_id) as scope:
            return [dict(r) for r in scope.execute(sql, params).fetchall()]
    except psycopg.Error as exc:
        return type(exc).__name__


def _err(status: int, body: Any) -> dict[str, Any]:
    if status < 400 or not isinstance(body, dict):
        return {}
    return {k: _clip(body[k]) for k in ("detail", "error") if k in body}


def upload_doc(context: BrowserContext, env: dict[str, str], rec: Recorder, user_id: str) -> str:
    started = _log_offset()
    status, body = _api(
        context,
        env,
        "POST",
        "/documents",
        multipart={
            "file": {
                "name": FIXTURE.name,
                "mimeType": "text/plain",
                "buffer": FIXTURE.read_bytes(),
            },
            "title": DOC_TITLE,
        },
    )
    doc = body if isinstance(body, dict) else {}
    rec.note(
        {
            "step": "admin uploads the document",
            "role": "admin",
            "method": "POST",
            "path": "/api/backend/documents",
            "status": status,
            "doc_status": doc.get("status"),
            "visibility": doc.get("visibility"),
            **_err(status, body),
        }
    )
    if status != 201 or not doc.get("id"):
        raise SystemExit(f"ASK-DOC STOPPED at upload: HTTP {status}")
    doc_id = str(doc["id"])
    wait_indexed(context, env, rec, doc_id, user_id, started)
    return doc_id


def wait_indexed(  # noqa: PLR0913, PLR0917 - one polling loop
    context: BrowserContext,
    env: dict[str, str],
    rec: Recorder,
    doc_id: str,
    user_id: str,
    log_from: int,
    timeout: float = 240,
) -> None:
    """Poll GET /documents/{id} and the DB row until `ready` or `failed`; record every change of state."""
    deadline = time.time() + timeout
    last: tuple[Any, ...] | None = None
    final = None
    while time.time() < deadline:
        status, body = _api(context, env, "GET", f"/documents/{doc_id}")
        api = body if isinstance(body, dict) else {}
        rows = _db(
            "select status, lifecycle, chunk_count from documents where id = %s", [doc_id], user_id
        )
        db = rows[0] if isinstance(rows, list) and rows else {"db": rows or "no row"}
        state = (status, api.get("status"), db.get("status"), db.get("lifecycle"))
        if state != last:
            rec.note(
                {
                    "step": "document status",
                    "http": status,
                    "api_status": api.get("status"),
                    **{f"db_{k}": v for k, v in db.items()},
                    "error": _clip(api["error"]) if api.get("error") else None,
                    **_err(status, body),
                }
            )
            last = state
        if api.get("status") in {"ready", "failed"} or status >= 400:
            final = api.get("status")
            break
        time.sleep(1)
    chunks = _db(
        "select count(*) as chunks, count(embedding) as embedded, min(vector_dims(embedding)) as dims_min,"
        " max(vector_dims(embedding)) as dims_max, array_agg(distinct embedding_model) as models"
        " from chunks where document_id = %s",
        [doc_id],
        user_id,
    )
    lines = _log_since(log_from)
    rec.note(
        {
            "step": "ingestion",
            "final_status": final or "timeout",
            "chunk_rows": chunks[0] if isinstance(chunks, list) and chunks else chunks,
            "gemini_calls": _gemini_calls(lines),
            "indexed_log": any(f"indexed document {doc_id}" in line for line in lines),
            "problems": _problems(lines),
        }
    )
    if final != "ready":
        raise SystemExit(f"ASK-DOC STOPPED: the document ended {final or 'not ready (timeout)'}")


def _label_calls(calls: list[dict[str, str]], draft_model: str | None) -> list[str]:
    """`role:model:method:status`. Embedding calls are `embed`; generateContent calls are `draft` up to and including
    the first 200 from the draft model, `v6` after it (each sentence's entailment check follows the draft)."""
    out, drafted = [], draft_model is None
    for c in calls:
        if "embed" in c["method"].lower():
            role = "embed"
        elif drafted:
            role = "v6"
        else:
            role = "draft"
            drafted = c["model"] == draft_model and c["status"] == "200"
        out.append(f"{role}:{c['model']}:{c['method']}:{c['status']}")
    return out


def ask_doc(  # noqa: PLR0913, PLR0917 - one recorded step
    context: BrowserContext,
    env: dict[str, str],
    rec: Recorder,
    role: str,
    user_id: str,
    doc_id: str,
) -> dict[str, Any]:
    started = _log_offset()
    status, body = _api(
        context,
        env,
        "POST",
        "/query",
        headers={"content-type": "application/json"},
        data=json.dumps({"question": DOC_QUESTION}),
        timeout=300_000,
    )
    time.sleep(1)  # let the last log lines land
    lines = _log_since(started)
    res = body if isinstance(body, dict) and status == 200 else {}
    stats = res.get("stats") or {}
    segments = res.get("segments") or []
    removed = [s for s in segments if s.get("type") == "removed"]
    removed_by: dict[str, int] = {}
    for s in removed:
        code = next((c["code"] for c in s.get("checks", []) if not c.get("ok")), "?")
        removed_by[code] = removed_by.get(code, 0) + 1
    v6_pass = sorted(
        {
            m.group(1)
            for s in segments
            if s.get("type") == "sentence"
            for c in s.get("checks", [])
            if c.get("code") == "V6" and c.get("ok")
            if (m := re.search(r"\(([^()]+)\)$", c.get("detail") or ""))
        }
    )
    draft_calls = ((stats.get("pipeline") or {}).get("calls") or {}).get("draft") or ""
    draft_model = draft_calls.split(" · ", 1)[0] or None
    outcome = res.get("outcome") or ("failed" if status != 200 else None)
    db_row: Any = None
    if res.get("id"):
        rows = _db(
            "select state, outcome, model, tokens_in, tokens_out, latency_ms from queries where id = %s",
            [res["id"]],
            user_id,
        )
        db_row = rows[0] if isinstance(rows, list) and rows else rows
    row = {
        "step": f"{role} asks",
        "role": role,
        "method": "POST",
        "path": "/api/backend/query",
        "status": status,
        "outcome": outcome,
        "answerable": res.get("answerable"),
        "released": stats.get("verified"),
        "removed": stats.get("removed"),
        "removed_by": removed_by,
        "removed_details": [
            _clip(next((c.get("detail") for c in s.get("checks", []) if not c.get("ok")), ""))
            for s in removed
        ],
        "citations": len(res.get("citations") or []),
        "cites_fixture": any(c.get("document_id") == doc_id for c in res.get("citations") or []),
        "sources_considered": stats.get("sources_considered"),
        "draft_model": draft_model,
        "v6_passed_by": v6_pass,
        "db_row": db_row,
        "gemini_calls": _label_calls(_gemini_calls(lines), draft_model),
        "problems": _problems(lines),
        **_err(status, body),
    }
    rec.note(row)
    return row


def local_models(rec: Recorder) -> None:
    """Any local model load in the log since the current gateway started, and in its memory maps."""
    lines = _log_since(0)
    start = max((i for i, line in enumerate(lines) if _STARTUP in line), default=0)
    hits = [_clip(line, 160) for line in lines[start:] if _LOCAL_MODEL.search(line)]
    mapped: Any = "gateway process not found"
    for proc in Path("/proc").iterdir():
        try:
            if proc.name.isdigit() and (proc / "cmdline").read_bytes().split(b"\0")[1:3] == [
                b"-m",
                b"gateway",
            ]:
                maps = (proc / "maps").read_text(errors="replace").lower()
                mapped = sorted(
                    {n for n in ("onnxruntime", "fastembed", "torch", "tokenizers") if n in maps}
                )
        except OSError, IndexError:
            continue
    rec.note(
        {
            "step": "local models",
            "log_lines": hits,
            "gateway_maps": mapped,
            "v6_mode": next((_clip(line, 200) for line in lines[start:] if _STARTUP in line), None),
        }
    )


def run_ask_doc(browser: Any, env: dict[str, str], rec: Recorder, *, fresh: bool) -> None:
    ad_ctx, _ = session(browser, env, "admin", rec, fresh=fresh)
    mb_ctx, _ = session(browser, env, "member", rec, fresh=fresh)
    _, ad_me = _me(ad_ctx, env)
    _, mb_me = _me(mb_ctx, env)
    ad_m, mb_m = (ad_me or {}).get("membership") or {}, (mb_me or {}).get("membership") or {}
    same = (ad_m.get("workspace") or {}).get("id") == (mb_m.get("workspace") or {}).get("id")
    rec.note(
        {
            "step": "accounts",
            "admin": [ad_m.get("role"), ad_m.get("status")],
            "member": [mb_m.get("role"), mb_m.get("status")],
            "same_workspace": same,
        }
    )
    if ad_m.get("role") != "admin" or mb_m.get("role") != "tenant" or not same:
        raise SystemExit("ASK-DOC STOPPED: run `flow` first (admin and member of one workspace)")
    admin_id, member_id = str(ad_me["user"]["id"]), str(mb_me["user"]["id"])
    doc_id = upload_doc(ad_ctx, env, rec, admin_id)
    _, listed = _api(mb_ctx, env, "GET", "/documents")
    rec.note(
        {
            "step": "member library",
            "sees_fixture": any(d.get("id") == doc_id for d in listed or []),
        }
    )
    ask_doc(mb_ctx, env, rec, "member", member_id, doc_id)
    ask_doc(ad_ctx, env, rec, "admin", admin_id, doc_id)
    local_models(rec)
    for ctx, role in ((ad_ctx, "admin"), (mb_ctx, "member")):
        _save_state(ctx, role)
    while _DB:
        _DB.pop().close()


def main() -> int:  # noqa: C901, PLR0912, PLR0915 - one dispatcher over the commands
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("command", choices=["login", "claims", "org-code", "flow", "ask-doc"])
    parser.add_argument("--role", choices=ROLES, default="superadmin")
    parser.add_argument(
        "--fresh", action="store_true", help="ignore the saved session and sign in again"
    )
    parser.add_argument("--headed", action="store_true", help="show the browser")
    args = parser.parse_args()
    env = _env()
    rec = Recorder(args.command)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not args.headed)
        try:
            if args.command in {"login", "claims"}:
                context, _ = session(browser, env, args.role, rec, fresh=args.fresh)
                if args.command == "claims":
                    print_claims(context, env, args.role)
            elif args.command == "org-code":
                context, page = session(browser, env, "superadmin", rec, fresh=args.fresh)
                ensure_org(page, env)
                print_claims(context, env, "superadmin")
                generate_code(page, env, "superadmin", "org")
            elif args.command == "ask-doc":
                run_ask_doc(browser, env, rec, fresh=args.fresh)
            else:
                sa_ctx, sa = session(browser, env, "superadmin", rec, fresh=args.fresh)
                ensure_org(sa, env)
                _check(
                    "super admin generates the Organization Code",
                    generate_code(sa, env, "superadmin", "org"),
                    {200, 201},
                )
                org_code = rec.captured.get("/api/backend/org/code")
                if not org_code:
                    raise SystemExit("FLOW STOPPED: no Organization Code in the response")
                ad_ctx, ad = session(browser, env, "admin", rec, fresh=args.fresh)
                if membership(ad_ctx, env) is None:
                    _check(
                        "admin joins with the Organization Code",
                        join(ad, env, "admin", "admin", org_code),
                        {200, 201, 202},
                    )
                admin_email = _credentials(env, "admin")[0]
                if (membership(ad_ctx, env) or {}).get("status") == "pending":
                    _check(
                        "super admin approves the admin",
                        approve(sa, env, "superadmin", "admin", admin_email),
                        {200, 204},
                    )
                _check(
                    "admin generates the Admin Code",
                    generate_code(ad, env, "admin", "admin"),
                    {200, 201},
                )
                ws_code = rec.captured.get("/api/backend/workspace/code")
                if not ws_code:
                    raise SystemExit("FLOW STOPPED: no Admin Code in the response")
                mb_ctx, mb = session(browser, env, "member", rec, fresh=args.fresh)
                if membership(mb_ctx, env) is None:
                    _check(
                        "member joins with the Admin Code",
                        join(mb, env, "member", "tenant", ws_code),
                        {200, 201, 202},
                    )
                member_email = _credentials(env, "member")[0]
                if (membership(mb_ctx, env) or {}).get("status") == "pending":
                    _check(
                        "admin approves the member",
                        approve(ad, env, "admin", "member", member_email),
                        {200, 204},
                    )
                _check("member asks one question", ask(mb, env, "member"), {200})
                for ctx, role in ((sa_ctx, "superadmin"), (ad_ctx, "admin"), (mb_ctx, "member")):
                    _save_state(ctx, role)
        finally:
            browser.close()
    print(f"responses recorded in {rec.file.relative_to(ROOT)}")
    return 0


def _run() -> int:
    """`main` with every error message redacted (Playwright call logs list request headers, cookies included)."""
    try:
        return main()
    except SystemExit as exc:
        if isinstance(exc.code, str):
            raise SystemExit(redact(exc.code)) from None
        raise
    except Exception:  # print a redacted traceback instead of the raw one
        print(redact(traceback.format_exc()), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(_run())
