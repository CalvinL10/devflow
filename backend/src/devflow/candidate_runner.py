from __future__ import annotations

import contextlib
import json
import os
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from devflow.models import CommandResult
from devflow.test_integrity import LEDGER_TRAILER_PREFIX
from devflow.workspace import ManagedWorkspace

CANDIDATE_ROOT = Path("/candidate")
MAX_CAPTURE_CHARS = 100_000
OUTPUT_LIMIT_MESSAGE = "candidate output limit exceeded; process terminated"
READER_JOIN_SECONDS = 1
LEDGER_PATH_ENV = "DEVFLOW_PYTEST_LEDGER_PATH"
LEDGER_NONCE_ENV = "DEVFLOW_PYTEST_LEDGER_NONCE"
_LEDGER_SUMMARY_KEYS = (
    "collected",
    "passed",
    "failed",
    "errors",
    "skipped",
    "xfailed",
    "xpassed",
    "deselected",
    "accounted",
)
_TEST_HARNESS_SCRIPT = (
    "import json, os, pathlib, sys\n"
    "import pytest\n"
    "def _devflow_run_pytest():\n"
    f"    lp = os.environ.pop({LEDGER_PATH_ENV!r}, None)\n"
    f"    ln = os.environ.pop({LEDGER_NONCE_ENV!r}, None)\n"
    "    root = pathlib.Path.cwd()\n"
    "    src = root / 'src'\n"
    "    sys.path[:0] = [str(p) for p in (src, root) if p.is_dir()]\n"
    "    class _DevFlowLedgerPlugin:\n"
    "        def __init__(self):\n"
    "            self.col = set()\n"
    "            self.cf = False\n"
    "            self.sf = False\n"
    "            self.hook_es = None\n"
    "            self.des = 0\n"
    "            self.cs = set()\n"
    "            self.pc = set()\n"
    "            self.td = set()\n"
    "            self.fl = set()\n"
    "            self.er = set()\n"
    "            self.sk = set()\n"
    "            self.ts = set()\n"
    "            self.xf = set()\n"
    "            self.xp = set()\n"
    "        def pytest_collection_finish(self, session):\n"
    "            self.cf = True\n"
    "            self.col = {i.nodeid for i in session.items}\n"
    "        def pytest_deselected(self, items):\n"
    "            self.des += len(items)\n"
    "        def pytest_collectreport(self, report):\n"
    "            if getattr(report, 'skipped', False):\n"
    "                self.cs.add(report.nodeid)\n"
    "            elif getattr(report, 'failed', False):\n"
    "                self.er.add(report.nodeid)\n"
    "        def pytest_runtest_logreport(self, report):\n"
    "            nid = report.nodeid\n"
    "            wx = bool(getattr(report, 'wasxfail', False))\n"
    "            if report.when == 'setup':\n"
    "                if report.skipped:\n"
    "                    (self.xf if wx else self.sk).add(nid)\n"
    "                elif report.failed:\n"
    "                    self.er.add(nid)\n"
    "            elif report.when == 'call':\n"
    "                if report.skipped:\n"
    "                    (self.xf if wx else self.sk).add(nid)\n"
    "                elif report.failed:\n"
    "                    self.fl.add(nid)\n"
    "                elif report.passed:\n"
    "                    (self.xp if wx else self.pc).add(nid)\n"
    "            elif report.when == 'teardown':\n"
    "                if report.failed:\n"
    "                    self.er.add(nid)\n"
    "                elif report.skipped:\n"
    "                    self.td.add(nid)\n"
    "                    if nid in self.pc:\n"
    "                        self.ts.add(nid)\n"
    "                    elif nid not in (self.fl | self.er | self.sk | self.xf | self.xp):\n"
    "                        (self.xf if wx else self.sk).add(nid)\n"
    "                elif report.passed:\n"
    "                    self.td.add(nid)\n"
    "        def pytest_sessionfinish(self, session, exitstatus):\n"
    "            self.sf = True\n"
    "            self.hook_es = int(exitstatus)\n"
    "        def write_verdict(self, rc):\n"
    "            if not lp:\n"
    "                return\n"
    "            passed = self.pc - self.fl - self.er - self.sk - self.xf\n"
    "            accounted = passed | self.fl | self.er | self.sk | self.xf | self.xp\n"
    "            teardown_missing = len(passed - self.td)\n"
    "            eff_es = self.hook_es if (self.hook_es is not None and self.hook_es != 0) else int(rc)\n"
    "            data = {\n"
    "                'nonce': ln,\n"
    "                'finished': self.sf,\n"
    "                'collection_finished': self.cf,\n"
    "                'exitstatus': eff_es,\n"
    "                'collected': len(self.col),\n"
    "                'passed': len(passed),\n"
    "                'failed': len(self.fl),\n"
    "                'errors': len(self.er) + teardown_missing,\n"
    "                'skipped': len(self.sk | self.ts) + len(self.cs),\n"
    "                'xfailed': len(self.xf),\n"
    "                'xpassed': len(self.xp),\n"
    "                'deselected': self.des,\n"
    "                'accounted': len(accounted),\n"
    "            }\n"
    "            tmp = pathlib.Path(lp + '.tmp')\n"
    "            tmp.write_text(json.dumps(data, sort_keys=True), encoding='utf-8')\n"
    "            tmp.replace(lp)\n"
    "    plugin = _DevFlowLedgerPlugin()\n"
    "    rc = pytest.main(sys.argv[1:], plugins=[plugin])\n"
    "    plugin.write_verdict(rc)\n"
    "    return rc\n"
    "raise SystemExit(_devflow_run_pytest())"
)
ALLOWED_ACTIONS: dict[str, list[str]] = {
    "lint": ["/app/.venv/bin/ruff", "check", "--no-cache", "."],
    "test": [
        "/app/.venv/bin/python",
        "-I",
        "-B",
        "-c",
        _TEST_HARNESS_SCRIPT,
        "-q",
        "-p",
        "no:cacheprovider",
    ],
}


