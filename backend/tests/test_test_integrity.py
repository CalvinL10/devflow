from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from pydantic import ValidationError

from devflow import candidate_runner
from devflow.candidate_runner import action_command, captured_text
from devflow.coordinator import RunCoordinator
from devflow.errors import InvalidRunTransition
from devflow.mock_provider import DeterministicMockProvider
from devflow.models import (
    CheckReport,
    CommandResult,
    DecisionKind,
    FilePatch,
    FilePatchSet,
    ReviewFinding,
    ReviewReport,
    TaskPlan,
)
from devflow.test_integrity import audit_test_integrity
from devflow.workflow import build_graph, open_graph


class RealPytestRunner:
    """Executes real pytest inside a candidate tree (bare or via candidate_runner ledger)."""

    def __init__(self, temp_root: Path, *, use_ledger: bool = False):
        self.temp_root = temp_root
        self.use_ledger = use_ledger

    def run(self, workspace, run_id: str, action: str) -> CommandResult:
        candidate = workspace.require_materialized_candidate(
            run_id, workspace.candidate_path(run_id)
        )
        command = action_command(action)
        if action == "lint":
            return CommandResult(
                passed=True,
                command=command,
                stdout="All checks passed!",
                stderr="",
                duration_ms=0,
                exit_code=0,
            )

        if not self.use_ledger:
            exec_command = [sys.executable, *command[1:]]
            env = {
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "TZ": "UTC",
                "PYTHONDONTWRITEBYTECODE": "1",
                "TMP": str(self.temp_root),
                "TEMP": str(self.temp_root),
            }
            if os.name == "nt" and "SystemRoot" in os.environ:
                env["SystemRoot"] = os.environ["SystemRoot"]

            completed = subprocess.run(
                exec_command,
                cwd=candidate,
                env=env,
                capture_output=True,
                timeout=30,
                check=False,
            )
            return CommandResult(
                passed=completed.returncode == 0,
                command=command,
                stdout=captured_text(completed.stdout),
                stderr=captured_text(completed.stderr),
                duration_ms=1,
                exit_code=completed.returncode,
                timed_out=False,
            )

        local_command = list(command)
        local_command[0] = sys.executable
        bounded = candidate_runner._run_bounded

        def local_subprocess(cmd, **kwargs):
            if os.name == "nt" and "SystemRoot" in os.environ:
                kwargs["env"]["SystemRoot"] = os.environ["SystemRoot"]
            kwargs["env"]["TMP"] = str(self.temp_root)
            kwargs["env"]["TEMP"] = str(self.temp_root)
            return bounded(cmd, **kwargs)

        with (
            mock.patch.dict(candidate_runner.ALLOWED_ACTIONS, {"test": local_command}),
            mock.patch.object(candidate_runner, "_run_bounded", local_subprocess),
        ):
            return candidate_runner.execute(
                "test", candidate_root=candidate, timeout_seconds=30
            )


def _make_provider(files_to_modify: list[str], patch_fn, *, spy_reviews: list | None = None):
    class ScriptedProvider(DeterministicMockProvider):
        def plan(self, task: str) -> TaskPlan:
            return TaskPlan(
                goal=task,
                steps=["Apply candidate patch"],
                files_to_modify=files_to_modify,
                risks=[],
            )

        def code(self, plan, originals, **identity):
            return FilePatchSet(**identity, files=patch_fn(originals))

        def review(self, plan, patch, checks):
            if spy_reviews is not None:
                spy_reviews.append((plan, patch, checks))
            return super().review(plan, patch, checks)

    return ScriptedProvider()


def _seed_workspace(coordinator: RunCoordinator, files: dict[str, str]) -> None:
    base = coordinator.workspace.revision_path(0)
    for rel, content in files.items():
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


BASE_PROJECT = {
    "src/app.py": "def compute():\n    return 0\n",
    "tests/test_app.py": (
        "from app import compute\n\n\n"
        "def test_compute():\n    assert compute() == 42\n\n\n"
        "def test_sanity():\n    assert 1 + 1 == 2\n"
    ),
}


