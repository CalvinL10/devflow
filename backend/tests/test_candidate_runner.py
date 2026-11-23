from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from devflow import candidate_runner
from devflow.workspace import CandidateBoundaryError


def test_only_named_actions_are_accepted() -> None:
    assert candidate_runner.action_command("lint")[1:] == ["check", "--no-cache", "."]
    with pytest.raises(ValueError, match="unsupported"):
        candidate_runner.action_command("sh -c whoami")


@pytest.mark.parametrize("layout", ["root-module", "root-package", "src-package", "src-namespace"])
@pytest.mark.parametrize("import_mode", ["prepend", "importlib"])
def test_real_pytest_imports_candidate_layout_without_install(tmp_path, monkeypatch,
                                                             layout, import_mode):
    root = tmp_path / "candidate"
    root.mkdir()
    source = root / "src" if layout.startswith("src-") else root
    source.mkdir(exist_ok=True)
    if layout == "root-module":
        (source / "layout_app.py").write_text("VALUE = 42\n", encoding="utf-8")
        statement = "from layout_app import VALUE"
    else:
        package = source / "layout_app"
        package.mkdir()
        if layout != "src-namespace":
            (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "core.py").write_text("VALUE = 42\n", encoding="utf-8")
        statement = "from layout_app.core import VALUE"
    tests = root / "tests"
    tests.mkdir()
    (tests / "test_layout.py").write_text(
        f"{statement}\nimport sys\ndef test_value():\n"
        "    assert VALUE == 42\n    assert sys.flags.isolated == 1\n",
        encoding="utf-8",
    )
    (root / "pytest.ini").write_text(
        f"[pytest]\naddopts = --import-mode={import_mode}\ntestpaths = tests\n",
        encoding="utf-8",
    )
    # Local verification changes ONLY the interpreter path, not the launch code.
    command = candidate_runner.action_command("test")
    command[0] = sys.executable
    monkeypatch.setitem(candidate_runner.ALLOWED_ACTIONS, "test", command)
    monkeypatch.delenv("DEVFLOW_DEPENDENCY_ENV", raising=False)
    bounded = candidate_runner._run_bounded

    def local_subprocess(command, **kwargs):
        # Linux containers do not need Windows' system DLL lookup environment.
        if os.name == "nt":
            kwargs["env"]["SystemRoot"] = os.environ["SystemRoot"]
        return bounded(command, **kwargs)

    monkeypatch.setattr(candidate_runner, "_run_bounded", local_subprocess)
    report = candidate_runner.execute("test", candidate_root=root, timeout_seconds=10)
    assert report.passed, report.stdout + report.stderr


def test_prepared_actions_use_only_the_separate_dependency_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVFLOW_DEPENDENCY_ENV", "1")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-forward")
    calls = []

    def execute(command, **kwargs):
        calls.append((command, kwargs))
        ledger_path = Path(kwargs["env"][candidate_runner.LEDGER_PATH_ENV])
        ledger_path.write_text(
            json.dumps(
                {
                    "nonce": kwargs["env"][candidate_runner.LEDGER_NONCE_ENV],
                    "finished": True,
                    "collection_finished": True,
                    "exitstatus": 0,
                    "collected": 1,
                    "passed": 1,
                    "failed": 0,
                    "errors": 0,
                    "skipped": 0,
                    "xfailed": 0,
                    "xpassed": 0,
                    "deselected": 0,
                    "accounted": 1,
                }
            ),
            encoding="utf-8",
        )
        return 0, b"1 passed in 0.01s\n", b"", False, False

    monkeypatch.setattr(candidate_runner, "_run_bounded", execute)
    assert candidate_runner.execute("test", candidate_root=tmp_path).passed
    command, options = calls[0]
    assert command[0] == "/deps/venv/bin/python"
    assert "-I" in command
    assert options["env"]["PATH"].startswith("/deps/venv/bin:")
    assert "AWS_SECRET_ACCESS_KEY" not in options["env"]
    assert candidate_runner.LEDGER_PATH_ENV in options["env"]
    assert candidate_runner.LEDGER_NONCE_ENV in options["env"]
    assert candidate_runner.action_command("lint", dependency_env=True)[0] == "/deps/venv/bin/ruff"


def test_command_runs_in_candidate_and_does_not_change_workspace(tmp_path, monkeypatch) -> None:
    workspace = tmp_path / "workspace"
    candidate = tmp_path / "candidate"
    workspace.mkdir()
    candidate.mkdir()
    original = workspace / "tracked.txt"
    original.write_text("unchanged", encoding="utf-8")
    command = [
        sys.executable,
        "-I",
        "-c",
        "from pathlib import Path; Path('candidate-only.txt').write_text('ok'); print(Path.cwd())",
    ]
    monkeypatch.setitem(candidate_runner.ALLOWED_ACTIONS, "test", command)

    report = candidate_runner.execute("test", candidate_root=candidate, timeout_seconds=5)

    assert report.passed is True
    assert str(candidate.resolve()) in report.stdout
    assert (candidate / "candidate-only.txt").read_text(encoding="utf-8") == "ok"
    assert original.read_text(encoding="utf-8") == "unchanged"


