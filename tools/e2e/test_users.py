"""Create the three real-login test accounts in Auth0 (local/testing only).

    uv run python tools/e2e/test_users.py            # create missing users, store their passwords in .env
    uv run python tools/e2e/test_users.py --check    # read-only: report what exists, change nothing

Each account lives on the `lmqa-dev-users` database connection with `email_verified=true` and
`app_metadata.test_user=true`. A new random password is written to `.env` (mode 600, atomic replace) BEFORE the
user is created, so a failure never leaves an account whose password is lost. A user that already exists is left
alone when its password is in `.env`; otherwise its password is reset to a new one. Nothing secret is printed.

Needs the Management API scopes read:users, create:users and update:users on the AUTH0_M2M_* client.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
import tempfile
from pathlib import Path

import httpx

from lmqa_models.envfile import ENV_FILE, is_placeholder, merged_env, parse_env_file

CONNECTION = "lmqa-dev-users"
USERS = {
    "SUPERADMIN": "cyte-test-superadmin@onekami.site",
    "ADMIN": "cyte-test-admin@onekami.site",
    "MEMBER": "cyte-test-member@onekami.site",
}
SECTION = "# ---- test accounts (local/testing only; tools/e2e/test_users.py) ----"


def _password() -> str:
    # 32 URL-safe characters plus one of each class, for any Auth0 password policy.
    return secrets.token_urlsafe(24) + "Aa9!"


def _append_env(values: dict[str, str]) -> None:
    """Set KEY=value in .env without printing values; existing keys are replaced in place, others appended."""
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.is_file() else []
    todo = dict(values)
    for i, raw in enumerate(lines):
        key = raw.split("=", 1)[0].strip()
        if "=" in raw and key in todo:
            lines[i] = f"{key}={todo.pop(key)}"
    if todo:
        if SECTION not in lines:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(SECTION)
        lines.extend(f"{k}={v}" for k, v in todo.items())
    fd, tmp = tempfile.mkstemp(dir=ENV_FILE.parent, prefix=".env.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, ENV_FILE)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    os.chmod(ENV_FILE, 0o600)


def _mgmt(env: dict[str, str]) -> httpx.Client:
    domain = env["AUTH0_DOMAIN"]
    resp = httpx.post(
        f"https://{domain}/oauth/token",
        json={
            "grant_type": "client_credentials",
            "client_id": env["AUTH0_M2M_CLIENT_ID"],
            "client_secret": env["AUTH0_M2M_CLIENT_SECRET"],
            "audience": f"https://{domain}/api/v2/",
        },
        timeout=20,
    )
    if resp.status_code != 200:
        raise SystemExit(f"Management API token refused (HTTP {resp.status_code})")
    token = resp.json()["access_token"]
    return httpx.Client(
        base_url=f"https://{domain}/api/v2",
        headers={"authorization": f"Bearer {token}"},
        timeout=20,
    )


def _find(api: httpx.Client, email: str) -> dict | None:
    resp = api.get("/users-by-email", params={"email": email})
    resp.raise_for_status()
    for user in resp.json():
        if any(i.get("connection") == CONNECTION for i in user.get("identities", [])):
            return user
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--check", action="store_true", help="read-only report")
    args = parser.parse_args()
    env = merged_env()
    stored = parse_env_file(ENV_FILE)
    api = _mgmt(env)
    for role, email in USERS.items():
        pw_key = f"TEST_USER_{role}_PASSWORD"
        has_pw = not is_placeholder(stored.get(pw_key))
        user = _find(api, email)
        if args.check:
            print(f"{role:10} exists={user is not None} password_in_env={has_pw}")
            continue
        if user is not None and has_pw:
            print(f"{role:10} exists, password in .env: skipped")
            continue
        password = _password()
        _append_env({f"TEST_USER_{role}_EMAIL": email, pw_key: password})
        if user is None:
            resp = api.post(
                "/users",
                json={
                    "connection": CONNECTION,
                    "email": email,
                    "password": password,
                    "email_verified": True,
                    "verify_email": False,
                    "app_metadata": {"test_user": True},
                },
            )
            action = "created"
        else:
            resp = api.patch(
                f"/users/{user['user_id']}",
                json={"password": password, "connection": CONNECTION},
            )
            action = "password reset (it was not in .env)"
        if resp.status_code not in {200, 201}:
            message = resp.json().get("message", "") if resp.content else ""
            print(f"{role:10} FAILED HTTP {resp.status_code}: {message}", file=sys.stderr)
            return 1
        print(f"{role:10} {action}; {pw_key} stored in .env")
    return 0


if __name__ == "__main__":
    sys.exit(main())
