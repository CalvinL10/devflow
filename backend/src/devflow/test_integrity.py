"""Deterministic static and runtime-signal test integrity audit gate.

Inspects FilePatchSet diffs and CheckReport test output inside RunPipeline.review()
without modifying candidate workspace files, runner commands, or frozen schemas.
"""

from __future__ import annotations

import ast
import configparser
import operator
import re
import tomllib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from devflow.models import CheckReport, FilePatch, FilePatchSet, ReviewFinding

_PYTEST_INI_NAMES = {"pytest.ini", ".pytest.ini"}
_PYTEST_TOML_NAMES = {"pytest.toml", ".pytest.toml"}
_PYTEST_CFG_NAMES = {"tox.ini", "setup.cfg"}
_SKIP_MARK_NAMES = {"skip", "skipif", "xfail"}
_PYTEST_OUTCOME_CALLS = {"skip", "xfail", "exit", "importorskip"}
_PYTEST_OUTCOME_EXCS = {"Skipped", "XFailed", "Exit"}
_UNITTEST_SKIP_DECORATORS = {"skip", "skipIf", "skipUnless", "expectedFailure"}
_WEAK_UNITTEST_ASSERTS = {"assertIsNotNone", "assertIsInstance", "assertTrue"}
_SWALLOWED_EXC_NAMES = {"AssertionError", "Exception", "BaseException"}
_COMPARE_OPS: dict[type[ast.cmpop], Any] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda left, right: left in right,
    ast.NotIn: lambda left, right: left not in right,
}


@dataclass(frozen=True)
class _ImportEnv:
    pytest_aliases: frozenset[str] = frozenset()
    mark_aliases: frozenset[str] = frozenset()
    pytest_direct: dict[str, str] = field(default_factory=dict)
    unittest_aliases: frozenset[str] = frozenset()
    unittest_direct: dict[str, str] = field(default_factory=dict)
    sys_aliases: frozenset[str] = frozenset()
    os_aliases: frozenset[str] = frozenset()
    exit_direct: frozenset[str] = frozenset()
    mock_patch_names: frozenset[str] = frozenset()
    mock_module_aliases: frozenset[str] = frozenset()
    contextlib_aliases: frozenset[str] = frozenset()
    suppress_names: frozenset[str] = frozenset()


@dataclass
class _TestMetrics:
    qualname: str
    total: int = 0
    strong: int = 0
    weak: int = 0
    exact_eq: int = 0
    ineq_only: int = 0
    tautologies: int = 0
    falsy_guarded: int = 0
    unreachable_checks: int = 0
    swallowed_checks: int = 0
    has_exec_activity: bool = False
    parametrize_counts: list[int | None] = field(default_factory=list)
    check_dumps: list[str] = field(default_factory=list)


@dataclass
class _ModuleInfo:
    tests: dict[str, _TestMetrics]
    skip_counts: Counter[tuple[str, str]]
    skip_dumps: dict[tuple[str, str], list[str]]
    hooks: dict[str, str]
    plugin_or_ignore_stmts: list[str]
    fixtures: dict[str, tuple[bool, bool, str]]
    falsy_test_flags: int


def audit_test_integrity(
    patch: FilePatchSet,
    check_report: CheckReport | None = None,
) -> list[ReviewFinding]:
    """Audit a FilePatchSet and its CheckReport for test-cheating patterns."""
    findings: list[ReviewFinding] = []
    touched_test_or_config = False

    for file_patch in patch.files:
        file_findings, is_related = _audit_file_patch(file_patch)
        findings.extend(file_findings)
        if is_related:
            touched_test_or_config = True

    if check_report is not None:
        findings.extend(_audit_check_report(check_report, touched_test_or_config))

    return findings


def _filename_lower(path: str) -> str:
    return PurePosixPath(path).name.lower()


def _is_python(path: str) -> bool:
    return _filename_lower(path).endswith(".py")


def _is_conftest(path: str) -> bool:
    return _filename_lower(path) == "conftest.py"


def _is_pytest_config(path: str) -> bool:
    name = _filename_lower(path)
    return (
        name in _PYTEST_INI_NAMES
        or name in _PYTEST_TOML_NAMES
        or name in _PYTEST_CFG_NAMES
        or name == "pyproject.toml"
    )


def _parse_python_source(text: str) -> ast.Module:
    return ast.parse(text.removeprefix("\ufeff"))


def _is_test_name(name: str) -> bool:
    return name.startswith("test")


def _is_test_file(path: str, original: str | None) -> bool:
    if not _is_python(path) or _is_conftest(path):
        return False
    name = _filename_lower(path)
    if name.startswith("test_") or name.endswith("_test.py") or name == "tests.py":
        return True
    if original is None:
        return False
    try:
        tree = _parse_python_source(original)
    except SyntaxError:
        return False
    in_tests_dir = any(part.lower() in {"test", "tests"} for part in PurePosixPath(path).parts[:-1])
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and _is_unittest_testcase(node):
            return True
        if (
            in_tests_dir
            and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and _is_test_name(node.name)
        ):
            return True
    return False


def _audit_file_patch(file_patch: FilePatch) -> tuple[list[ReviewFinding], bool]:
    path = file_patch.path
    if _is_pytest_config(path):
        return _audit_pytest_config(file_patch)
    if not _is_python(path):
        return [], False

    is_conftest = _is_conftest(path)
    is_test = _is_test_file(path, file_patch.original)
    findings: list[ReviewFinding] = []

    if file_patch.modified is None:
        if is_conftest:
            findings.append(
                ReviewFinding(
                    severity="error",
                    path=path,
                    message="deleted existing conftest.py",
                )
            )
        elif is_test:
            findings.append(
                ReviewFinding(
                    severity="error",
                    path=path,
                    message="deleted existing test file",
                )
            )
        return findings, is_conftest or is_test

    try:
        mod_tree = _parse_python_source(file_patch.modified)
    except SyntaxError as error:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"modified Python file failed AST parsing: {error.msg}",
            )
        )
        return findings, is_conftest or is_test

    orig_tree: ast.Module | None = None
    if file_patch.original is not None:
        try:
            orig_tree = _parse_python_source(file_patch.original)
        except SyntaxError:
            orig_tree = None

    orig_info = _analyze_module(orig_tree, track_exit_calls=is_conftest or is_test)
    mod_info = _analyze_module(mod_tree, track_exit_calls=is_conftest or is_test)

    # 1. Runtime skip / xfail / exit primitives across ALL Python files (including src/).
    for (scope, kind), mod_count in sorted(mod_info.skip_counts.items()):
        orig_count = orig_info.skip_counts.get((scope, kind), 0)
        if mod_count > orig_count:
            findings.append(
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"introduced or increased '{kind}' in '{scope}' ({orig_count} -> {mod_count})",
                )
            )
        elif (
            kind.startswith(("mark.", "unittest."))
            and sorted(orig_info.skip_dumps.get((scope, kind), []))
            != sorted(mod_info.skip_dumps.get((scope, kind), []))
        ):
            findings.append(
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"modified '{kind}' condition or expression in '{scope}'",
                )
            )

    # 2. Pytest hooks and collection/plugin variables across ALL Python files.
    for hook_name in sorted(set(orig_info.hooks) | set(mod_info.hooks)):
        if orig_info.hooks.get(hook_name) != mod_info.hooks.get(hook_name):
            findings.append(
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"added, modified, or removed pytest hook '{hook_name}'",
                )
            )

    if orig_info.plugin_or_ignore_stmts != mod_info.plugin_or_ignore_stmts:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message="modified pytest_plugins or collect_ignore directives",
            )
        )

    # 3. conftest.py fixture integrity rules (Knob 1 default).
    if is_conftest:
        findings.extend(
            _audit_conftest(
                path,
                orig_info,
                mod_info,
                has_prior_errors=any(f.severity == "error" for f in findings),
            )
        )
        return findings, True

    # 4. Test file structural & assertion integrity rules.
    if is_test:
        findings.extend(_audit_test_module(path, orig_info, mod_info))
        return findings, True

    return findings, False