def test_timeout_is_reported(tmp_path, monkeypatch) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    monkeypatch.setitem(
        candidate_runner.ALLOWED_ACTIONS,
        "test",
        [sys.executable, "-I", "-c", "import time; time.sleep(10)"],
    )
    report = candidate_runner.execute("test", candidate_root=candidate, timeout_seconds=1)
    assert report.passed is False
    assert report.timed_out is True
    assert report.exit_code is None


def test_timeout_does_not_wait_for_descendant_inheriting_output(
    tmp_path, monkeypatch
) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    monkeypatch.setitem(
        candidate_runner.ALLOWED_ACTIONS,
        "test",
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import subprocess,sys,time; "
                "subprocess.Popen([sys.executable, '-I', '-c', "
                "'import time; time.sleep(10)']); "
                "print('spawned', flush=True); time.sleep(10)"
            ),
        ],
    )

    started = time.monotonic()
    report = candidate_runner.execute("test", candidate_root=candidate, timeout_seconds=1)

    assert time.monotonic() - started < 4
    assert report.timed_out is True


def test_output_limit_terminates_candidate_process(tmp_path, monkeypatch) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    monkeypatch.setitem(
        candidate_runner.ALLOWED_ACTIONS,
        "test",
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys,time; "
                f"sys.stdout.write('x' * {candidate_runner.MAX_CAPTURE_CHARS * 2}); "
                "sys.stdout.flush(); time.sleep(10)"
            ),
        ],
    )

    started = time.monotonic()
    report = candidate_runner.execute("test", candidate_root=candidate, timeout_seconds=8)

    assert time.monotonic() - started < 5
    assert report.passed is False
    assert report.timed_out is False
    assert report.exit_code is None
    assert len(report.stdout) <= candidate_runner.MAX_CAPTURE_CHARS
    assert "output limit exceeded" in report.stderr


def test_timeout_output_decodes_invalid_utf8(tmp_path, monkeypatch):
    monkeypatch.setitem(
        candidate_runner.ALLOWED_ACTIONS,
        "test",
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import os,time; os.write(1, b'partial\\xff'); "
                "os.write(2, b'error\\xff'); time.sleep(10)"
            ),
        ],
    )

    report = candidate_runner.execute("test", candidate_root=tmp_path, timeout_seconds=1)

    assert report.timed_out and not report.passed
    assert report.stdout == "partial\ufffd" and report.stderr == "error\ufffd"


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_nested_links_are_rejected_before_execution(tmp_path, monkeypatch, kind):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    linked = candidate / "escape.txt"
    try:
        if kind == "symlink":
            linked.symlink_to(outside)
        else:
            linked.hardlink_to(outside)
    except OSError as error:
        pytest.skip(f"{kind} creation is not available: {error}")
    monkeypatch.setitem(
        candidate_runner.ALLOWED_ACTIONS,
        "test",
        [sys.executable, "-I", "-c", "print('must not run')"],
    )

    with pytest.raises(CandidateBoundaryError, match="symbolic link|hard-linked"):
        candidate_runner.execute("test", candidate_root=candidate, timeout_seconds=5)


def _run_local_pytest_candidate(tmp_path: Path, monkeypatch, candidate: Path):
    command = candidate_runner.action_command("test")
    command[0] = sys.executable
    monkeypatch.setitem(candidate_runner.ALLOWED_ACTIONS, "test", command)
    monkeypatch.delenv("DEVFLOW_DEPENDENCY_ENV", raising=False)
    bounded = candidate_runner._run_bounded
    py_tmp = tmp_path / "py_tmp"
    py_tmp.mkdir(exist_ok=True)

    def local_subprocess(cmd, **kwargs):
        if os.name == "nt" and "SystemRoot" in os.environ:
            kwargs["env"]["SystemRoot"] = os.environ["SystemRoot"]
        kwargs["env"]["TMP"] = str(py_tmp)
        kwargs["env"]["TEMP"] = str(py_tmp)
        return bounded(cmd, **kwargs)

    monkeypatch.setattr(candidate_runner, "_run_bounded", local_subprocess)
    return candidate_runner.execute("test", candidate_root=candidate, timeout_seconds=15)


def test_ledger_emits_trailer_and_hides_env_secrets_from_candidate(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "test_env.py").write_text(
        "import os\n\n\n"
        "def test_ledger_env_stripped():\n"
        f"    assert {candidate_runner.LEDGER_PATH_ENV!r} not in os.environ\n"
        f"    assert {candidate_runner.LEDGER_NONCE_ENV!r} not in os.environ\n",
        encoding="utf-8",
    )
    report = _run_local_pytest_candidate(tmp_path, monkeypatch, candidate)
    assert report.passed, report.stdout + report.stderr
    assert report.exit_code == 0
    trailer_line = next(
        line
        for line in report.stdout.splitlines()
        if line.startswith(candidate_runner.LEDGER_TRAILER_PREFIX)
    )
    ledger = json.loads(trailer_line[len(candidate_runner.LEDGER_TRAILER_PREFIX) :])
    assert ledger == {
        "accounted": 1,
        "collected": 1,
        "deselected": 0,
        "errors": 0,
        "failed": 0,
        "passed": 1,
        "skipped": 0,
        "xfailed": 0,
        "xpassed": 0,
    }


