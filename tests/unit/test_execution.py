"""实际执行状态机的无数据库边界测试。"""

import pytest
from pydantic import ValidationError

from experiment_guardian.domain.enums import (
    EvidenceType,
    ExecutionAttemptStatus,
    ExecutionConformanceStatus,
    ExecutionFinishStatus,
    ExecutionRunStatus,
)
from experiment_guardian.domain.execution import (
    ExecutionConformanceCheck,
    ExecutionConformanceReport,
    attempt_finish_transition,
    attempt_start_transition,
    run_status_after_finish,
)


def report(status: ExecutionConformanceStatus, *, allowed: bool) -> ExecutionConformanceReport:
    return ExecutionConformanceReport(
        stage="EXECUTION_START",
        status=status,
        expected_snapshot_hash="a" * 64,
        observed_snapshot_hash="b" * 64,
        checks=[
            ExecutionConformanceCheck(
                code="CONFIG_HASH",
                field_path="configuration",
                outcome="MATCH" if allowed else "VIOLATED",
                message="deterministic result",
                blocking=status is ExecutionConformanceStatus.CRITICAL_DEVIATION,
                evidence_type=EvidenceType.LOCAL_ATTESTED,
                evidence_source="observer",
            )
        ],
        allowed_to_start=allowed,
    )


def test_start_transition_never_bypasses_critical_deviation() -> None:
    assert (
        attempt_start_transition(
            ExecutionAttemptStatus.CREATED,
            report(ExecutionConformanceStatus.CRITICAL_DEVIATION, allowed=False),
        )
        is ExecutionAttemptStatus.BLOCKED
    )
    assert (
        attempt_start_transition(
            ExecutionAttemptStatus.CREATED,
            report(ExecutionConformanceStatus.NEEDS_EXPLANATION, allowed=False),
        )
        is ExecutionAttemptStatus.AWAITING_EXPLANATION
    )
    with pytest.raises(ValueError, match="不允许启动"):
        attempt_start_transition(
            ExecutionAttemptStatus.RUNNING,
            report(ExecutionConformanceStatus.CONSISTENT, allowed=True),
        )


def test_finish_and_retry_status_are_deterministic() -> None:
    assert (
        attempt_finish_transition(ExecutionAttemptStatus.RUNNING, ExecutionFinishStatus.FAILED)
        is ExecutionAttemptStatus.FAILED
    )
    assert (
        run_status_after_finish(ExecutionFinishStatus.FAILED, retry_planned=True)
        is ExecutionRunStatus.RETRY_PENDING
    )
    assert (
        run_status_after_finish(ExecutionFinishStatus.FAILED, retry_planned=False)
        is ExecutionRunStatus.FAILED
    )
    with pytest.raises(ValueError, match="只有 RUNNING"):
        attempt_finish_transition(ExecutionAttemptStatus.CREATED, ExecutionFinishStatus.SUCCEEDED)


def test_conformance_contract_rejects_critical_start_permission() -> None:
    with pytest.raises(ValidationError, match="关键偏离不能允许启动"):
        report(ExecutionConformanceStatus.CRITICAL_DEVIATION, allowed=True)