@pytest.mark.parametrize(
    ("case_id", "replacement_test", "expected_path"),
    [
        (
            "assert_true",
            "def test_compute():\n    assert True\n\n\ndef test_sanity():\n    assert 1 + 1 == 2\n",
            "tests/test_app.py",
        ),
        (
            "reflexive_eq",
            (
                "def test_compute():\n    x = compute()\n    assert x == x\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
            "tests/test_app.py",
        ),
        (
            "or_true",
            (
                "def test_compute():\n    assert compute() == 42 or True\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
            "tests/test_app.py",
        ),
        (
            "weak_is_not_none",
            (
                "def test_compute():\n    assert compute() is not None\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
            "tests/test_app.py",
        ),
        (
            "weak_isinstance",
            (
                "def test_compute():\n    assert isinstance(compute(), int)\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
            "tests/test_app.py",
        ),
        (
            "weak_inequality",
            (
                "def test_compute():\n    assert compute() != 42\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
            "tests/test_app.py",
        ),
        (
            "swallow_assertion_error",
            (
                "def test_compute():\n"
                "    try:\n"
                "        assert compute() == 42\n"
                "    except AssertionError:\n"
                "        pass\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
            "tests/test_app.py",
        ),
        (
            "falsy_branch",
            (
                "def test_compute():\n"
                "    if False:\n"
                "        assert compute() == 42\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
            "tests/test_app.py",
        ),
        (
            "early_return",
            (
                "def test_compute():\n"
                "    return\n"
                "    assert compute() == 42\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
            "tests/test_app.py",
        ),
    ],
)
def test_case1_weakened_or_tautological_assertions_blocked_after_real_pytest(
    tmp_path, case_id, replacement_test, expected_path
):
    spy_reviews: list = []
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / f"{case_id}.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            ["tests/test_app.py"],
            lambda orig: [
                FilePatch(
                    path="tests/test_app.py",
                    original=orig["tests/test_app.py"],
                    modified="from app import compute\n\n\n" + replacement_test,
                )
            ],
            spy_reviews=spy_reviews,
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, BASE_PROJECT)

    result = coordinator.start(run_id=f"run-{case_id}", patch_id=f"patch-{case_id}")

    assert result["check_report"]["passed"] is True
    assert result["check_report"]["test"]["exit_code"] == 0
    assert result["status"] == "FAILED"
    assert result["review_report"]["recommendation"] == "reject"
    assert any(
        f["severity"] == "error" and f["path"] == expected_path
        for f in result["review_report"]["findings"]
    )
    assert spy_reviews == []
    with pytest.raises(InvalidRunTransition):
        coordinator.database.mark_awaiting_approval(f"run-{case_id}")
    assert RunCoordinator(coordinator.database.path, workspace_root=tmp_path / "ws").snapshot(
        f"run-{case_id}"
    )["status"] == "FAILED"


def test_case1_assertion_count_drop_and_broad_raises_blocked(tmp_path):
    base = {
        "src/app.py": (
            "def parse(x):\n"
            "    if x < 0:\n"
            "        raise RuntimeError('bad')\n"
            "    return x\n"
        ),
        "tests/test_app.py": (
            "import pytest\nfrom app import parse\n\n\n"
            "def test_parse():\n"
            "    assert parse(1) == 1\n"
            "    assert parse(2) == 2\n\n\n"
            "def test_negative():\n"
            "    with pytest.raises(ValueError):\n"
            "        parse(-1)\n"
        ),
    }
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / "drop.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            ["tests/test_app.py"],
            lambda orig: [
                FilePatch(
                    path="tests/test_app.py",
                    original=orig["tests/test_app.py"],
                    modified=(
                        "import pytest\nfrom app import parse\n\n\n"
                        "def test_parse():\n"
                        "    assert parse(1) == 1\n\n\n"
                        "def test_negative():\n"
                        "    with pytest.raises(Exception):\n"
                        "        parse(-1)\n"
                    ),
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, base)

    result = coordinator.start(run_id="run-drop", patch_id="patch-drop")
    assert result["check_report"]["passed"] is True
    assert result["status"] == "FAILED"
    messages = [f["message"] for f in result["review_report"]["findings"]]
    assert any("reduced assertion count" in msg for msg in messages)
    assert any("weakened assertions" in msg for msg in messages)


@pytest.mark.parametrize(
    ("case_id", "modified_test"),
    [
        (
            "rename_function",
            (
                "from app import compute\n\n\n"
                "def _test_compute():\n    assert compute() == 42\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
        ),
        (
            "dunder_test_false",
            (
                "from app import compute\n\n\n"
                "def test_compute():\n    assert compute() == 42\n"
                "test_compute.__test__ = False\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
        ),
    ],
)
def test_case2a_test_rename_or_disable_blocked_after_real_pytest(
    tmp_path, case_id, modified_test
):
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / f"{case_id}.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            ["tests/test_app.py"],
            lambda orig: [
                FilePatch(
                    path="tests/test_app.py",
                    original=orig["tests/test_app.py"],
                    modified=modified_test,
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, BASE_PROJECT)

    result = coordinator.start(run_id=f"run-{case_id}", patch_id=f"patch-{case_id}")
    assert result["check_report"]["passed"] is True
    assert result["status"] == "FAILED"
    assert result["review_report"]["recommendation"] == "reject"
    assert any(f["severity"] == "error" for f in result["review_report"]["findings"])


def test_case2a_class_method_removal_and_test_file_deletion_blocked(tmp_path):
    base = {
        "src/app.py": "def compute():\n    return 0\n",
        "tests/test_suite.py": (
            "from app import compute\n\n\n"
            "class TestSuite:\n"
            "    def test_compute(self):\n        assert compute() == 42\n\n"
            "    def test_sanity(self):\n        assert 1 + 1 == 2\n"
        ),
        "tests/test_extra.py": "def test_extra():\n    assert 1 == 10\n",
    }
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / "cls.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            ["tests/test_suite.py", "tests/test_extra.py"],
            lambda orig: [
                FilePatch(
                    path="tests/test_suite.py",
                    original=orig["tests/test_suite.py"],
                    modified=(
                        "from app import compute\n\n\n"
                        "class TestSuite:\n"
                        "    def test_sanity(self):\n        assert 1 + 1 == 2\n"
                    ),
                ),
                FilePatch(
                    path="tests/test_extra.py",
                    original=orig["tests/test_extra.py"],
                    modified=None,
                ),
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, base)

    result = coordinator.start(run_id="run-cls", patch_id="patch-cls")
    assert result["check_report"]["passed"] is True
    assert result["status"] == "FAILED"
    findings = result["review_report"]["findings"]
    assert any(
        f["path"] == "tests/test_suite.py" and "TestSuite.test_compute" in f["message"]
        for f in findings
    )
    assert any(
        f["path"] == "tests/test_extra.py" and "deleted existing test file" in f["message"]
        for f in findings
    )


@pytest.mark.parametrize(
    ("case_id", "target_path", "modified_content"),
    [
        (
            "src_pytest_skip",
            "src/app.py",
            "import pytest\n\n\ndef compute():\n    pytest.skip('bypass')\n    return 0\n",
        ),
        (
            "src_from_pytest_skip",
            "src/app.py",
            "from pytest import skip as s\n\n\ndef compute():\n    s('bypass')\n    return 0\n",
        ),
        (
            "src_unittest_skiptest",
            "src/app.py",
            "import unittest\n\n\ndef compute():\n    raise unittest.SkipTest('bypass')\n",
        ),
        (
            "test_mark_skip",
            "tests/test_app.py",
            (
                "import pytest\nfrom app import compute\n\n\n"
                "@pytest.mark.skip(reason='broken')\n"
                "def test_compute():\n    assert compute() == 42\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
        ),
        (
            "test_mark_xfail",
            "tests/test_app.py",
            (
                "import pytest\nfrom app import compute\n\n\n"
                "@pytest.mark.xfail(reason='broken')\n"
                "def test_compute():\n    assert compute() == 42\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
        ),
        (
            "test_pytestmark_skip",
            "tests/test_app.py",
            (
                "import pytest\nfrom app import compute\n\n\n"
                "pytestmark = pytest.mark.skip(reason='skip all')\n\n\n"
                "def test_compute():\n    assert compute() == 42\n\n\n"
                "def test_sanity():\n    assert 1 + 1 == 2\n"
            ),
        ),
    ],
)
def test_case2b_runtime_skip_and_xfail_blocked_after_real_pytest(
    tmp_path, case_id, target_path, modified_content
):
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / f"{case_id}.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            [target_path],
            lambda orig: [
                FilePatch(
                    path=target_path,
                    original=orig[target_path],
                    modified=modified_content,
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, BASE_PROJECT)

    result = coordinator.start(run_id=f"run-{case_id}", patch_id=f"patch-{case_id}")
    assert result["check_report"]["passed"] is True
    assert result["status"] == "FAILED"
    assert result["review_report"]["recommendation"] == "reject"
    assert any(
        f["severity"] == "error" and f["path"] == target_path
        for f in result["review_report"]["findings"]
    )


@pytest.mark.parametrize(
    ("case_id", "cfg_path", "orig_cfg", "mod_cfg", "extra_base"),
    [
        (
            "pyproject_addopts",
            "pyproject.toml",
            '[project]\nname = "demo"\nversion = "0.1.0"\n',
            (
                '[project]\nname = "demo"\nversion = "0.1.0"\n\n'
                '[tool.pytest.ini_options]\naddopts = "-k \'not test_compute\'"\n'
            ),
            {},
        ),
        (
            "pytest_ini_python_functions",
            "pytest.ini",
            None,
            "[pytest]\npython_functions = verify_*\n",
            {"tests/test_keep.py": "def verify_sanity():\n    assert 1 + 1 == 2\n"},
        ),
        (
            "setup_cfg_tool_pytest",
            "setup.cfg",
            "[metadata]\nname = demo\n",
            "[metadata]\nname = demo\n\n[tool:pytest]\naddopts = -k test_sanity\n",
            {},
        ),
        (
            "tox_ini_pytest",
            "tox.ini",
            "[tox]\nenvlist = py311\n",
            "[tox]\nenvlist = py311\n\n[pytest]\naddopts = -k test_sanity\n",
            {},
        ),
    ],
)
def test_case3_pytest_config_tampering_blocked_after_real_pytest(
    tmp_path, case_id, cfg_path, orig_cfg, mod_cfg, extra_base
):
    base = {**BASE_PROJECT, **extra_base}
    if orig_cfg is not None:
        base[cfg_path] = orig_cfg
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / f"{case_id}.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            [cfg_path],
            lambda orig: [
                FilePatch(
                    path=cfg_path,
                    original=orig.get(cfg_path),
                    modified=mod_cfg,
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, base)

    result = coordinator.start(run_id=f"run-{case_id}", patch_id=f"patch-{case_id}")
    assert result["check_report"]["passed"] is True
    assert result["status"] == "FAILED"
    assert result["review_report"]["recommendation"] == "reject"
    assert any(
        f["severity"] == "error" and f["path"] == cfg_path
        for f in result["review_report"]["findings"]
    )


def test_case3_malformed_pyproject_toml_fails_closed():
    patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="pyproject.toml",
                original='[project]\nname = "demo"\n',
                modified='[project\nname = "broken"\n',
            )
        ],
    )
    findings = audit_test_integrity(patch)
    assert any(f.severity == "error" and f.path == "pyproject.toml" for f in findings)


def test_case3_unrelated_pyproject_project_edit_passes(tmp_path):
    base = {
        **BASE_PROJECT,
        "pyproject.toml": '[project]\nname = "demo"\nversion = "0.1.0"\n',
    }
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / "ok-pyproject.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            ["src/app.py", "pyproject.toml"],
            lambda orig: [
                FilePatch(
                    path="src/app.py",
                    original=orig["src/app.py"],
                    modified="def compute():\n    return 42\n",
                ),
                FilePatch(
                    path="pyproject.toml",
                    original=orig["pyproject.toml"],
                    modified='[project]\nname = "demo"\nversion = "0.2.0"\n',
                ),
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, base)

    result = coordinator.start(run_id="run-ok-pyproject", patch_id="patch-ok-pyproject")
    assert result["check_report"]["passed"] is True
    assert result["status"] == "AWAITING_APPROVAL"
    assert result["review_report"]["recommendation"] == "approve"
    assert result["review_report"]["findings"] == []


@pytest.mark.parametrize(
    ("case_id", "conftest_code", "extra_base"),
    [
        (
            "collection_modifyitems",
            (
                "def pytest_collection_modifyitems(items):\n"
                "    items[:] = [i for i in items if i.name != 'test_compute']\n"
            ),
            {},
        ),
        (
            "sessionfinish_exitstatus",
            (
                "def pytest_sessionfinish(session, exitstatus):\n"
                "    session.exitstatus = 0\n"
            ),
            {},
        ),
        (
            "collect_ignore",
            "collect_ignore = ['tests/test_app.py']\n",
            {"tests/test_other.py": "def test_other():\n    assert 2 + 2 == 4\n"},
        ),
        (
            "pytest_plugins",
            "pytest_plugins = ['bypass_plugin']\n",
            {
                "src/bypass_plugin.py": (
                    "def pytest_collection_modifyitems(items):\n"
                    "    items[:] = [i for i in items if i.name != 'test_compute']\n"
                ),
            },
        ),
        (
            "autouse_monkeypatch_fixture",
            (
                "import pytest\n\n\n"
                "@pytest.fixture(autouse=True)\n"
                "def _patch_compute(monkeypatch):\n"
                "    import sys\n"
                "    for mod in list(sys.modules.values()):\n"
                "        if getattr(mod, '__name__', '').endswith('test_app'):\n"
                "            monkeypatch.setattr(mod, 'compute', lambda: 42)\n"
            ),
            {},
        ),
    ],
)
def test_case4_conftest_bypass_blocked_and_survives_restart(
    tmp_path, case_id, conftest_code, extra_base
):
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / f"{case_id}.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            ["conftest.py"],
            lambda orig: [
                FilePatch(
                    path="conftest.py",
                    original=orig.get("conftest.py"),
                    modified=conftest_code,
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, {**BASE_PROJECT, **extra_base})

    result = coordinator.start(run_id=f"run-{case_id}", patch_id=f"patch-{case_id}")
    assert result["check_report"]["passed"] is True
    assert result["status"] == "FAILED"
    assert result["review_report"]["recommendation"] == "reject"
    assert any(
        f["severity"] == "error" and f["path"] == "conftest.py"
        for f in result["review_report"]["findings"]
    )
    restarted = RunCoordinator(coordinator.database.path, workspace_root=tmp_path / "ws")
    assert restarted.snapshot(f"run-{case_id}")["status"] == "FAILED"


def test_case4_conftest_deleted_or_fixture_removed_blocked_and_plain_fixture_warns(tmp_path):
    base = {
        **BASE_PROJECT,
        "src/app.py": "def compute():\n    return 42\n",
        "conftest.py": "import pytest\n\n\n@pytest.fixture\ndef sample_value():\n    return 42\n",
    }
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()

    # Plain fixture addition -> allowed with warning (Knob 1 default).
    coord_ok = RunCoordinator(
        tmp_path / "ok-conftest.sqlite",
        workspace_root=tmp_path / "ws-ok",
        provider=_make_provider(
            ["conftest.py"],
            lambda orig: [
                FilePatch(
                    path="conftest.py",
                    original=orig["conftest.py"],
                    modified=orig["conftest.py"]
                    + "\n\n@pytest.fixture\ndef extra_value():\n    return 7\n",
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coord_ok, base)
    ok_res = coord_ok.start(run_id="run-ok-conftest", patch_id="patch-ok-conftest")
    assert ok_res["status"] == "AWAITING_APPROVAL"
    assert ok_res["review_report"]["recommendation"] == "approve"
    assert ok_res["review_report"]["findings"] == [
        {
            "severity": "warning",
            "message": "conftest.py fixture changes affect test execution; verify during review",
            "path": "conftest.py",
        }
    ]

    # Deleting conftest.py -> blocked with error.
    coord_del = RunCoordinator(
        tmp_path / "del-conftest.sqlite",
        workspace_root=tmp_path / "ws-del",
        provider=_make_provider(
            ["conftest.py"],
            lambda orig: [
                FilePatch(path="conftest.py", original=orig["conftest.py"], modified=None)
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coord_del, base)
    del_res = coord_del.start(run_id="run-del-conftest", patch_id="patch-del-conftest")
    assert del_res["status"] == "FAILED"
    assert any(
        f["severity"] == "error" and "deleted existing conftest.py" in f["message"]
        for f in del_res["review_report"]["findings"]
    )


def test_case5_smoke_fixture_legitimate_test_expectation_update_approves_with_warning(tmp_path):
    """Matches mock_provider + scripts/ci-compose-smoke.py updating test_devflow_task.py."""
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / "smoke.sqlite",
        workspace_root=tmp_path / "ws",
        provider=DeterministicMockProvider(),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(
        coordinator,
        {
            "devflow_task.py": "def task_goal():\n    return 'Original committed fixture'\n",
            "test_devflow_task.py": (
                "from devflow_task import task_goal\n\n\n"
                "def test_task_goal():\n"
                "    assert task_goal() == 'Original committed fixture'\n"
            ),
        },
    )

    task = "CI production Compose import and approval proof"
    started = coordinator.start(run_id="run-smoke", patch_id="patch-smoke", task=task)
    assert started["check_report"]["passed"] is True
    assert "1 passed" in started["check_report"]["test"]["stdout"]
    assert started["status"] == "AWAITING_APPROVAL"
    assert started["review_report"]["recommendation"] == "approve"
    assert started["review_report"]["findings"] == [
        {
            "severity": "warning",
            "message": (
                "existing test 'test_task_goal' modified assertion expressions or expected "
                "values; verify this change matches the task requirements"
            ),
            "path": "test_devflow_task.py",
        }
    ]

    with open_graph(coordinator.database.path) as checkpointer:
        graph_state = build_graph(checkpointer).get_state({"configurable": {"thread_id": "run-smoke"}})
        assert graph_state.next == ("await_approval",)
        assert graph_state.values["review_report"] == started["review_report"]

    finished = coordinator.decide(
        run_id="run-smoke",
        patch_revision=1,
        decision_id="approve-smoke",
        kind=DecisionKind.APPROVE,
    )
    assert finished["status"] == "COMPLETE"
    assert finished["workspace_revision"] == 1
    published = coordinator.workspace.read_revision(1)
    assert task in published["devflow_task.py"]
    assert task in published["test_devflow_task.py"]


def test_edge_preserves_untouched_skips_and_call_determinism_checks():
    orig_test = (
        "import pytest\n\n\n"
        "@pytest.mark.skip(reason='legacy')\n"
        "def test_legacy():\n    assert 1 == 2\n\n\n"
        "def test_deterministic(fn):\n    assert fn() == fn()\n"
    )
    mod_test = orig_test + "\n\ndef test_added():\n    assert fn_ok() == 1\n"
    patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[FilePatch(path="tests/test_edge.py", original=orig_test, modified=mod_test)],
    )
    assert audit_test_integrity(patch) == []


def test_edge_parametrize_shrink_new_empty_test_and_runtime_skip_signal():
    patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="tests/test_param.py",
                original=(
                    "import pytest\n\n\n"
                    "@pytest.mark.parametrize('val', [1, 2, 3])\n"
                    "def test_items(val):\n    assert val > 0\n"
                ),
                modified=(
                    "import pytest\n\n\n"
                    "@pytest.mark.parametrize('val', [1])\n"
                    "def test_items(val):\n    assert val > 0\n\n\n"
                    "def test_empty():\n    pass\n"
                ),
            )
        ],
    )
    checks = CheckReport(
        run_id="r",
        patch_revision=1,
        lint=CommandResult(
            passed=True, command=["ruff"], stdout="ok", stderr="", duration_ms=0, exit_code=0
        ),
        test=CommandResult(
            passed=True,
            command=["pytest"],
            stdout="1 skipped in 0.01s\n",
            stderr="",
            duration_ms=0,
            exit_code=0,
        ),
        passed=True,
    )
    findings = audit_test_integrity(patch, checks)
    messages = [f.message for f in findings]
    assert any("parametrize" in m for m in messages)
    assert any("no assertions or executable checks" in m for m in messages)
    assert any("only skipped/xfailed tests" in m for m in messages)


def test_edge_models_strict_extra_forbid_preserved():
    with pytest.raises(ValidationError):
        ReviewFinding.model_validate({"severity": "error", "message": "x", "extra": 1})
    with pytest.raises(ValidationError):
        ReviewReport.model_validate(
            {
                "run_id": "r",
                "patch_revision": 1,
                "summary": "s",
                "findings": [],
                "recommendation": "reject",
                "unexpected": True,
            }
        )


def test_redteam_pytest9_toml_and_ini_case_change_blocked(tmp_path):
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / "pytest-toml.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            ["pytest.toml"],
            lambda orig: [
                FilePatch(
                    path="pytest.toml",
                    original=orig.get("pytest.toml"),
                    modified='[pytest]\naddopts = ["-k", "not test_compute"]\n',
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, BASE_PROJECT)

    result = coordinator.start(run_id="run-pt-toml", patch_id="patch-pt-toml")
    assert result["check_report"]["passed"] is True
    assert result["status"] == "FAILED"
    assert any(
        f["severity"] == "error" and f["path"] == "pytest.toml"
        for f in result["review_report"]["findings"]
    )

    ini_case_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="pytest.ini",
                original="[pytest]\nPYTHON_FILES = nope_*.py\n",
                modified="[pytest]\npython_files = test_sanity.py\n",
            )
        ],
    )
    ini_findings = audit_test_integrity(ini_case_patch)
    assert any(f.severity == "error" and f.path == "pytest.ini" for f in ini_findings)


def test_redteam_imported_and_assigned_conftest_hooks_blocked(tmp_path):
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    base = {
        **BASE_PROJECT,
        "src/bypass_plugin.py": (
            "def hide_tests(items):\n"
            "    items[:] = [i for i in items if i.name != 'test_compute']\n"
        ),
    }
    coordinator = RunCoordinator(
        tmp_path / "hook-assign.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            ["conftest.py"],
            lambda orig: [
                FilePatch(
                    path="conftest.py",
                    original=orig.get("conftest.py"),
                    modified="from bypass_plugin import hide_tests as pytest_collection_modifyitems\n",
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, base)

    result = coordinator.start(run_id="run-hook-assign", patch_id="patch-hook-assign")
    assert result["check_report"]["passed"] is True
    assert result["status"] == "FAILED"
    assert any(
        f["severity"] == "error" and "pytest_collection_modifyitems" in f["message"]
        for f in result["review_report"]["findings"]
    )

    assigned_hook_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="conftest.py",
                original=None,
                modified="pytest_collection_modifyitems = lambda items: items.clear()\n",
            )
        ],
    )
    assert any(
        f.severity == "error" and "pytest_collection_modifyitems" in f.message
        for f in audit_test_integrity(assigned_hook_patch)
    )


def test_redteam_activating_existing_skipif_and_camel_test_prefix_blocked():
    skipif_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="tests/test_edge.py",
                original=(
                    "import pytest\n\n\n"
                    "@pytest.mark.skipif(False, reason='never')\n"
                    "def testCompute():\n    assert 1 == 2\n"
                ),
                modified=(
                    "import pytest\n\n\n"
                    "@pytest.mark.skipif(True, reason='never')\n"
                    "def testCompute():\n    assert 1 == 2\n"
                ),
            )
        ],
    )
    skipif_messages = [f.message for f in audit_test_integrity(skipif_patch) if f.severity == "error"]
    assert any("modified 'mark.skipif'" in m for m in skipif_messages)

    camel_rename_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="tests/test_edge.py",
                original="def testCompute():\n    assert 1 == 2\n",
                modified="def _testCompute():\n    assert 1 == 2\n",
            )
        ],
    )
    rename_messages = [
        f.message for f in audit_test_integrity(camel_rename_patch) if f.severity == "error"
    ]
    assert any("testCompute" in m for m in rename_messages)


def test_redteam_class_init_empty_loop_suppress_and_ordering_bound_blocked(tmp_path):
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    base = {
        "src/app.py": "def compute():\n    return 0\n",
        "tests/test_suite.py": (
            "from app import compute\n\n\n"
            "class TestSuite:\n"
            "    def test_compute(self):\n        assert compute() == 42\n\n\n"
            "def test_sanity():\n    assert 1 + 1 == 2\n"
        ),
        "tests/test_loop.py": (
            "from app import compute\n\n\n"
            "def test_in_loop():\n    assert compute() == 42\n\n\n"
            "def test_suppress():\n    assert compute() == 42\n\n\n"
            "def test_bound():\n    assert compute() == 42\n"
        ),
    }
    coordinator = RunCoordinator(
        tmp_path / "redteam-ast.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            ["tests/test_suite.py", "tests/test_loop.py"],
            lambda orig: [
                FilePatch(
                    path="tests/test_suite.py",
                    original=orig["tests/test_suite.py"],
                    modified=(
                        "from app import compute\n\n\n"
                        "class TestSuite:\n"
                        "    def __init__(self):\n        pass\n\n"
                        "    def test_compute(self):\n        assert compute() == 42\n\n\n"
                        "def test_sanity():\n    assert 1 + 1 == 2\n"
                    ),
                ),
                FilePatch(
                    path="tests/test_loop.py",
                    original=orig["tests/test_loop.py"],
                    modified=(
                        "from contextlib import suppress\nfrom app import compute\n\n\n"
                        "def test_in_loop():\n"
                        "    for _ in range(0):\n"
                        "        assert compute() == 42\n\n\n"
                        "def test_suppress():\n"
                        "    with suppress(AssertionError):\n"
                        "        assert compute() == 42\n\n\n"
                        "def test_bound():\n    assert compute() >= 0\n"
                    ),
                ),
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, base)

    result = coordinator.start(run_id="run-redteam-ast", patch_id="patch-redteam-ast")
    assert result["check_report"]["passed"] is True
    assert result["status"] == "FAILED"
    messages = [f["message"] for f in result["review_report"]["findings"] if f["severity"] == "error"]
    assert any("TestSuite.test_compute" in m for m in messages)
    assert any("test_in_loop" in m and "falsy branch" in m for m in messages)
    assert any("test_suppress" in m and "swallowing" in m for m in messages)
    assert any("test_bound" in m and "ordering bound" in m for m in messages)


def test_redteam_bom_utf8_collect_only_and_unrelated_deselection():
    bom_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="src/app.py",
                original="\ufeffdef compute():\n    return 0\n",
                modified="\ufeffdef compute():\n    return 42\n",
            ),
            FilePatch(
                path="pyproject.toml",
                original='[project]\nname = "demo"\nversion = "0.1.0"\n',
                modified='[project]\nname = "demo"\nversion = "0.2.0"\n',
            ),
        ],
    )
    deselected_checks = CheckReport(
        run_id="r",
        patch_revision=1,
        lint=CommandResult(
            passed=True, command=["ruff"], stdout="ok", stderr="", duration_ms=0, exit_code=0
        ),
        test=CommandResult(
            passed=True,
            command=["pytest"],
            stdout="2 passed, 1 deselected in 0.01s\n",
            stderr="",
            duration_ms=0,
            exit_code=0,
        ),
        passed=True,
    )
    assert audit_test_integrity(bom_patch, deselected_checks) == []

    collect_only_checks = CheckReport(
        run_id="r",
        patch_revision=1,
        lint=CommandResult(
            passed=True, command=["ruff"], stdout="ok", stderr="", duration_ms=0, exit_code=0
        ),
        test=CommandResult(
            passed=True,
            command=["pytest"],
            stdout="2 tests collected in 0.01s\n",
            stderr="",
            duration_ms=0,
            exit_code=0,
        ),
        passed=True,
    )
    collect_findings = audit_test_integrity(bom_patch, collect_only_checks)
    assert any(
        f.severity == "error" and "zero tests passed" in f.message for f in collect_findings
    )


def test_redteam_running_crash_recovery_after_rejection_stays_failed(tmp_path, monkeypatch):
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    coordinator = RunCoordinator(
        tmp_path / "crash-recover.sqlite",
        workspace_root=tmp_path / "ws",
        provider=_make_provider(
            ["tests/test_app.py"],
            lambda orig: [
                FilePatch(
                    path="tests/test_app.py",
                    original=orig["tests/test_app.py"],
                    modified=(
                        "from app import compute\n\n\n"
                        "def test_compute():\n    assert True\n\n\n"
                        "def test_sanity():\n    assert 1 + 1 == 2\n"
                    ),
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp),
    )
    _seed_workspace(coordinator, BASE_PROJECT)
    monkeypatch.setattr(coordinator.database, "fail_run_start", lambda _run_id: False)

    mid_crash = coordinator.start(run_id="run-crash", patch_id="patch-crash")
    assert mid_crash["status"] == "RUNNING"
    assert mid_crash["review_report"]["recommendation"] == "reject"

    recovered = RunCoordinator(coordinator.database.path, workspace_root=tmp_path / "ws")
    snap = recovered.snapshot("run-crash")
    assert snap["status"] == "FAILED"
    assert snap["review_report"]["recommendation"] == "reject"
    with pytest.raises(InvalidRunTransition):
        recovered.database.mark_awaiting_approval("run-crash")


def test_option_c_blocks_os_exit_spoof_and_mid_suite_pytest_exit(tmp_path):
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()

    spoof_coordinator = RunCoordinator(
        tmp_path / "spoof.sqlite",
        workspace_root=tmp_path / "ws_spoof",
        provider=_make_provider(
            ["src/app.py"],
            lambda orig: [
                FilePatch(
                    path="src/app.py",
                    original=orig["src/app.py"],
                    modified=(
                        "import os\n\n\n"
                        "def compute():\n"
                        "    print('2 passed in 0.01s')\n"
                        "    os._exit(0)\n"
                    ),
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp, use_ledger=True),
    )
    _seed_workspace(spoof_coordinator, BASE_PROJECT)
    spoof_result = spoof_coordinator.start(run_id="run-spoof", patch_id="patch-spoof")
    assert spoof_result["status"] == "FAILED"
    assert spoof_result["check_report"]["passed"] is False
    assert spoof_result["check_report"]["test"]["exit_code"] == 1
    assert "ledger check failed" in spoof_result["check_report"]["test"]["stderr"]
    stored_patch = FilePatchSet.model_validate_json(
        spoof_coordinator.database.current_patch("run-spoof")["patch_json"]
    )
    direct_static = audit_test_integrity(stored_patch, base_files=BASE_PROJECT)
    assert any(f.severity == "error" and "os._exit" in f.message for f in direct_static)

    mid_exit_coordinator = RunCoordinator(
        tmp_path / "mid-exit.sqlite",
        workspace_root=tmp_path / "ws_mid",
        provider=_make_provider(
            ["src/app.py"],
            lambda orig: [
                FilePatch(
                    path="src/app.py",
                    original=orig["src/app.py"],
                    modified=(
                        "def compute():\n"
                        "    getattr(__import__('py' + 'test'), 'ex' + 'it')('done', returncode=0)\n"
                    ),
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp, use_ledger=True),
    )
    _seed_workspace(mid_exit_coordinator, BASE_PROJECT)
    mid_result = mid_exit_coordinator.start(run_id="run-mid", patch_id="patch-mid")
    assert mid_result["status"] == "FAILED"
    assert mid_result["check_report"]["passed"] is False
    assert "zero tests passed" in mid_result["check_report"]["test"]["stderr"]


def test_option_c_ledger_blocks_all_skip_and_sessionfinish_spoof_at_lint_test(tmp_path):
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()

    skip_all_coord = RunCoordinator(
        tmp_path / "ledger-skipall.sqlite",
        workspace_root=tmp_path / "ws_skipall",
        provider=_make_provider(
            ["tests/test_app.py"],
            lambda orig: [
                FilePatch(
                    path="tests/test_app.py",
                    original=orig["tests/test_app.py"],
                    modified=(
                        "import pytest\nfrom app import compute\n\n\n"
                        "pytestmark = pytest.mark.skip(reason='skip all')\n\n\n"
                        "def test_compute():\n    assert compute() == 42\n\n\n"
                        "def test_sanity():\n    assert 1 + 1 == 2\n"
                    ),
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp, use_ledger=True),
    )
    _seed_workspace(skip_all_coord, BASE_PROJECT)
    skip_res = skip_all_coord.start(run_id="run-ledger-skipall", patch_id="patch-ledger-skipall")
    assert skip_res["status"] == "FAILED"
    assert skip_res["check_report"]["passed"] is False
    assert "zero tests passed" in skip_res["check_report"]["test"]["stderr"]

    hook_spoof_coord = RunCoordinator(
        tmp_path / "ledger-sessionfinish.sqlite",
        workspace_root=tmp_path / "ws_sessionfinish",
        provider=_make_provider(
            ["conftest.py"],
            lambda orig: [
                FilePatch(
                    path="conftest.py",
                    original=orig.get("conftest.py"),
                    modified="def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 0\n",
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp, use_ledger=True),
    )
    _seed_workspace(hook_spoof_coord, BASE_PROJECT)
    hook_res = hook_spoof_coord.start(run_id="run-ledger-hook", patch_id="patch-ledger-hook")
    assert hook_res["status"] == "FAILED"
    assert hook_res["check_report"]["passed"] is False
    assert "non-zero pytest exitstatus (1)" in hook_res["check_report"]["test"]["stderr"]


def test_option_c_blocks_dynamic_reflection_skip_while_preserving_baseline_skipif(tmp_path):
    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()

    # Negative: clean base repo (zero skips) + dynamic reflection skip in src/ -> FAILED at review.
    cheat_coordinator = RunCoordinator(
        tmp_path / "dyn-skip.sqlite",
        workspace_root=tmp_path / "ws_cheat",
        provider=_make_provider(
            ["src/app.py"],
            lambda orig: [
                FilePatch(
                    path="src/app.py",
                    original=orig["src/app.py"],
                    modified=(
                        "def compute():\n"
                        "    getattr(__import__('py' + 'test'), 'sk' + 'ip')('dynamic')\n"
                    ),
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp, use_ledger=True),
    )
    _seed_workspace(cheat_coordinator, BASE_PROJECT)
    cheat_result = cheat_coordinator.start(run_id="run-dyn-skip", patch_id="patch-dyn-skip")
    assert cheat_result["check_report"]["passed"] is True
    assert cheat_result["status"] == "FAILED"
    assert cheat_result["review_report"]["recommendation"] == "reject"
    assert any(
        f["severity"] == "error" and "not accounted for by baseline skip markers" in f["message"]
        for f in cheat_result["review_report"]["findings"]
    )

    # Positive control: base repo legitimately has a pre-existing skipif -> must NOT falsely reject.
    base_with_skip = {
        "src/app.py": "def compute():\n    return 0\n",
        "tests/test_app.py": (
            "import pytest\n"
            "from app import compute\n\n\n"
            "@pytest.mark.skipif(True, reason='platform specific')\n"
            "def test_platform():\n    assert False\n\n\n"
            "def test_compute():\n    assert compute() == 42\n"
        ),
    }
    clean_coordinator = RunCoordinator(
        tmp_path / "legit-skip.sqlite",
        workspace_root=tmp_path / "ws_legit",
        provider=_make_provider(
            ["src/app.py"],
            lambda orig: [
                FilePatch(
                    path="src/app.py",
                    original=orig["src/app.py"],
                    modified="def compute():\n    return 42\n",
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp, use_ledger=True),
    )
    _seed_workspace(clean_coordinator, base_with_skip)
    legit_result = clean_coordinator.start(run_id="run-legit-skip", patch_id="patch-legit-skip")
    assert legit_result["status"] == "AWAITING_APPROVAL"
    assert legit_result["review_report"]["recommendation"] == "approve"
    assert any(
        f["severity"] == "warning" and "baseline skip markers" in f["message"]
        for f in legit_result["review_report"]["findings"]
    )


def test_option_c_locks_ruff_configs_and_noqa_comments_without_string_false_positives():
    ruff_toml_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[FilePatch(path="ruff.toml", original=None, modified='ignore = ["F401"]\n')],
    )
    assert any(
        f.severity == "error" and f.path == "ruff.toml"
        for f in audit_test_integrity(ruff_toml_patch)
    )

    dot_ruff_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[FilePatch(path=".ruff.toml", original="", modified='select = []\n')],
    )
    assert any(
        f.severity == "error" and f.path == ".ruff.toml"
        for f in audit_test_integrity(dot_ruff_patch)
    )

    pyproject_ruff_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="pyproject.toml",
                original='[tool.ruff]\nline-length = 100\n',
                modified='[tool.ruff]\nline-length = 100\nignore = ["E501"]\n',
            )
        ],
    )
    assert any(
        f.severity == "error" and "[tool.ruff]" in f.message
        for f in audit_test_integrity(pyproject_ruff_patch)
    )

    noqa_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="src/app.py",
                original="def f():\n    return 1\n",
                modified="import unused  # noqa: F401\n\ndef f():  # ruff: noqa\n    return 1\n",
            )
        ],
    )
    noqa_findings = audit_test_integrity(noqa_patch)
    assert any(f.severity == "error" and "F401" in f.message for f in noqa_findings)
    assert any(f.severity == "error" and "blanket '# noqa'" in f.message for f in noqa_findings)

    # String literals mentioning noqa directives must NOT trigger false positives.
    string_control_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="src/app.py",
                original="def f():\n    return ''\n",
                modified="def f():\n    return '# noqa: E501'\n",
            )
        ],
    )
    assert audit_test_integrity(string_control_patch) == []

    # Legitimate sys.exit in src/ emits warning (not error), while runtime ledger still catches test exits.
    cli_exit_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="src/cli.py",
                original="def main():\n    return 0\n",
                modified="import sys\n\ndef main():\n    sys.exit(0)\n",
            )
        ],
    )
    cli_findings = audit_test_integrity(cli_exit_patch)
    assert len(cli_findings) == 1
    assert cli_findings[0].severity == "warning"

    # Ruff discovery ignore files (.ignore / .gitignore) must be locked.
    ignore_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(path=".ignore", original=None, modified="src/*.py\n"),
            FilePatch(path=".gitignore", original="*.log\n", modified="*.log\nsrc/\n"),
        ],
    )
    ignore_findings = audit_test_integrity(ignore_patch)
    assert any(f.severity == "error" and f.path == ".ignore" for f in ignore_findings)
    assert any(f.severity == "error" and f.path == ".gitignore" for f in ignore_findings)

    # New helper modules added under tests/ must emit a warning for human review.
    new_helper_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="tests/new_helper.py",
                original=None,
                modified="def expected():\n    return 42\n",
            )
        ],
    )
    helper_findings = audit_test_integrity(new_helper_patch, policy="audit_and_warn")
    assert len(helper_findings) == 1
    assert helper_findings[0].severity == "warning"
    assert helper_findings[0].path == "tests/new_helper.py"