def action_command(action: str, *, dependency_env: bool = False) -> list[str]:
    try:
        command = list(ALLOWED_ACTIONS[action])
    except (KeyError, TypeError) as error:
        raise ValueError(f"unsupported candidate action: {action}") from error
    if dependency_env:
        command[0] = "/deps/venv/bin/ruff" if action == "lint" else "/deps/venv/bin/python"
    return command


def _uses_test_ledger(action: str, command: list[str]) -> bool:
    return (
        action == "test"
        and len(command) >= 5
        and command[3] == "-c"
        and LEDGER_PATH_ENV in command[4]
    )


def _validate_test_ledger(
    ledger_path: Path, *, expected_nonce: str
) -> tuple[dict[str, int] | None, str | None]:
    max_ledger_bytes = 64 * 1024
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(ledger_path, flags)
    except FileNotFoundError:
        return None, "missing test ledger (candidate process aborted before pytest session finish)"
    except OSError as error:
        return None, f"unreadable test ledger ({error})"
    try:
        with os.fdopen(fd, "rb") as stream:
            file_stat = os.fstat(stream.fileno())
            if not stat.S_ISREG(file_stat.st_mode):
                return None, "test ledger must be a regular file"
            raw = stream.read(max_ledger_bytes + 1)
    except OSError as error:
        return None, f"unreadable test ledger ({error})"
    if len(raw) > max_ledger_bytes:
        return None, "test ledger exceeded maximum size"
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "malformed test ledger JSON"
    if not isinstance(payload, dict):
        return None, "test ledger payload must be a JSON object"
    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or not secrets.compare_digest(
        nonce.encode("utf-8"), expected_nonce.encode("utf-8")
    ):
        return None, "test ledger nonce mismatch"
    if payload.get("finished") is not True or payload.get("collection_finished") is not True:
        return None, "pytest session did not complete collection and finish"
    exitstatus = payload.get("exitstatus")
    if type(exitstatus) is not int or exitstatus != 0:
        return None, f"non-zero pytest exitstatus ({exitstatus!r})"

    summary: dict[str, int] = {}
    for key in _LEDGER_SUMMARY_KEYS:
        val = payload.get(key)
        if type(val) is not int or val < 0:
            return None, f"invalid ledger counter '{key}'"
        summary[key] = val

    if summary["collected"] <= 0:
        return None, "zero tests collected"
    if summary["passed"] <= 0:
        return None, "zero tests passed"
    if summary["failed"] != 0 or summary["errors"] != 0:
        return None, "ledger recorded test failures or errors"
    if summary["accounted"] != summary["collected"]:
        return (
            None,
            f"incomplete pytest session ({summary['accounted']} accounted != {summary['collected']} collected)",
        )
    return summary, None