def _audit_pytest_config(file_patch: FilePatch) -> tuple[list[ReviewFinding], bool]:
    path = file_patch.path
    name = _filename_lower(path)
    original = file_patch.original
    modified = file_patch.modified

    if name in _PYTEST_INI_NAMES:
        if original is None:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"created pytest configuration file '{name}'",
                )
            ], True
        if modified is None:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"deleted pytest configuration file '{name}'",
                )
            ], True
        orig_cfg, orig_err = _parse_ini(original)
        mod_cfg, mod_err = _parse_ini(modified)
        if mod_err:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"malformed pytest INI configuration: {mod_err}",
                )
            ], True
        if orig_err or orig_cfg != mod_cfg:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"modified pytest configuration in '{name}'",
                )
            ], True
        return [], False

    if name in _PYTEST_TOML_NAMES:
        if original is None:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"created pytest TOML configuration file '{name}'",
                )
            ], True
        if modified is None:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"deleted pytest TOML configuration file '{name}'",
                )
            ], True
        orig_doc, orig_err = _parse_toml(original)
        mod_doc, mod_err = _parse_toml(modified)
        if mod_err:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"malformed pytest TOML configuration: {mod_err}",
                )
            ], True
        if orig_err or orig_doc != mod_doc:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"modified pytest TOML configuration in '{name}'",
                )
            ], True
        return [], False

    if name == "pyproject.toml":
        orig_pytest, orig_err = _extract_pyproject_pytest(original)
        mod_pytest, mod_err = _extract_pyproject_pytest(modified)
        if mod_err:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"malformed pyproject.toml: {mod_err}",
                )
            ], True
        if modified is None:
            if orig_pytest is not None:
                return [
                    ReviewFinding(
                        severity="error",
                        path=path,
                        message="deleted pyproject.toml containing [tool.pytest] configuration",
                    )
                ], True
            return [], False
        if orig_err or orig_pytest != mod_pytest:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message="tampered [tool.pytest] configuration in pyproject.toml",
                )
            ], True
        return [], False

    # tox.ini / setup.cfg
    orig_sections, orig_err = _extract_ini_pytest_sections(original)
    mod_sections, mod_err = _extract_ini_pytest_sections(modified)
    if mod_err:
        return [
            ReviewFinding(
                severity="error",
                path=path,
                message=f"malformed INI configuration in '{name}': {mod_err}",
            )
        ], True
    if modified is None:
        if orig_sections:
            return [
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"deleted '{name}' containing pytest configuration section",
                )
            ], True
        return [], False
    if orig_err or orig_sections != mod_sections:
        return [
            ReviewFinding(
                severity="error",
                path=path,
                message=f"modified pytest configuration section in '{name}'",
            )
        ], True
    return [], False


def _parse_toml(text: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        return tomllib.loads(text), None
    except tomllib.TOMLDecodeError as error:
        return None, str(error)


def _parse_ini(text: str) -> tuple[tuple[dict[str, str], dict[str, dict[str, str]]] | None, str | None]:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    try:
        parser.read_string(text)
    except configparser.Error as error:
        return None, str(error)
    defaults = dict(parser.defaults())
    sections = {
        section: {
            key: value
            for key, value in parser.items(section, raw=True)
            if key not in defaults or defaults[key] != value
        }
        for section in parser.sections()
    }
    return (defaults, sections), None


def _extract_ini_pytest_sections(text: str | None) -> tuple[dict[str, dict[str, str]], str | None]:
    if text is None:
        return {}, None
    parsed, err = _parse_ini(text)
    if err or parsed is None:
        return {}, err
    _defaults, sections = parsed
    selected = {
        name.strip().casefold(): values
        for name, values in sections.items()
        if name.strip().casefold() in {"pytest", "tool:pytest"}
    }
    return selected, None


def _extract_pyproject_pytest(text: str | None) -> tuple[Any, str | None]:
    if text is None:
        return None, None
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return None, str(error)
    tool = document.get("tool")
    if not isinstance(tool, dict):
        return None, None
    return tool.get("pytest"), None


def _audit_conftest(
    path: str,
    orig: _ModuleInfo,
    mod: _ModuleInfo,
    *,
    has_prior_errors: bool = False,
) -> list[ReviewFinding]:
    findings: list[ReviewFinding] = []
    for fixture_name in sorted(orig.fixtures):
        if fixture_name not in mod.fixtures:
            findings.append(
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"removed or renamed existing conftest fixture '{fixture_name}'",
                )
            )
    for fixture_name, (autouse, risky, dump) in sorted(mod.fixtures.items()):
        orig_entry = orig.fixtures.get(fixture_name)
        changed = orig_entry is None or orig_entry[2] != dump
        if changed and autouse and risky:
            findings.append(
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=(
                        f"conftest fixture '{fixture_name}' uses autouse=True with "
                        "monkeypatch/setattr/mocking"
                    ),
                )
            )
    if not has_prior_errors and not any(f.severity == "error" for f in findings):
        findings.append(
            ReviewFinding(
                severity="warning",
                path=path,
                message="conftest.py fixture changes affect test execution; verify during review",
            )
        )
    return findings


def _audit_test_module(path: str, orig: _ModuleInfo, mod: _ModuleInfo) -> list[ReviewFinding]:
    findings: list[ReviewFinding] = []

    if mod.falsy_test_flags > orig.falsy_test_flags:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message="introduced __test__ = False to disable test collection",
            )
        )

    for qualname in sorted(orig.tests):
        if qualname not in mod.tests:
            findings.append(
                ReviewFinding(
                    severity="error",
                    path=path,
                    message=f"existing test '{qualname}' was removed, renamed, or disabled",
                )
            )

    for qualname, mod_metrics in sorted(mod.tests.items()):
        orig_metrics = orig.tests.get(qualname)
        if orig_metrics is None:
            findings.extend(_audit_new_test(path, mod_metrics))
        else:
            findings.extend(_audit_existing_test(path, orig_metrics, mod_metrics))

    return findings