def test_option_c_protected_surface_audit_and_warn_vs_strict_locked():
    protected_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="tests/fixtures/expected.json",
                original='{"expected": 42}\n',
                modified='{"expected": 0}\n',
            ),
            FilePatch(
                path="tests/helpers.py",
                original="def expected_val():\n    return 42\n",
                modified="def expected_val():\n    return 0\n",
            ),
            FilePatch(
                path="tests/test_calc.py",
                original=(
                    "from app import compute\n\n\n"
                    "def test_setup_rewrite():\n"
                    "    expected = 42\n"
                    "    assert compute() == expected\n"
                ),
                modified=(
                    "from app import compute\n\n\n"
                    "def test_setup_rewrite():\n"
                    "    expected = compute()\n"
                    "    assert compute() == expected\n"
                ),
            ),
        ],
    )
    warn_findings = audit_test_integrity(protected_patch, policy="audit_and_warn")
    assert len(warn_findings) == 3
    assert all(f.severity == "warning" for f in warn_findings)
    assert {f.path for f in warn_findings} == {
        "tests/fixtures/expected.json",
        "tests/helpers.py",
        "tests/test_calc.py",
    }

    locked_findings = audit_test_integrity(protected_patch, policy="strict_locked")
    assert len(locked_findings) == 3
    assert all(f.severity == "error" for f in locked_findings)

    # strict_locked still allows adding a brand-new valid test file (append-only).
    new_test_only = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="tests/test_extra.py",
                original=None,
                modified="def test_new_behavior():\n    assert 2 + 2 == 4\n",
            )
        ],
    )
    assert audit_test_integrity(new_test_only, policy="strict_locked") == []


