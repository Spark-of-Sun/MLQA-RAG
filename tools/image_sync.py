"""Keep the API image (lmqa-gateway:deployed) in step with the git commit, and log which commit built which image.

    python tools/image_sync.py status   show the git commit and the image's commit (exit 1 if the image is behind)
    python tools/image_sync.py sync     rebuild and restart the gateway only if the image is behind (--force: always)
    python tools/image_sync.py commit   print the value to pass as GIT_COMMIT when building (used by `make deploy-up`)
    python tools/image_sync.py record   append the current image to the build log
    python tools/image_sync.py log      show the build log

The commit is stored in the image as the label org.opencontainers.image.revision (infra/docker/service.Dockerfile).
"Behind" means a file the image copies in differs between that commit and the working tree, or the image has no commit
label. Commits that touch only the frontend, docs or tests do not rebuild it. The log is data/build-log.jsonl
(git-ignored, one line per build, local to the machine that built the image).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "build-log.jsonl"
IMAGE = "lmqa-gateway:deployed"
SERVICE = "gateway"
LABEL = "org.opencontainers.image.revision"
ENV_FILE = ".env.deployed"
# The paths infra/docker/service.Dockerfile copies into the image (keep in step with it and .dockerignore).
INPUTS = [
    "pyproject.toml",
    "uv.lock",
    "libs",
    "services",
    "contracts",
    "prompts",
    "db",
    "infra/keyguard",
    "infra/docker/service.Dockerfile",
]
COMPOSE = [
    "docker",
    "compose",
    "-f",
    "compose.yaml",
    "-f",
    "compose.deployed.yaml",
    "--profile",
    "tunnel",
]


def run(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=ROOT, capture_output=True, text=True, check=check)  # noqa: S603


def git(*args: str) -> str:
    return run(["git", *args]).stdout.strip()


def head() -> str:
    return git("rev-parse", "HEAD")


def inputs_dirty() -> bool:
    """True when a tracked or untracked file under INPUTS differs from HEAD."""
    return bool(git("status", "--porcelain", "--", *INPUTS))


def build_commit() -> str:
    """The value for GIT_COMMIT: the HEAD commit, with `-dirty` when the image inputs have uncommitted changes."""
    return head() + ("-dirty" if inputs_dirty() else "")


def image_info() -> dict[str, str] | None:
    fmt = '{{.Id}}\t{{.Created}}\t{{index .Config.Labels "' + LABEL + '"}}'
    p = run(["docker", "image", "inspect", IMAGE, "--format", fmt], check=False)
    if p.returncode != 0:
        return None
    image_id, created, commit = [*p.stdout.strip().split("\t"), "", ""][:3]
    return {
        "id": image_id,
        "created": created,
        "commit": "" if commit in ("", "<no value>", "unknown") else commit,
    }


def behind(info: dict[str, str] | None) -> str | None:
    """Why the image is behind, or None when it is current."""
    if info is None:
        return f"image {IMAGE} does not exist"
    commit = info["commit"]
    if not commit:
        return "image has no commit label (built before this check existed)"
    if commit.endswith("-dirty"):
        return f"image was built from uncommitted changes on {commit[:-6][:7]}"
    if run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], check=False).returncode != 0:
        return f"image commit {commit[:7]} is not in this repository"
    changed = git("diff", "--name-only", commit, "--", *INPUTS).splitlines()
    if changed:
        return f"{len(changed)} image file(s) changed since {commit[:7]}"
    return "uncommitted changes in image files" if inputs_dirty() else None


def short(c: str) -> str:
    return (c[:7] + ("-dirty" if c.endswith("-dirty") else "")) if c else "none"


def built_at(info: dict[str, str]) -> str:
    """When this image was built: its build-log entry if there is one. Docker's own Created time is a fallback only,
    because a rebuild that changes nothing but the commit label keeps the cached layers' older time."""
    if LOG.is_file():
        for line in reversed(LOG.read_text(encoding="utf-8").splitlines()):
            entry = json.loads(line)
            if entry.get("image_id") == info["id"]:
                return entry["time"]
    return info["created"]


def cmd_status() -> int:
    info = image_info()
    print(f"git HEAD     {short(head())}  {git('log', '-1', '--format=%ci  %s')}")
    print(
        f"image        {short(info['commit']) if info else 'missing'}  built {built_at(info) if info else '-'}"
    )
    why = behind(info)
    print(f"status       {'BEHIND: ' + why if why else 'up to date'}")
    return 1 if why else 0


def record(note: str = "") -> None:
    info = image_info()
    if info is None:
        return
    LOG.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "image": IMAGE,
        "image_id": info["id"],
        "commit": info["commit"] or "unknown",
        "subject": git("log", "-1", "--format=%s", info["commit"].removesuffix("-dirty"))
        if info["commit"]
        else "",
        "note": note,
    }
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    print(f"logged: {short(entry['commit'])} -> {entry['image_id'][7:19]}")


def cmd_sync(force: bool) -> int:
    info = image_info()
    why = "forced" if force else behind(info)
    if not why:
        print(
            f"{IMAGE} is already built from {short(info['commit']) if info else ''}; nothing to do"
        )
        return 0
    commit = build_commit()
    print(f"rebuilding {SERVICE} from {short(commit)} ({why})")
    env = {**os.environ, "GIT_COMMIT": commit, "LMQA_ENV_FILE": ENV_FILE}
    # --no-deps: only the gateway is recreated; PostgreSQL, Valkey, Qdrant and the rest keep running untouched.
    cmd = [
        sys.executable,
        "tools/withenv.py",
        "--",
        *COMPOSE,
        "up",
        "-d",
        "--build",
        "--no-deps",
        "--wait",
        SERVICE,
    ]
    rc = subprocess.run(cmd, check=False, cwd=ROOT, env=env).returncode  # noqa: S603
    if rc != 0:
        print("build or start failed; the build log was not updated", file=sys.stderr)
        return rc
    record("sync" + (" --force" if force else ""))
    return 0


def cmd_log() -> int:
    if not LOG.is_file():
        print("no builds logged yet (data/build-log.jsonl)")
        return 0
    for line in LOG.read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        print(
            f"{e['time']}  {short(e['commit'])}  image {e['image_id'][7:19]}  {e['subject']}  {e['note']}".rstrip()
        )
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        return cmd_status()
    if cmd == "sync":
        return cmd_sync("--force" in sys.argv[2:])
    if cmd == "commit":
        print(build_commit())
        return 0
    if cmd == "record":
        record("deploy-up")
        return 0
    if cmd == "log":
        return cmd_log()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