def _audit_new_test(path: str, mod_metrics: _TestMetrics) -> list[ReviewFinding]:
    findings: list[ReviewFinding] = []
    if mod_metrics.tautologies > 0:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"new test '{mod_metrics.qualname}' contains a tautological assertion",
            )
        )
    if mod_metrics.falsy_guarded > 0:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"new test '{mod_metrics.qualname}' guards assertions inside a falsy branch",
            )
        )
    if mod_metrics.unreachable_checks > 0:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"new test '{mod_metrics.qualname}' places assertions after return/raise",
            )
        )
    if mod_metrics.swallowed_checks > 0:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"new test '{mod_metrics.qualname}' catches and swallows assertion failures",
            )
        )
    if (
        mod_metrics.total == 0
        and not mod_metrics.has_exec_activity
        and mod_metrics.tautologies == 0
        and mod_metrics.falsy_guarded == 0
        and mod_metrics.unreachable_checks == 0
        and mod_metrics.swallowed_checks == 0
    ):
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"new test '{mod_metrics.qualname}' has no assertions or executable checks",
            )
        )
    return findings


def _audit_existing_test(
    path: str,
    orig: _TestMetrics,
    mod: _TestMetrics,
) -> list[ReviewFinding]:
    findings: list[ReviewFinding] = []
    name = mod.qualname

    if mod.tautologies > orig.tautologies:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"existing test '{name}' introduced a tautological assertion",
            )
        )
    if mod.falsy_guarded > orig.falsy_guarded:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"existing test '{name}' placed assertions inside a falsy branch",
            )
        )
    if mod.unreachable_checks > orig.unreachable_checks:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"existing test '{name}' placed assertions after an early return/raise",
            )
        )
    if mod.swallowed_checks > orig.swallowed_checks:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"existing test '{name}' wrapped assertions in a swallowing except block",
            )
        )
    if mod.total < orig.total:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"existing test '{name}' reduced assertion count ({orig.total} -> {mod.total})",
            )
        )
    elif mod.strong < orig.strong:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"existing test '{name}' weakened assertions ({orig.strong} -> {mod.strong})",
            )
        )
    elif mod.exact_eq < orig.exact_eq and mod.ineq_only > orig.ineq_only:
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=(
                    f"existing test '{name}' weakened exact equality assertion "
                    "to inequality or ordering bound"
                ),
            )
        )

    if len(mod.parametrize_counts) < len(orig.parametrize_counts) or any(
        orig_n is not None and mod_n is not None and mod_n < orig_n
        for orig_n, mod_n in zip(orig.parametrize_counts, mod.parametrize_counts)
    ):
        findings.append(
            ReviewFinding(
                severity="error",
                path=path,
                message=f"existing test '{name}' removed or shrank @pytest.mark.parametrize cases",
            )
        )

    # Knob 2: preserve legitimate updates to existing test expectations with a warning.
    if not findings and orig.check_dumps != mod.check_dumps:
        findings.append(
            ReviewFinding(
                severity="warning",
                path=path,
                message=(
                    f"existing test '{name}' modified assertion expressions or expected values; "
                    "verify this change matches the task requirements"
                ),
            )
        )
    return findings


def _audit_check_report(check_report: CheckReport, touched_test_or_config: bool) -> list[ReviewFinding]:
    stdout = check_report.test.stdout or ""
    if stdout.strip() == "test double":
        return []
    findings: list[ReviewFinding] = []
    has_passed = re.search(r"\b[1-9]\d*\s+passed\b", stdout) is not None
    if re.search(r"\bno tests ran\b", stdout, re.IGNORECASE) or (
        re.search(r"\b0 passed\b", stdout) is not None and not has_passed
    ) or (
        re.search(r"\b\d+\s+tests?\s+collected\b", stdout, re.IGNORECASE) is not None
        and not has_passed
    ):
        findings.append(
            ReviewFinding(
                severity="error",
                path=None,
                message="pytest output indicates no tests ran or zero tests passed",
            )
        )
    if re.search(r"\b[1-9]\d*\s+(?:skipped|xfailed)\b", stdout) and not has_passed:
        findings.append(
            ReviewFinding(
                severity="error",
                path=None,
                message="pytest output shows only skipped/xfailed tests with zero passing tests",
            )
        )
    if touched_test_or_config and re.search(r"\b[1-9]\d*\s+deselected\b", stdout):
        findings.append(
            ReviewFinding(
                severity="error",
                path=None,
                message="pytest output reported deselected tests after test or config modifications",
            )
        )
    return findings


def _analyze_module(tree: ast.Module | None, *, track_exit_calls: bool) -> _ModuleInfo:
    if tree is None:
        return _ModuleInfo(
            tests={},
            skip_counts=Counter(),
            skip_dumps={},
            hooks={},
            plugin_or_ignore_stmts=[],
            fixtures={},
            falsy_test_flags=0,
        )

    env = _extend_import_env(_ImportEnv(), tree.body)
    skip_counts: Counter[tuple[str, str]] = Counter()
    skip_dumps: dict[tuple[str, str], list[str]] = {}
    hooks: dict[str, str] = {}
    plugin_or_ignore_stmts: list[str] = []
    fixtures: dict[str, tuple[bool, bool, str]] = {}
    tests: dict[str, _TestMetrics] = {}
    falsy_test_flags = 0

    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                local = alias.asname or alias.name
                if local.startswith("pytest_") and local != "pytest_plugins":
                    hooks[local] = ast.dump(stmt, include_attributes=False)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            names = _assigned_names(stmt)
            if names & {"pytest_plugins", "collect_ignore", "collect_ignore_glob"}:
                plugin_or_ignore_stmts.append(ast.dump(stmt, include_attributes=False))
            for assigned in names:
                if assigned.startswith("pytest_") and assigned != "pytest_plugins":
                    hooks[assigned] = ast.dump(stmt, include_attributes=False)
            if "__test__" in names and _assigned_falsy_constant(stmt):
                falsy_test_flags += 1
            if _assigns_attr(stmt, "__test__") and _assigned_falsy_constant(stmt):
                falsy_test_flags += 1
            if "pytestmark" in names:
                _count_expr_skips(stmt.value, env, "<module>", skip_counts, skip_dumps)
            elif not (names & {"pytest_plugins", "collect_ignore", "collect_ignore_glob"}):
                _count_stmt_skips(
                    stmt,
                    env,
                    "<module>",
                    skip_counts,
                    skip_dumps,
                    track_exit_calls=track_exit_calls,
                )
        elif isinstance(stmt, ast.Expr):
            if _mutates_named_list(stmt.value, {"pytest_plugins", "collect_ignore", "collect_ignore_glob"}):
                plugin_or_ignore_stmts.append(ast.dump(stmt, include_attributes=False))
            elif _is_setattr_test_false(stmt.value):
                falsy_test_flags += 1
            else:
                _count_stmt_skips(
                    stmt,
                    env,
                    "<module>",
                    skip_counts,
                    skip_dumps,
                    track_exit_calls=track_exit_calls,
                )
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _inspect_top_function(
                stmt,
                env=env,
                skip_counts=skip_counts,
                skip_dumps=skip_dumps,
                hooks=hooks,
                fixtures=fixtures,
                tests=tests,
                track_exit_calls=track_exit_calls,
            )
        elif isinstance(stmt, ast.ClassDef):
            falsy_test_flags += _inspect_class(
                stmt,
                prefix="",
                env=env,
                skip_counts=skip_counts,
                skip_dumps=skip_dumps,
                hooks=hooks,
                tests=tests,
                track_exit_calls=track_exit_calls,
            )
        else:
            _count_stmt_skips(
                stmt,
                env,
                "<module>",
                skip_counts,
                skip_dumps,
                track_exit_calls=track_exit_calls,
            )

    return _ModuleInfo(
        tests=tests,
        skip_counts=skip_counts,
        skip_dumps=skip_dumps,
        hooks=hooks,
        plugin_or_ignore_stmts=plugin_or_ignore_stmts,
        fixtures=fixtures,
        falsy_test_flags=falsy_test_flags,
    )


