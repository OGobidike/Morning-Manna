#!/usr/bin/env python3
"""Stop hook: failing backend tests hold Claude's turn open, up to three times in a row.

Prints one JSON object, or nothing, and always exits 0:
- tests pass, or nothing under backend/ changed: prints nothing, the turn ends
- tests fail: blocks the turn and hands Claude the end of pytest's output
- tests can't run (database down, git error, timeout) or keep failing: the turn ends with a warning
"""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_BLOCKS = 3  # after this many blocks in a row, let the turn end and warn instead
TEST_TIMEOUT = 480  # seconds; Claude Code stops a hook at 600, so this leaves time to warn
UV = ["uv", "run", "--extra", "dev"]
DB_CHECK = "from app.db import engine; engine.connect().close()"


def finish(message: dict | None = None) -> None:
    if message:
        print(json.dumps(message))
    sys.exit(0)


def warn(text: str) -> None:
    finish({"systemMessage": f"Backend tests: {text}"})


def git(root: Path, *args: str) -> str:
    """Git's answer. An error raises, so it ends in a warning and never reads as "no changes"."""
    command = ["git", "-C", str(root), *args]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()


def uv_run(root: Path, *args: str, timeout: int) -> tuple[int, str]:
    """Run a command in the backend's environment; on a timeout, stop its children too."""
    process = subprocess.Popen(
        [*UV, *args],
        cwd=root / "backend",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise
    return process.returncode, output


def backend_changed(root: Path) -> bool:
    """True if backend/ differs from origin/main: committed, uncommitted or brand new."""
    base = git(root, "merge-base", "HEAD", "origin/main")
    changed = git(root, "diff", "--name-only", base, "--", "backend")
    new = git(root, "ls-files", "--others", "--exclude-standard", "--", "backend")
    return bool(changed or new)


def main() -> None:
    data = json.load(sys.stdin)
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or data["cwd"])
    session = re.sub(r"\W", "_", str(data.get("session_id", "none")))
    counter = Path(tempfile.gettempdir()) / f"backend-tests-{session}.count"
    if not data.get("stop_hook_active"):
        counter.unlink(missing_ok=True)  # a new turn starts from zero

    if not backend_changed(root):
        finish()

    code, output = uv_run(root, "python", "-c", DB_CHECK, timeout=60)
    if code != 0 and re.search(r"connection refused|timeout expired|timed out", output, re.I):
        warn("NOT RUN, the database isn't reachable. Start it: docker compose up -d --wait db")

    code, output = uv_run(root, "pytest", "-q", timeout=TEST_TIMEOUT)
    if code == 0:
        counter.unlink(missing_ok=True)
        finish()

    blocks = int(counter.read_text()) if counter.exists() else 0
    if blocks >= MAX_BLOCKS:
        warn(f"STILL FAILING after {MAX_BLOCKS} tries. The turn ended with red tests.")
    counter.write_text(str(blocks + 1))
    tail = output.strip()[-4000:]
    reason = f"The backend tests fail (pytest exit {code}). Fix the cause:\n{tail}"
    finish({"decision": "block", "reason": reason})


try:
    main()
except subprocess.TimeoutExpired:
    warn("NOT FINISHED, they ran too long. Run them by hand before trusting this turn.")
except Exception as error:
    warn(f"NOT RUN, the hook itself failed ({type(error).__name__}: {error}).")