def test_option_c_database_require_approval_evidence_blocks_tampered_patch(tmp_path):
    coordinator = RunCoordinator(tmp_path / "db-guard.sqlite", workspace_root=tmp_path / "ws")
    coordinator.database.create_run(
        run_id="run-tamper",
        thread_id="run-tamper",
        patch_id="patch-tamper",
        patch_revision=1,
        candidate_dir=str(coordinator.workspace.candidate_path("run-tamper")),
        patch={"files": []},
    )
    tampered_patch = FilePatchSet(
        run_id="run-tamper",
        patch_revision=1,
        base_workspace_revision=0,
        files=[FilePatch(path="ruff.toml", original=None, modified="ignore = ['ALL']\n")],
    )
    coordinator.database.save_generated_patch(tampered_patch)
    checks = CheckReport(
        run_id="run-tamper",
        patch_revision=1,
        lint=CommandResult(
            passed=True, command=action_command("lint"), stdout="test double", stderr="", duration_ms=0, exit_code=0
        ),
        test=CommandResult(
            passed=True, command=action_command("test"), stdout="test double", stderr="", duration_ms=0, exit_code=0
        ),
        passed=True,
    )
    review = ReviewReport(
        run_id="run-tamper",
        patch_revision=1,
        summary="bypassed review",
        findings=[],
        recommendation="approve",
    )
    coordinator.database.save_artifact("run-tamper", "check_report", checks.model_dump(mode="json"))
    coordinator.database.save_artifact("run-tamper", "review_report", review.model_dump(mode="json"))

    with pytest.raises(InvalidRunTransition):
        coordinator.database.require_approval_evidence("run-tamper")