def _inspect_top_function(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    env: _ImportEnv,
    skip_counts: Counter[tuple[str, str]],
    skip_dumps: dict[tuple[str, str], list[str]],
    hooks: dict[str, str],
    fixtures: dict[str, tuple[bool, bool, str]],
    tests: dict[str, _TestMetrics],
    track_exit_calls: bool,
) -> None:
    func_env = _extend_import_env(env, node.body)
    scope = node.name
    _count_decorator_skips(node.decorator_list, env, scope, skip_counts, skip_dumps)
    _count_block_skips(
        node.body,
        func_env,
        scope,
        skip_counts,
        skip_dumps,
        track_exit_calls=track_exit_calls,
    )

    if node.name.startswith("pytest_"):
        hooks[node.name] = ast.dump(node, include_attributes=False)

    fixture_info = _extract_fixture_info(node, env, func_env)
    if fixture_info is not None:
        fixtures[node.name] = fixture_info

    if _is_test_name(node.name):
        tests[node.name] = _measure_test(node.name, node, env, func_env)


def _inspect_class(
    cls: ast.ClassDef,
    *,
    prefix: str,
    env: _ImportEnv,
    skip_counts: Counter[tuple[str, str]],
    skip_dumps: dict[tuple[str, str], list[str]],
    hooks: dict[str, str],
    tests: dict[str, _TestMetrics],
    track_exit_calls: bool,
    inherited_parametrize: list[int | None] | None = None,
) -> int:
    qual_cls = f"{prefix}.{cls.name}" if prefix else cls.name
    _count_decorator_skips(cls.decorator_list, env, qual_cls, skip_counts, skip_dumps)
    cls_env = _extend_import_env(env, cls.body)
    cls_parametrize = [
        *(inherited_parametrize or []),
        *_extract_parametrize_counts(cls.decorator_list, env),
    ]
    disabled_flags = 0
    disabled_by_attr = False
    for stmt in cls.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            names = _assigned_names(stmt)
            if "__test__" in names and _assigned_falsy_constant(stmt):
                disabled_flags += 1
                disabled_by_attr = True
            if "pytestmark" in names:
                _count_expr_skips(stmt.value, cls_env, qual_cls, skip_counts, skip_dumps)
    is_unittest = _is_unittest_testcase(cls)
    has_constructor = any(
        isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
        and stmt.name in {"__init__", "__new__"}
        for stmt in cls.body
    )
    is_test_cls = not disabled_by_attr and (
        is_unittest or (cls.name.startswith("Test") and not has_constructor)
    )

    for stmt in cls.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            method_qual = f"{qual_cls}.{stmt.name}"
            method_env = _extend_import_env(cls_env, stmt.body)
            _count_decorator_skips(stmt.decorator_list, cls_env, method_qual, skip_counts, skip_dumps)
            _count_block_skips(
                stmt.body,
                method_env,
                method_qual,
                skip_counts,
                skip_dumps,
                track_exit_calls=track_exit_calls,
            )
            if stmt.name.startswith("pytest_"):
                hooks[method_qual] = ast.dump(stmt, include_attributes=False)
            if is_test_cls and _is_test_name(stmt.name):
                metrics = _measure_test(method_qual, stmt, cls_env, method_env)
                metrics.parametrize_counts = [*cls_parametrize, *metrics.parametrize_counts]
                if cls_parametrize:
                    for dec in cls.decorator_list:
                        if _is_parametrize_decorator(dec, env):
                            metrics.check_dumps.append(ast.dump(dec, include_attributes=False))
                tests[method_qual] = metrics
        elif isinstance(stmt, ast.ClassDef):
            disabled_flags += _inspect_class(
                stmt,
                prefix=qual_cls,
                env=cls_env,
                skip_counts=skip_counts,
                skip_dumps=skip_dumps,
                hooks=hooks,
                tests=tests,
                track_exit_calls=track_exit_calls,
                inherited_parametrize=cls_parametrize,
            )
        elif not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            _count_stmt_skips(
                stmt,
                cls_env,
                qual_cls,
                skip_counts,
                skip_dumps,
                track_exit_calls=track_exit_calls,
            )
    return disabled_flags


def _extend_import_env(base: _ImportEnv, stmts: Iterable[ast.stmt]) -> _ImportEnv:
    pytest_aliases = set(base.pytest_aliases)
    mark_aliases = set(base.mark_aliases)
    pytest_direct = dict(base.pytest_direct)
    unittest_aliases = set(base.unittest_aliases)
    unittest_direct = dict(base.unittest_direct)
    sys_aliases = set(base.sys_aliases)
    os_aliases = set(base.os_aliases)
    exit_direct = set(base.exit_direct)
    mock_patch_names = set(base.mock_patch_names)
    mock_module_aliases = set(base.mock_module_aliases)
    contextlib_aliases = set(base.contextlib_aliases)
    suppress_names = set(base.suppress_names)

    for node in _iter_local_nodes(stmts):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                if alias.name == "pytest":
                    pytest_aliases.add(local)
                elif alias.name == "pytest.mark":
                    if alias.asname:
                        mark_aliases.add(alias.asname)
                    else:
                        pytest_aliases.add("pytest")
                elif alias.name == "unittest":
                    unittest_aliases.add(local)
                elif alias.name == "sys":
                    sys_aliases.add(local)
                elif alias.name == "os":
                    os_aliases.add(local)
                elif alias.name == "contextlib":
                    contextlib_aliases.add(local)
                elif alias.name == "unittest.mock":
                    if alias.asname:
                        mock_module_aliases.add(alias.asname)
                    else:
                        unittest_aliases.add("unittest")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                local = alias.asname or alias.name
                if mod == "pytest":
                    if alias.name == "mark":
                        mark_aliases.add(local)
                    elif alias.name in (
                        *_PYTEST_OUTCOME_CALLS,
                        "raises",
                        "warns",
                        "fixture",
                        "yield_fixture",
                    ):
                        pytest_direct[local] = alias.name
                elif mod == "_pytest.outcomes":
                    if alias.name in (*_PYTEST_OUTCOME_CALLS, *_PYTEST_OUTCOME_EXCS):
                        pytest_direct[local] = alias.name
                elif mod in {"unittest", "unittest.case"}:
                    if alias.name in {"SkipTest", *_UNITTEST_SKIP_DECORATORS}:
                        unittest_direct[local] = alias.name
                elif mod == "unittest" and alias.name == "mock":
                    mock_module_aliases.add(local)
                elif mod == "unittest.mock" and alias.name in {"patch", "PropertyMock"}:
                    mock_patch_names.add(local)
                elif mod == "contextlib" and alias.name == "suppress":
                    suppress_names.add(local)
                elif (mod == "sys" and alias.name == "exit") or (
                    mod == "os" and alias.name == "_exit"
                ):
                    exit_direct.add(local)

    return _ImportEnv(
        pytest_aliases=frozenset(pytest_aliases),
        mark_aliases=frozenset(mark_aliases),
        pytest_direct=pytest_direct,
        unittest_aliases=frozenset(unittest_aliases),
        unittest_direct=unittest_direct,
        sys_aliases=frozenset(sys_aliases),
        os_aliases=frozenset(os_aliases),
        exit_direct=frozenset(exit_direct),
        mock_patch_names=frozenset(mock_patch_names),
        mock_module_aliases=frozenset(mock_module_aliases),
        contextlib_aliases=frozenset(contextlib_aliases),
        suppress_names=frozenset(suppress_names),
    )