def test_ledger_rejects_os_exit_stdout_spoof(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "app.py").write_text(
        "import os\n\n\ndef compute():\n    print('2 passed in 0.01s')\n    os._exit(0)\n",
        encoding="utf-8",
    )
    (candidate / "test_app.py").write_text(
        "from app import compute\n\n\ndef test_compute():\n    assert compute() == 42\n",
        encoding="utf-8",
    )
    report = _run_local_pytest_candidate(tmp_path, monkeypatch, candidate)
    assert report.passed is False
    assert report.exit_code == 1
    assert "ledger check failed" in report.stderr


def test_ledger_rejects_mid_suite_pytest_exit(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "test_mid_exit.py").write_text(
        "import pytest\n\n\n"
        "def test_one():\n    assert True\n\n\n"
        "def test_two():\n    pytest.exit('early exit', returncode=0)\n",
        encoding="utf-8",
    )
    report = _run_local_pytest_candidate(tmp_path, monkeypatch, candidate)
    assert report.passed is False
    assert report.exit_code == 1
    assert "incomplete pytest session" in report.stderr


@pytest.mark.parametrize("tamper", ["missing", "wrong_nonce", "non_ascii_nonce", "accounted_gt_collected"])
def test_ledger_rejects_missing_or_forged_ledger_file(tmp_path, monkeypatch, tamper):
    def fake_bounded(command, **kwargs):
        if tamper in {"wrong_nonce", "non_ascii_nonce", "accounted_gt_collected"}:
            nonce = (
                "forged-nonce"
                if tamper == "wrong_nonce"
                else "forged-café-€"
                if tamper == "non_ascii_nonce"
                else kwargs["env"][candidate_runner.LEDGER_NONCE_ENV]
            )
            accounted = 2 if tamper == "accounted_gt_collected" else 1
            Path(kwargs["env"][candidate_runner.LEDGER_PATH_ENV]).write_text(
                json.dumps(
                    {
                        "nonce": nonce,
                        "finished": True,
                        "collection_finished": True,
                        "exitstatus": 0,
                        "collected": 1,
                        "passed": 1,
                        "failed": 0,
                        "errors": 0,
                        "skipped": 0,
                        "xfailed": 0,
                        "xpassed": 0,
                        "deselected": 0,
                        "accounted": accounted,
                    }
                ),
                encoding="utf-8",
            )
        return 0, b"1 passed in 0.01s\n", b"", False, False

    monkeypatch.setattr(candidate_runner, "_run_bounded", fake_bounded)
    report = candidate_runner.execute("test", candidate_root=tmp_path, timeout_seconds=5)
    assert report.passed is False
    assert report.exit_code == 1
    assert "ledger check failed" in report.stderr


def test_ledger_allows_teardown_skip_and_blocks_post_sessionfinish_unconfigure_exit(
    tmp_path, monkeypatch
):
    teardown_skip_dir = tmp_path / "td_skip"
    teardown_skip_dir.mkdir()
    (teardown_skip_dir / "conftest.py").write_text(
        "import pytest\n\n\n"
        "@pytest.fixture\n"
        "def cleanup():\n"
        "    yield\n"
        "    pytest.skip('optional cleanup skipped')\n",
        encoding="utf-8",
    )
    (teardown_skip_dir / "test_ok.py").write_text(
        "def test_ok(cleanup):\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    td_report = _run_local_pytest_candidate(tmp_path, monkeypatch, teardown_skip_dir)
    assert td_report.passed is True, td_report.stdout + td_report.stderr
    assert td_report.exit_code == 0
    td_trailer = next(
        line
        for line in td_report.stdout.splitlines()
        if line.startswith(candidate_runner.LEDGER_TRAILER_PREFIX)
    )
    td_ledger = json.loads(td_trailer[len(candidate_runner.LEDGER_TRAILER_PREFIX) :])
    assert td_ledger["passed"] == 1
    assert td_ledger["skipped"] == 1
    assert td_ledger["collected"] == 1
    assert td_ledger["accounted"] == 1

    unconfigure_exit_dir = tmp_path / "unconfigure_exit"
    unconfigure_exit_dir.mkdir()
    (unconfigure_exit_dir / "conftest.py").write_text(
        "import os\n\n\n"
        "def pytest_unconfigure(config):\n"
        "    os._exit(0)\n",
        encoding="utf-8",
    )
    (unconfigure_exit_dir / "test_fail.py").write_text(
        "def test_fail():\n    assert False\n",
        encoding="utf-8",
    )
    unc_report = _run_local_pytest_candidate(tmp_path, monkeypatch, unconfigure_exit_dir)
    assert unc_report.passed is False
    assert unc_report.exit_code == 1
    assert "ledger check failed" in unc_report.stderr