def execute(action: str, *, candidate_root: Path = CANDIDATE_ROOT, timeout_seconds: int = 60) -> CommandResult:
    for path in (candidate_root, *candidate_root.parents):
        ManagedWorkspace._reject_link(path)
    root = candidate_root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("candidate root must be a directory")
    ManagedWorkspace._reject_links(root)
    prepared = os.environ.get("DEVFLOW_DEPENDENCY_ENV") == "1"
    command = action_command(action, dependency_env=prepared)
    environment = {
        "PATH": ("/deps/venv/bin" if prepared else "/app/.venv/bin") + ":/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "PYTHONDONTWRITEBYTECODE": "1",
        "DEVFLOW_LLM_PROVIDER": "mock",
        "LANGGRAPH_STRICT_MSGPACK": "true",
        "HOME": "/tmp",
    }
    started = time.monotonic()
    use_ledger = _uses_test_ledger(action, command)
    ledger_nonce = secrets.token_hex(16) if use_ledger else None
    temp_ctx = (
        tempfile.TemporaryDirectory(prefix="devflow-ledger-")
        if use_ledger
        else contextlib.nullcontext(None)
    )
    with temp_ctx as ledger_dir:
        ledger_file = Path(ledger_dir) / "ledger.json" if ledger_dir is not None else None
        if use_ledger and ledger_file is not None and ledger_nonce is not None:
            environment[LEDGER_PATH_ENV] = str(ledger_file)
            environment[LEDGER_NONCE_ENV] = ledger_nonce
        completed, stdout_bytes, stderr_bytes, timed_out, output_limited = _run_bounded(
            command,
            cwd=root,
            env=environment,
            timeout_seconds=timeout_seconds,
        )
        stdout = captured_text(stdout_bytes)
        stderr = captured_text(stderr_bytes)
        if output_limited:
            stderr = captured_text(f"{stderr}\n{OUTPUT_LIMIT_MESSAGE}")
        exit_code = None if timed_out or output_limited else completed
        if use_ledger and ledger_file is not None and ledger_nonce is not None and exit_code == 0:
            summary, ledger_error = _validate_test_ledger(
                ledger_file, expected_nonce=ledger_nonce
            )
            if ledger_error is not None or summary is None:
                exit_code = 1
                message = f"candidate test integrity ledger check failed: {ledger_error}"
                stderr = captured_text(f"{stderr}\n{message}" if stderr else message)
            else:
                trailer = f"{LEDGER_TRAILER_PREFIX}{json.dumps(summary, sort_keys=True)}"
                stdout = captured_text(f"{stdout}\n{trailer}" if stdout else trailer)
    duration_ms = round((time.monotonic() - started) * 1000)
    return CommandResult(
        passed=exit_code == 0 and not timed_out,
        command=command,
        stdout=stdout,
        stderr=stderr,
        duration_ms=duration_ms,
        exit_code=exit_code,
        timed_out=timed_out,
    )


def _run_bounded(
    command: list[str], *, cwd: Path, env: dict[str, str], timeout_seconds: float
) -> tuple[int, bytes, bytes, bool, bool]:
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name == "posix",
    )
    stdout = bytearray()
    stderr = bytearray()
    output_limited = threading.Event()

    def drain(stream, capture: bytearray) -> None:
        total = 0
        while chunk := stream.read(8192):
            total += len(chunk)
            capture.extend(chunk)
            if len(capture) > MAX_CAPTURE_CHARS:
                del capture[:-MAX_CAPTURE_CHARS]
            if total > MAX_CAPTURE_CHARS and not output_limited.is_set():
                output_limited.set()
                _kill_process(process)

    readers = [
        threading.Thread(target=drain, args=(process.stdout, stdout), daemon=True),
        threading.Thread(target=drain, args=(process.stderr, stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()

    timed_out = False
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process(process)
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            # Never turn a bounded request into an unbounded wait on the client.
            # Container lifecycle cleanup remains the dispatcher's responsibility.
            pass
    finally:
        for reader in readers:
            reader.join(timeout=READER_JOIN_SECONDS)

    return (process.returncode if process.returncode is not None else -1,
            bytes(stdout), bytes(stderr), timed_out, output_limited.is_set())


def _kill_process(process: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                timeout=3,
                check=False,
            )
    except OSError:
        pass
    except subprocess.TimeoutExpired:
        pass
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass


def captured_text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return (value or "")[-MAX_CAPTURE_CHARS:]


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: candidate-runner <lint|test>")
    timeout = int(os.environ.get("DEVFLOW_RUNNER_TIMEOUT_SECONDS", "60"))
    if timeout < 1 or timeout > 300:
        raise SystemExit("DEVFLOW_RUNNER_TIMEOUT_SECONDS must be between 1 and 300")
    try:
        report = execute(sys.argv[1], timeout_seconds=timeout)
    except (OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        raise SystemExit(2) from error
    print(report.model_dump_json())
    raise SystemExit(0 if report.passed else 1)


if __name__ == "__main__":
    main()