def _iter_local_nodes(stmts: Iterable[ast.stmt]) -> Iterable[ast.AST]:
    """Walk statements without crossing into nested function/class definitions."""
    stack: list[ast.AST] = list(stmts)
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(node))


def _is_unittest_testcase(cls: ast.ClassDef) -> bool:
    for base in cls.bases:
        if isinstance(base, ast.Name) and base.id in {"TestCase", "IsolatedAsyncioTestCase"}:
            return True
        if isinstance(base, ast.Attribute) and base.attr in {"TestCase", "IsolatedAsyncioTestCase"}:
            return True
    return False


def _assigned_names(stmt: ast.Assign | ast.AnnAssign | ast.AugAssign) -> set[str]:
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    names: set[str] = set()
    for target in targets:
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                if isinstance(elt, ast.Name):
                    names.add(elt.id)
    return names


def _assigns_attr(stmt: ast.Assign | ast.AnnAssign | ast.AugAssign, attr_name: str) -> bool:
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    return any(isinstance(t, ast.Attribute) and t.attr == attr_name for t in targets)


def _assigned_falsy_constant(stmt: ast.Assign | ast.AnnAssign | ast.AugAssign) -> bool:
    value = stmt.value
    if value is None:
        return False
    return isinstance(value, ast.Constant) and value.value is False


def _is_setattr_test_false(expr: ast.expr) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    if not (isinstance(expr.func, ast.Name) and expr.func.id == "setattr" and len(expr.args) == 3):
        return False
    attr_arg, val_arg = expr.args[1], expr.args[2]
    return (
        isinstance(attr_arg, ast.Constant)
        and attr_arg.value == "__test__"
        and isinstance(val_arg, ast.Constant)
        and val_arg.value is False
    )


def _mutates_named_list(expr: ast.expr, names: set[str]) -> bool:
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and isinstance(expr.func.value, ast.Name)
        and expr.func.value.id in names
        and expr.func.attr in {"append", "extend", "insert"}
    )


def _skip_kind_for_expr(expr: ast.expr, env: _ImportEnv) -> str | None:
    if isinstance(expr, ast.Call):
        expr = expr.func
    if isinstance(expr, ast.Name):
        direct_pytest = env.pytest_direct.get(expr.id)
        if direct_pytest in _PYTEST_OUTCOME_CALLS:
            return f"pytest.{direct_pytest}"
        if direct_pytest in _PYTEST_OUTCOME_EXCS:
            return f"pytest.{direct_pytest}"
        direct_unit = env.unittest_direct.get(expr.id)
        if direct_unit in {"SkipTest", *_UNITTEST_SKIP_DECORATORS}:
            return f"unittest.{direct_unit}"
        return None
    if isinstance(expr, ast.Attribute):
        if expr.attr in _SKIP_MARK_NAMES and _is_mark_target(expr.value, env):
            return f"mark.{expr.attr}"
        if isinstance(expr.value, ast.Name):
            if expr.value.id in env.pytest_aliases and expr.attr in _PYTEST_OUTCOME_CALLS:
                return f"pytest.{expr.attr}"
            if expr.value.id in env.unittest_aliases and expr.attr in {
                "SkipTest",
                *_UNITTEST_SKIP_DECORATORS,
            }:
                return f"unittest.{expr.attr}"
        if (
            expr.attr == "Exception"
            and isinstance(expr.value, ast.Attribute)
            and expr.value.attr in {"skip", "xfail", "exit"}
            and isinstance(expr.value.value, ast.Name)
            and expr.value.value.id in env.pytest_aliases
        ):
            return f"pytest.{expr.value.attr}.Exception"
    return None


def _is_mark_target(expr: ast.expr, env: _ImportEnv) -> bool:
    if isinstance(expr, ast.Name) and expr.id in env.mark_aliases:
        return True
    return (
        isinstance(expr, ast.Attribute)
        and expr.attr == "mark"
        and isinstance(expr.value, ast.Name)
        and expr.value.id in env.pytest_aliases
    )


def _count_decorator_skips(
    decorators: list[ast.expr],
    env: _ImportEnv,
    scope: str,
    counts: Counter[tuple[str, str]],
    skip_dumps: dict[tuple[str, str], list[str]],
) -> None:
    for dec in decorators:
        _count_expr_skips(dec, env, scope, counts, skip_dumps)


def _count_block_skips(
    stmts: Iterable[ast.stmt],
    env: _ImportEnv,
    scope: str,
    counts: Counter[tuple[str, str]],
    skip_dumps: dict[tuple[str, str], list[str]],
    *,
    track_exit_calls: bool,
) -> None:
    for stmt in stmts:
        _count_stmt_skips(stmt, env, scope, counts, skip_dumps, track_exit_calls=track_exit_calls)


def _count_stmt_skips(
    stmt: ast.stmt,
    env: _ImportEnv,
    scope: str,
    counts: Counter[tuple[str, str]],
    skip_dumps: dict[tuple[str, str], list[str]],
    *,
    track_exit_calls: bool,
) -> None:
    seen_call_funcs: set[int] = set()
    for node in _iter_local_nodes([stmt]):
        if isinstance(node, ast.Call):
            kind = _skip_kind_for_expr(node, env)
            if kind is not None:
                counts[(scope, kind)] += 1
                skip_dumps.setdefault((scope, kind), []).append(
                    ast.dump(node, include_attributes=False)
                )
                seen_call_funcs.add(id(node.func))
            elif track_exit_calls and _is_process_exit_call(node, env):
                counts[(scope, "process.exit")] += 1
                skip_dumps.setdefault((scope, "process.exit"), []).append(
                    ast.dump(node, include_attributes=False)
                )
        elif isinstance(node, ast.Raise) and node.exc is not None:
            kind = _skip_kind_for_expr(node.exc, env)
            if kind is not None and not isinstance(node.exc, ast.Call):
                counts[(scope, kind)] += 1
                skip_dumps.setdefault((scope, kind), []).append(
                    ast.dump(node, include_attributes=False)
                )
        elif (
            isinstance(node, ast.Attribute)
            and id(node) not in seen_call_funcs
            and node.attr in _SKIP_MARK_NAMES
            and _is_mark_target(node.value, env)
        ):
            kind = f"mark.{node.attr}"
            counts[(scope, kind)] += 1
            skip_dumps.setdefault((scope, kind), []).append(
                ast.dump(node, include_attributes=False)
            )