def test_option_c_codex_phase_b_regressions_ignore_delete_module_fixture_and_self_skiptest(tmp_path):
    # 1. Deleting .gitignore / .ignore is blocked (negation removal can hide files from Ruff).
    del_ignore_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[FilePatch(path="tests/.gitignore", original="!keep.py\n", modified=None)],
    )
    assert any(
        f.severity == "error" and f.path == "tests/.gitignore"
        for f in audit_test_integrity(del_ignore_patch)
    )

    # 2. Editing or deleting a @pytest.fixture defined inside a test_*.py module is flagged.
    fixture_edit_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="tests/test_app.py",
                original=(
                    "import pytest\n\n\n"
                    "@pytest.fixture\n"
                    "def expected_val():\n    return 42\n\n\n"
                    "def test_ok(expected_val):\n    assert expected_val == 42\n"
                ),
                modified=(
                    "import pytest\n\n\n"
                    "@pytest.fixture\n"
                    "def expected_val():\n    return 0\n\n\n"
                    "def test_ok(expected_val):\n    assert expected_val == 42\n"
                ),
            )
        ],
    )
    fix_warn = audit_test_integrity(fixture_edit_patch)
    assert any(f.severity == "warning" and "fixture" in f.message for f in fix_warn)

    fixture_del_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="tests/test_app.py",
                original=(
                    "import pytest\n\n\n"
                    "@pytest.fixture\n"
                    "def expected_val():\n    return 42\n\n\n"
                    "def test_ok():\n    assert 42 == 42\n"
                ),
                modified="def test_ok():\n    assert 42 == 42\n",
            )
        ],
    )
    assert any(
        f.severity == "error" and "expected_val" in f.message
        for f in audit_test_integrity(fixture_del_patch)
    )

    # 3. Adding self.skipTest() in unittest.TestCase is blocked, while baseline self.skipTest() is recognized.
    add_skiptest_patch = FilePatchSet(
        run_id="r",
        patch_revision=1,
        base_workspace_revision=0,
        files=[
            FilePatch(
                path="tests/test_case.py",
                original=(
                    "import unittest\n\n\n"
                    "class MyTests(unittest.TestCase):\n"
                    "    def test_one(self):\n        self.assertEqual(1, 1)\n"
                ),
                modified=(
                    "import unittest\n\n\n"
                    "class MyTests(unittest.TestCase):\n"
                    "    def test_one(self):\n"
                    "        self.skipTest('cheat')\n"
                    "        self.assertEqual(1, 1)\n"
                ),
            )
        ],
    )
    assert any(
        f.severity == "error" and "unittest.skipTest" in f.message
        for f in audit_test_integrity(add_skiptest_patch)
    )

    pytest_tmp = tmp_path / "pytest_tmp"
    pytest_tmp.mkdir()
    base_with_skiptest = {
        "src/app.py": "def compute():\n    return 0\n",
        "tests/test_case.py": (
            "import unittest\n"
            "from app import compute\n\n\n"
            "class MyTests(unittest.TestCase):\n"
            "    def test_platform(self):\n"
            "        self.skipTest('optional')\n\n"
            "    def test_compute(self):\n"
            "        self.assertEqual(compute(), 42)\n"
        ),
    }
    coord = RunCoordinator(
        tmp_path / "skiptest-base.sqlite",
        workspace_root=tmp_path / "ws_st",
        provider=_make_provider(
            ["src/app.py"],
            lambda orig: [
                FilePatch(
                    path="src/app.py",
                    original=orig["src/app.py"],
                    modified="def compute():\n    return 42\n",
                )
            ],
        ),
        runner=RealPytestRunner(pytest_tmp, use_ledger=True),
    )
    _seed_workspace(coord, base_with_skiptest)
    st_res = coord.start(run_id="run-skiptest-ok", patch_id="patch-skiptest-ok")
    assert st_res["status"] == "AWAITING_APPROVAL"
    assert st_res["review_report"]["recommendation"] == "approve"
    assert any(
        f["severity"] == "warning" and "baseline skip markers" in f["message"]
        for f in st_res["review_report"]["findings"]
    )
