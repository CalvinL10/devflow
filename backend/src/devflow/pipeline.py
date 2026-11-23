from __future__ import annotations

import os
from types import MappingProxyType

from devflow.database import Database
from devflow.errors import DevFlowError
from devflow.models import (
    CheckReport,
    FilePatchSet,
    ReviewReport,
    RunStatus,
    TaskPlan,
    WorkflowState,
)
from devflow.staging import StagingFileStore
from devflow.test_integrity import (
    TestIntegrityPolicy,
    audit_test_integrity,
    resolve_test_integrity_policy,
)
from devflow.workspace import ManagedWorkspace


class RunPipeline:
    def __init__(
        self,
        database: Database,
        workspace: ManagedWorkspace,
        provider,
        runner,
        *,
        test_integrity_policy: TestIntegrityPolicy | None = None,
    ):
        self.database, self.workspace = database, workspace
        self.provider, self.runner = provider, runner
        self.test_integrity_policy = resolve_test_integrity_policy(
            test_integrity_policy
            if test_integrity_policy is not None
            else os.environ.get("DEVFLOW_TEST_INTEGRITY_POLICY")
        )

    def node(self, name: str):
        def execute(state: WorkflowState):
            if self.database.context(state.run_id).get("stop_requested"):
                raise RuntimeError("execution stopped")
            self.database.update_context(state.run_id, phase=name)
            self.database.append_node_event(state.run_id, name, "node.started", state.patch_revision)
            try:
                result = getattr(self, name)(state)
            except Exception as error:
                self.database.execution_error(
                    state.run_id,
                    error.code if isinstance(error, DevFlowError) else "stage_failed",
                    error.public_message if isinstance(error, DevFlowError)
                    else "Stage failed; check supported project scope and stage reports.",
                    finalize=False,
                )
                self.database.append_node_event(
                    state.run_id, name, "node.failed", state.patch_revision
                )
                raise
            self.database.append_node_event(
                state.run_id, name,
                "node.failed" if result.get("status") == RunStatus.FAILED else "node.completed",
                state.patch_revision,
            )
            return result
        return execute

    def plan(self, state: WorkflowState):
        if state.provider == "chat_completions":
            result = self.provider.plan(state.task, self.workspace.read_revision(state.base_workspace_revision))
        else:
            result = self.provider.plan(state.task)
        plan = TaskPlan.model_validate(result.model_dump())
        self.database.save_artifact(state.run_id, "plan", plan.model_dump(mode="json"))
        return {"plan": plan.model_dump(mode="json")}

    def code(self, state: WorkflowState):
        originals = self.workspace.read_revision(state.base_workspace_revision)
        patch = FilePatchSet.model_validate(self.provider.code(
            state.plan.model_copy(deep=True), MappingProxyType(originals),
            run_id=state.run_id, patch_revision=state.patch_revision,
            base_workspace_revision=state.base_workspace_revision,
        ).model_dump())
        if (patch.run_id, patch.patch_revision, patch.base_workspace_revision) != (
            state.run_id, state.patch_revision, state.base_workspace_revision
        ):
            raise ValueError("Coder returned a patch for a different run or revision")
        StagingFileStore(originals).stage(patch)
        self.database.save_generated_patch(patch)
        return {"patch": patch.model_dump(mode="json")}

    def materialize(self, state: WorkflowState):
        # Recover the exact staged payload from SQLite, not mutable provider memory.
        row = self.database.get_patch(state.run_id, state.patch_revision)
        patch = FilePatchSet.model_validate_json(row["patch_json"])
        if patch != state.patch:
            raise ValueError("checkpoint patch and stored patch disagree")
        self.workspace.materialize_candidate(
            run_id=state.run_id, base_revision=state.base_workspace_revision, patch=patch
        )
        return {}

    def lint_test(self, state: WorkflowState):
        context = self.database.context(state.run_id)
        if context.get("import_id"):
            from devflow.dependencies import parse_dependencies
            files = self.workspace._read_text_tree(self.workspace.candidate_path(state.run_id))
            requirements = parse_dependencies(files, context.get("dependency_source"), context.get("extras", []))
            self.database.update_context(state.run_id, phase="dependencies")
            try:
                environment = self.runner.prepare(self.workspace, state.run_id, requirements)
            except Exception as error:
                from devflow.errors import DependencyPreparationError
                raise DependencyPreparationError from error
            self.database.update_context(state.run_id, dependencies=environment, phase="lint_test")
        if self.database.context(state.run_id).get("stop_requested"):
            raise RuntimeError("execution stopped")
        lint = self.runner.run(self.workspace, state.run_id, "lint")
        if self.database.context(state.run_id).get("stop_requested"):
            raise RuntimeError("execution stopped")
        test = self.runner.run(self.workspace, state.run_id, "test")
        report = CheckReport(
            run_id=state.run_id, patch_revision=state.patch_revision,
            lint=lint, test=test, passed=lint.passed and test.passed,
        )
        self.database.save_artifact(state.run_id, "check_report", report.model_dump(mode="json"))
        if not report.passed:
            self.database.execution_error(
                state.run_id, "checks_failed",
                "Candidate lint or tests failed; inspect the check report.", finalize=False,
            )
        return {
            "check_report": report.model_dump(mode="json"),
            "status": RunStatus.RUNNING if report.passed else RunStatus.FAILED,
        }

    def review(self, state: WorkflowState):
        base_files = self.workspace.read_revision(state.base_workspace_revision)
        audit_findings = audit_test_integrity(
            state.patch,
            state.check_report,
            base_files=base_files,
            policy=self.test_integrity_policy,
        )
        if any(finding.severity == "error" for finding in audit_findings):
            report = ReviewReport(
                run_id=state.run_id,
                patch_revision=state.patch_revision,
                summary=(
                    "Deterministic test integrity audit rejected the candidate patch; "
                    "fix the underlying code instead of weakening, skipping, or bypassing tests."
                ),
                findings=audit_findings,
                recommendation="reject",
            )
            self.database.save_artifact(state.run_id, "review_report", report.model_dump(mode="json"))
            self.database.execution_error(
                state.run_id,
                "review_failed",
                "Deterministic test integrity audit rejected the candidate; inspect the review report.",
                finalize=False,
            )
            return {
                "review_report": report.model_dump(mode="json"),
                "status": RunStatus.FAILED,
            }

        report = ReviewReport.model_validate(self.provider.review(
            state.plan.model_copy(deep=True), state.patch.model_copy(deep=True),
            state.check_report.model_copy(deep=True),
        ).model_dump())
        if (report.run_id, report.patch_revision) != (state.run_id, state.patch_revision):
            raise ValueError("Reviewer returned a report for a different run or revision")
        if audit_findings:
            report = ReviewReport.model_validate(
                {
                    **report.model_dump(),
                    "findings": [
                        *(finding.model_dump() for finding in audit_findings),
                        *(finding.model_dump() for finding in report.findings),
                    ],
                }
            )
        self.database.save_artifact(state.run_id, "review_report", report.model_dump(mode="json"))
        passed = report.recommendation == "approve" and not any(
            finding.severity == "error" for finding in report.findings
        )
        if not passed:
            self.database.execution_error(
                state.run_id, "review_failed",
                "Model review did not approve the candidate; inspect the review report.",
                finalize=False,
            )
        return {"review_report": report.model_dump(mode="json"),
                "status": RunStatus.RUNNING if passed else RunStatus.FAILED}