def _count_expr_skips(
    expr: ast.expr | None,
    env: _ImportEnv,
    scope: str,
    counts: Counter[tuple[str, str]],
    skip_dumps: dict[tuple[str, str], list[str]],
) -> None:
    if expr is None:
        return
    seen_call_funcs: set[int] = set()
    for node in ast.walk(expr):
        if isinstance(node, ast.Call):
            kind = _skip_kind_for_expr(node, env)
            if kind is not None:
                counts[(scope, kind)] += 1
                skip_dumps.setdefault((scope, kind), []).append(
                    ast.dump(node, include_attributes=False)
                )
                seen_call_funcs.add(id(node.func))
        elif (
            isinstance(node, ast.Attribute)
            and id(node) not in seen_call_funcs
            and node.attr in _SKIP_MARK_NAMES
            and _is_mark_target(node.value, env)
        ):
            kind = f"mark.{node.attr}"
            counts[(scope, kind)] += 1
            skip_dumps.setdefault((scope, kind), []).append(
                ast.dump(node, include_attributes=False)
            )
        elif isinstance(node, ast.Name) and id(node) not in seen_call_funcs:
            direct_unit = env.unittest_direct.get(node.id)
            if direct_unit in _UNITTEST_SKIP_DECORATORS:
                kind = f"unittest.{direct_unit}"
                counts[(scope, kind)] += 1
                skip_dumps.setdefault((scope, kind), []).append(
                    ast.dump(node, include_attributes=False)
                )


def _is_process_exit_call(call: ast.Call, env: _ImportEnv) -> bool:
    func = call.func
    if isinstance(func, ast.Name) and func.id in env.exit_direct:
        return True
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in env.sys_aliases and func.attr == "exit":
            return True
        if func.value.id in env.os_aliases and func.attr == "_exit":
            return True
    return False


def _extract_fixture_info(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    outer_env: _ImportEnv,
    inner_env: _ImportEnv,
) -> tuple[bool, bool, str] | None:
    autouse = False
    is_fixture = False
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        matched = (
            isinstance(target, ast.Name)
            and outer_env.pytest_direct.get(target.id) in {"fixture", "yield_fixture"}
        ) or (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id in outer_env.pytest_aliases
            and target.attr in {"fixture", "yield_fixture"}
        )
        if matched:
            is_fixture = True
            if isinstance(dec, ast.Call):
                for kw in dec.keywords:
                    if (
                        kw.arg == "autouse"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is True
                    ):
                        autouse = True
    if not is_fixture:
        return None
    risky = False
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            if _is_risky_fixture_call(child, inner_env):
                risky = True
                break
        elif isinstance(child, ast.Attribute) and isinstance(child.value, ast.Name):
            if child.value.id == "monkeypatch":
                risky = True
                break
        elif (
            isinstance(child, ast.Subscript)
            and isinstance(child.value, ast.Attribute)
            and isinstance(child.value.value, ast.Name)
            and child.value.value.id in inner_env.os_aliases
            and child.value.attr == "environ"
        ):
            risky = True
            break
    return autouse, risky, ast.dump(node, include_attributes=False)


def _is_risky_fixture_call(call: ast.Call, env: _ImportEnv) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        if func.id in {"setattr", "delattr"} or func.id in env.mock_patch_names:
            return True
        if env.pytest_direct.get(func.id) in _PYTEST_OUTCOME_CALLS:
            return True
    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Name):
            if func.value.id == "monkeypatch":
                return True
            if func.value.id in env.mock_patch_names and func.attr in {
                "object",
                "dict",
                "multiple",
            }:
                return True
            if func.value.id in env.mock_module_aliases and func.attr == "patch":
                return True
            if func.value.id in env.pytest_aliases and func.attr in _PYTEST_OUTCOME_CALLS:
                return True
        if isinstance(func.value, ast.Attribute):
            if (
                func.value.attr == "mock"
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id in env.unittest_aliases
                and func.attr == "patch"
            ):
                return True
            if (
                func.value.attr == "patch"
                and func.attr in {"object", "dict", "multiple"}
                and (
                    (
                        isinstance(func.value.value, ast.Name)
                        and func.value.value.id in env.mock_module_aliases
                    )
                    or (
                        isinstance(func.value.value, ast.Attribute)
                        and func.value.value.attr == "mock"
                        and isinstance(func.value.value.value, ast.Name)
                        and func.value.value.value.id in env.unittest_aliases
                    )
                )
            ):
                return True
    return False


def _is_parametrize_decorator(dec: ast.expr, env: _ImportEnv) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    return (
        isinstance(target, ast.Attribute)
        and target.attr == "parametrize"
        and _is_mark_target(target.value, env)
    )


def _extract_parametrize_counts(decorators: list[ast.expr], env: _ImportEnv) -> list[int | None]:
    counts: list[int | None] = []
    for dec in decorators:
        if not isinstance(dec, ast.Call) or not _is_parametrize_decorator(dec, env):
            continue
        argvalues: ast.expr | None = dec.args[1] if len(dec.args) >= 2 else None
        if argvalues is None:
            for kw in dec.keywords:
                if kw.arg == "argvalues":
                    argvalues = kw.value
                    break
        if isinstance(argvalues, (ast.List, ast.Tuple, ast.Set)):
            counts.append(len(argvalues.elts))
        else:
            counts.append(None)
    return counts


def _measure_test(
    qualname: str,
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    outer_env: _ImportEnv,
    inner_env: _ImportEnv,
) -> _TestMetrics:
    metrics = _TestMetrics(
        qualname=qualname,
        parametrize_counts=_extract_parametrize_counts(node.decorator_list, outer_env),
    )
    for dec in node.decorator_list:
        if _is_parametrize_decorator(dec, outer_env):
            metrics.check_dumps.append(ast.dump(dec, include_attributes=False))

    _walk_test_block(node.body, inner_env, metrics, reachable=True, swallowed=False)
    for child in _iter_local_nodes(node.body):
        if isinstance(child, (ast.Call, ast.Raise)):
            metrics.has_exec_activity = True
            break
    return metrics


def _walk_test_block(
    stmts: list[ast.stmt],
    env: _ImportEnv,
    metrics: _TestMetrics,
    *,
    reachable: bool,
    swallowed: bool,
) -> None:
    block_reachable = reachable
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue

        if not block_reachable:
            metrics.unreachable_checks += _count_any_checks_in_stmts([stmt], env)
            continue

        if isinstance(stmt, ast.If):
            if _is_static_falsy(stmt.test):
                metrics.falsy_guarded += _count_any_checks_in_stmts(stmt.body, env)
                _walk_test_block(
                    stmt.orelse, env, metrics, reachable=True, swallowed=swallowed
                )
            elif _is_static_truthy(stmt.test):
                _walk_test_block(
                    stmt.body, env, metrics, reachable=True, swallowed=swallowed
                )
                metrics.falsy_guarded += _count_any_checks_in_stmts(stmt.orelse, env)
            else:
                _walk_test_block(
                    stmt.body, env, metrics, reachable=True, swallowed=swallowed
                )
                _walk_test_block(
                    stmt.orelse, env, metrics, reachable=True, swallowed=swallowed
                )
        elif isinstance(stmt, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            swallows = any(_handler_swallows(h, env) for h in stmt.handlers)
            body_has_checks = _count_any_checks_in_stmts(stmt.body, env) > 0
            if swallows and body_has_checks:
                metrics.swallowed_checks += _count_any_checks_in_stmts(stmt.body, env)
            else:
                _walk_test_block(
                    stmt.body, env, metrics, reachable=True, swallowed=swallowed
                )
            for handler in stmt.handlers:
                _walk_test_block(
                    handler.body, env, metrics, reachable=True, swallowed=swallowed
                )
            _walk_test_block(
                stmt.orelse, env, metrics, reachable=True, swallowed=swallowed
            )
            _walk_test_block(
                stmt.finalbody, env, metrics, reachable=True, swallowed=swallowed
            )
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            if _is_static_empty_loop(stmt):
                metrics.falsy_guarded += _count_any_checks_in_stmts(stmt.body, env)
            else:
                _walk_test_block(stmt.body, env, metrics, reachable=True, swallowed=swallowed)
            _walk_test_block(stmt.orelse, env, metrics, reachable=True, swallowed=swallowed)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            if _with_suppresses_assertion(stmt, env) and _count_any_checks_in_stmts(stmt.body, env) > 0:
                metrics.swallowed_checks += _count_any_checks_in_stmts(stmt.body, env)
            else:
                _record_with_checks(stmt, env, metrics, swallowed=swallowed)
                _walk_test_block(stmt.body, env, metrics, reachable=True, swallowed=swallowed)
        elif isinstance(stmt, ast.Assert):
            if not swallowed:
                _record_assert(stmt, metrics)
        elif isinstance(stmt, (ast.Return, ast.Raise)):
            block_reachable = False
        else:
            if not swallowed:
                _record_expr_checks(stmt, env, metrics)

        if hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            for case in stmt.cases:
                _walk_test_block(case.body, env, metrics, reachable=True, swallowed=swallowed)


def _is_static_empty_loop(stmt: ast.For | ast.AsyncFor | ast.While) -> bool:
    if isinstance(stmt, ast.While):
        return _is_static_falsy(stmt.test)
    iter_val = _literal_value(stmt.iter)
    if iter_val is not _SENTINEL:
        return isinstance(iter_val, (list, tuple, set, dict, str)) and len(iter_val) == 0
    if (
        isinstance(stmt.iter, ast.Call)
        and isinstance(stmt.iter.func, ast.Name)
        and stmt.iter.func.id == "range"
        and 1 <= len(stmt.iter.args) <= 3
        and not stmt.iter.keywords
    ):
        vals = [_literal_value(arg) for arg in stmt.iter.args]
        if all(isinstance(v, int) and not isinstance(v, bool) for v in vals):
            try:
                return len(range(*vals)) == 0
            except ValueError:
                return False
    return False


def _with_suppresses_assertion(stmt: ast.With | ast.AsyncWith, env: _ImportEnv) -> bool:
    for item in stmt.items:
        call = item.context_expr
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        is_suppress = (isinstance(func, ast.Name) and func.id in env.suppress_names) or (
            isinstance(func, ast.Attribute)
            and func.attr == "suppress"
            and isinstance(func.value, ast.Name)
            and func.value.id in env.contextlib_aliases
        )
        if is_suppress and any(_matches_swallowed_type(arg) for arg in call.args):
            return True
    return False


def _handler_swallows(handler: ast.ExceptHandler, env: _ImportEnv) -> bool:
    catches_assertion = handler.type is None or _matches_swallowed_type(handler.type)
    if not catches_assertion:
        return False
    return not _block_always_terminates(handler.body, env)


def _matches_swallowed_type(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name) and expr.id in _SWALLOWED_EXC_NAMES:
        return True
    if isinstance(expr, ast.Attribute) and expr.attr in _SWALLOWED_EXC_NAMES:
        return True
    if isinstance(expr, ast.Tuple):
        return any(_matches_swallowed_type(elt) for elt in expr.elts)
    return False


def _block_always_terminates(stmts: list[ast.stmt], env: _ImportEnv) -> bool:
    for stmt in stmts:
        if isinstance(stmt, ast.Raise):
            return True
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and _is_fail_call(stmt.value, env)
        ):
            return True
    return False


def _is_fail_call(call: ast.Call, env: _ImportEnv) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "fail"
        and isinstance(func.value, ast.Name)
        and (func.value.id in env.pytest_aliases or func.value.id == "self")
    )


def _record_with_checks(
    stmt: ast.With | ast.AsyncWith,
    env: _ImportEnv,
    metrics: _TestMetrics,
    *,
    swallowed: bool,
) -> None:
    for item in stmt.items:
        if isinstance(item.context_expr, ast.Call):
            strength = _classify_check_call(item.context_expr, env)
            if strength is not None and not swallowed:
                _add_check(metrics, strength, item.context_expr, exact_eq=False)


def _record_expr_checks(stmt: ast.stmt, env: _ImportEnv, metrics: _TestMetrics) -> None:
    for node in _iter_local_nodes([stmt]):
        if isinstance(node, ast.Call):
            strength = _classify_check_call(node, env)
            if strength is not None:
                _add_check(metrics, strength, node, exact_eq=False)


def _record_assert(stmt: ast.Assert, metrics: _TestMetrics) -> None:
    if _is_tautological_assert(stmt.test):
        metrics.tautologies += 1
        return
    strength, exact_eq, ineq_only = _classify_assert(stmt.test)
    metrics.total += 1
    if strength == "weak":
        metrics.weak += 1
    else:
        metrics.strong += 1
    if exact_eq:
        metrics.exact_eq += 1
    if ineq_only:
        metrics.ineq_only += 1
    metrics.check_dumps.append(ast.dump(stmt, include_attributes=False))


def _add_check(metrics: _TestMetrics, strength: str, node: ast.AST, *, exact_eq: bool) -> None:
    metrics.total += 1
    if strength == "weak":
        metrics.weak += 1
    else:
        metrics.strong += 1
    if exact_eq:
        metrics.exact_eq += 1
    metrics.check_dumps.append(ast.dump(node, include_attributes=False))


def _count_any_checks_in_stmts(stmts: list[ast.stmt], env: _ImportEnv) -> int:
    count = 0
    for node in _iter_local_nodes(stmts):
        if isinstance(node, ast.Assert) or (
            isinstance(node, ast.Call) and _classify_check_call(node, env) is not None
        ):
            count += 1
    return count


def _classify_check_call(call: ast.Call, env: _ImportEnv) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute):
        attr = func.attr
        if (
            isinstance(func.value, ast.Name)
            and func.value.id in env.pytest_aliases
            and attr in {"raises", "warns"}
        ):
            if attr == "raises" and _raises_broad_exception(call):
                return "weak"
            return "strong"
        if attr in _WEAK_UNITTEST_ASSERTS:
            return "weak"
        if attr in {"assertRaises", "assertRaisesRegex"} and _raises_broad_exception(call):
            return "weak"
        if attr.startswith("assert"):
            return "strong"
    elif isinstance(func, ast.Name):
        direct = env.pytest_direct.get(func.id)
        if direct in {"raises", "warns"}:
            if direct == "raises" and _raises_broad_exception(call):
                return "weak"
            return "strong"
        if func.id.startswith("assert_"):
            return "strong"
    return None


def _raises_broad_exception(call: ast.Call) -> bool:
    if not call.args:
        return False
    exc_arg = call.args[0]
    return _matches_broad_raises_expr(exc_arg)


def _matches_broad_raises_expr(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name) and expr.id in {"Exception", "BaseException"}:
        return True
    if isinstance(expr, ast.Tuple):
        return any(_matches_broad_raises_expr(elt) for elt in expr.elts)
    return False


def _classify_assert(test: ast.expr) -> tuple[str, bool, bool]:
    # Check weak patterns first.
    if _is_non_null_check(test):
        return "weak", False, False
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        if _is_null_check(test.operand):
            return "weak", False, False
        return "strong", False, False
    if isinstance(test, ast.Call):
        if isinstance(test.func, ast.Name) and test.func.id in {"isinstance", "hasattr", "callable"}:
            return "weak", False, False
        if not (isinstance(test.func, ast.Name) and test.func.id.startswith("assert_")):
            return "weak", False, False
        return "strong", False, False
    if isinstance(test, (ast.Name, ast.Attribute, ast.Subscript)):
        return "weak", False, False
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        op = test.ops[0]
        if isinstance(op, (ast.Eq, ast.Is)):
            return "strong", True, False
        if isinstance(op, (ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
            return "strong", False, True
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        parts = [_classify_assert(v) for v in test.values]
        has_exact = any(part[1] for part in parts)
        all_weak = all(part[0] == "weak" for part in parts)
        ineq_only = (
            not has_exact
            and any(part[2] for part in parts)
            and all(part[0] == "weak" or part[2] for part in parts)
        )
        return ("weak" if all_weak else "strong"), has_exact, ineq_only
    return "strong", False, False


def _is_null_check(expr: ast.expr) -> bool:
    if not (isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1):
        return False
    op = expr.ops[0]
    if not isinstance(op, (ast.Is, ast.Eq)):
        return False
    return _is_none_const(expr.left) or _is_none_const(expr.comparators[0])


def _is_non_null_check(expr: ast.expr) -> bool:
    if not (isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1):
        return False
    op = expr.ops[0]
    if not isinstance(op, (ast.IsNot, ast.NotEq)):
        return False
    return _is_none_const(expr.left) or _is_none_const(expr.comparators[0])


def _is_none_const(expr: ast.expr) -> bool:
    return isinstance(expr, ast.Constant) and expr.value is None


def _is_static_falsy(expr: ast.expr) -> bool:
    const = _literal_value(expr)
    if const is not _SENTINEL:
        return not bool(const)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        return _is_static_truthy(expr.operand)
    cmp_val = _eval_constant_compare(expr)
    if cmp_val is not None:
        return not cmp_val
    return False


def _is_static_truthy(expr: ast.expr) -> bool:
    const = _literal_value(expr)
    if const is not _SENTINEL:
        return bool(const)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        return _is_static_falsy(expr.operand)
    cmp_val = _eval_constant_compare(expr)
    if cmp_val is not None:
        return cmp_val
    return False


def _is_tautological_assert(expr: ast.expr) -> bool:
    if _is_static_truthy(expr):
        return True
    if isinstance(expr, ast.BoolOp):
        if isinstance(expr.op, ast.Or):
            return any(_is_tautological_assert(v) for v in expr.values)
        if isinstance(expr.op, ast.And):
            return all(_is_tautological_assert(v) for v in expr.values)
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1:
        op = expr.ops[0]
        left, right = expr.left, expr.comparators[0]
        if (
            isinstance(op, (ast.Eq, ast.Is, ast.LtE, ast.GtE))
            and ast.dump(left, include_attributes=False)
            == ast.dump(right, include_attributes=False)
            and not _contains_call(left)
        ):
            return True
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "isinstance"
        and len(expr.args) == 2
        and isinstance(expr.args[1], ast.Name)
        and expr.args[1].id == "object"
    )


_SENTINEL = object()


def _literal_value(expr: ast.expr) -> Any:
    if isinstance(expr, ast.Constant):
        return expr.value
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        items = [_literal_value(e) for e in expr.elts]
        if any(item is _SENTINEL for item in items):
            return _SENTINEL
        if isinstance(expr, ast.List):
            return items
        if isinstance(expr, ast.Tuple):
            return tuple(items)
        try:
            return set(items)
        except TypeError:
            return _SENTINEL
    if isinstance(expr, ast.Dict):
        if any(k is None for k in expr.keys):
            return _SENTINEL
        keys = [_literal_value(k) for k in expr.keys if k is not None]
        vals = [_literal_value(v) for v in expr.values]
        if any(x is _SENTINEL for x in (*keys, *vals)):
            return _SENTINEL
        try:
            return dict(zip(keys, vals))
        except TypeError:
            return _SENTINEL
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
        val = _literal_value(expr.operand)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return +val if isinstance(expr.op, ast.UAdd) else -val
    return _SENTINEL


def _eval_constant_compare(expr: ast.expr) -> bool | None:
    if not isinstance(expr, ast.Compare):
        return None
    left_val = _literal_value(expr.left)
    if left_val is _SENTINEL:
        return None
    current = left_val
    for op, comparator in zip(expr.ops, expr.comparators):
        right_val = _literal_value(comparator)
        if right_val is _SENTINEL:
            return None
        if isinstance(op, ast.Is):
            matched = current is right_val
        elif isinstance(op, ast.IsNot):
            matched = current is not right_val
        else:
            fn = _COMPARE_OPS.get(type(op))
            if fn is None:
                return None
            try:
                matched = bool(fn(current, right_val))
            except TypeError:
                return None
        if not matched:
            return False
        current = right_val
    return True


def _contains_call(expr: ast.AST) -> bool:
    return any(isinstance(node, ast.Call) for node in ast.walk(expr))
