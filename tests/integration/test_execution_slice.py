"""Manifest 到实际执行 Attempt 的最小纵向验收。"""

import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from experiment_guardian.application.errors import AuthenticationError, ConflictError
from experiment_guardian.application.execution_artifacts import ExecutionArtifactService
from experiment_guardian.application.executions import ExecutionService
from experiment_guardian.application.identity import RequestIdentity
from experiment_guardian.application.services import GuardianApplication
from experiment_guardian.domain.contracts import (
    ConfigurationDocument,
    StoredObjectMetadata,
    SubmissionFinalizeCommand,
)
from experiment_guardian.domain.enums import (
    ConfigFormat,
    ExecutionAttemptStatus,
    ExecutionConformanceStatus,
    ExecutionFinishStatus,
    ExecutionRunStatus,
    UploadVerificationResult,
)
from experiment_guardian.domain.execution import (
    ExecutionArtifactFinalizeRequest,
    ExecutionArtifactPrepareRequest,
    ExecutionAttemptCreateRequest,
    ExecutionAttemptFinishRequest,
    ExecutionAttemptStartRequest,
    ExecutionCheckpointRequest,
    ExecutionHeartbeatRequest,
    ExecutionObservationSnapshot,
    ExecutionObserverInfo,
    ExecutionRunCreateRequest,
    ExecutionSubmissionPrepareRequest,
)
from experiment_guardian.infrastructure.models import AuditLog, ExecutionEvent
from experiment_guardian.infrastructure.repositories import (
    SqlAlchemyExecutionRepository,
    SqlAlchemyGovernanceRepository,
    SqlAlchemyPlanCheckRepository,
    SqlAlchemyProjectRepository,
    SqlAlchemySubmissionRepository,
)
from tests.integration.test_plan_check_slice import (
    command,
    complete_attestation,
    config_yaml,
    initialize_policy,
)
from tests.integration.test_submission_prepare_slice import FakeStorage


def service(factory: sessionmaker[Session]) -> ExecutionService:
    return ExecutionService(
        factory,
        SqlAlchemyProjectRepository(),
        SqlAlchemyExecutionRepository(),
        heartbeat_stale_seconds=180,
        credential_idle_seconds=3600,
        credential_absolute_seconds=86400,
    )


def execution_identity(identity: RequestIdentity, project_id: UUID) -> RequestIdentity:
    return RequestIdentity(
        user_id=identity.user_id,
        team_id=identity.team_id,
        token_id=uuid4(),
        project_id=project_id,
        scopes=frozenset({"execution:create", "execution:read", "execution:start"}),
    )


def manifest_identity(identity: RequestIdentity, project_id: UUID) -> RequestIdentity:
    return RequestIdentity(
        user_id=identity.user_id,
        team_id=identity.team_id,
        token_id=uuid4(),
        project_id=project_id,
        scopes=frozenset({"manifest:create"}),
        authentication_method="MCP_TOKEN",
    )


def snapshot(content: str | None = None) -> ExecutionObservationSnapshot:
    config = content or config_yaml()
    attestation = complete_attestation(config)
    return ExecutionObservationSnapshot(
        configuration=ConfigurationDocument(format=ConfigFormat.YAML, content=config),
        local_attestation=attestation,
        argv=attestation.run_command.model_copy(
            update={"value": ["python", "train.py", "--config", "config.yaml"]}
        ),
        dataset=attestation.run_command.model_copy(update={"value": "NTU60"}),
        protocol=attestation.run_command.model_copy(update={"value": "40/20"}),
    )


def prepared_run(
    factory: sessionmaker[Session],
) -> tuple[ExecutionService, RequestIdentity, UUID, UUID, str]:
    identity, project_id, intent_id, guardian = initialize_policy(factory)
    checked = guardian.experiment_check_plan(
        command(project_id=project_id, intent_id=intent_id), identity
    )
    manifest = guardian.run_manifest_create(
        plan_check_id=checked.plan_check_id,
        identity=manifest_identity(identity, project_id),
        idempotency_key=uuid4(),
    )
    caller = execution_identity(identity, project_id)
    executions = service(factory)
    run = executions.create_run(
        project_id=project_id,
        request=ExecutionRunCreateRequest(run_manifest_id=manifest.manifest_id),
        identity=caller,
        idempotency_key=uuid4(),
    )
    raw_credential = "egx_" + "r" * 48
    attempt = executions.create_attempt(
        project_id=project_id,
        run_id=run.execution_run_id,
        request=ExecutionAttemptCreateRequest(
            credential_sha256=hashlib.sha256(raw_credential.encode()).hexdigest(),
            credential_prefix=raw_credential[:12],
        ),
        identity=caller,
        idempotency_key=uuid4(),
    )
    return executions, caller, project_id, attempt.attempt.attempt_id, raw_credential


def test_execution_happy_path_is_traceable_and_idempotent(
    plan_check_session_factory: sessionmaker[Session],
) -> None:
    executions, caller, project_id, attempt_id, raw = prepared_run(plan_check_session_factory)
    credential = executions.authenticate_credential(raw)
    start_key = uuid4()
    start_request = ExecutionAttemptStartRequest(generation=1, snapshot=snapshot())
    started = executions.start_attempt(
        attempt_id=attempt_id,
        request=start_request,
        identity=credential,
        idempotency_key=start_key,
    )
    replayed_start = executions.start_attempt(
        attempt_id=attempt_id,
        request=start_request,
        identity=executions.authenticate_credential(raw),
        idempotency_key=start_key,
    )
    assert replayed_start.attempt.attempt_id == started.attempt.attempt_id
    assert replayed_start.attempt.status is started.attempt.status
    assert started.attempt.status is ExecutionAttemptStatus.RUNNING
    assert started.execution_run.status is ExecutionRunStatus.RUNNING
    assert started.attempt.start_conformance_status is ExecutionConformanceStatus.CONSISTENT

    heartbeat = ExecutionHeartbeatRequest(
        generation=1,
        sequence=1,
        observed_at=datetime.now(UTC),
        payload={"epoch": 1, "step": 12},
    )
    first_heartbeat = executions.heartbeat(
        attempt_id=attempt_id, request=heartbeat, identity=executions.authenticate_credential(raw)
    )
    replayed_heartbeat = executions.heartbeat(
        attempt_id=attempt_id, request=heartbeat, identity=executions.authenticate_credential(raw)
    )
    assert first_heartbeat.replayed is False
    assert replayed_heartbeat.replayed is True

    finish_key = uuid4()
    finish_request = ExecutionAttemptFinishRequest(
        generation=1,
        status=ExecutionFinishStatus.SUCCEEDED,
        final_snapshot=snapshot(),
        exit_code=0,
    )
    finished = executions.finish_attempt(
        attempt_id=attempt_id,
        request=finish_request,
        identity=executions.authenticate_credential(raw),
        idempotency_key=finish_key,
    )
    replayed_finish = executions.finish_attempt(
        attempt_id=attempt_id,
        request=finish_request,
        identity=executions.authenticate_credential(raw),
        idempotency_key=finish_key,
    )
    assert replayed_finish.attempt.attempt_id == finished.attempt.attempt_id
    assert replayed_finish.attempt.status is finished.attempt.status
    assert finished.execution_run.status is ExecutionRunStatus.SUCCEEDED
    assert finished.attempt.final_conformance_status is ExecutionConformanceStatus.CONSISTENT
    detail = executions.get_run(
        project_id=project_id,
        run_id=finished.execution_run.execution_run_id,
        identity=caller,
    )
    assert [event.sequence for event in detail.events] == list(range(1, len(detail.events) + 1))
    assert all(
        current.previous_event_hash == previous.event_hash
        for previous, current in zip(detail.events, detail.events[1:], strict=False)
    )
    with plan_check_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(ExecutionEvent)) == 4
        assert (
            session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.target_type == "EXECUTION_ATTEMPT")
            )
            >= 3
        )


def test_critical_runtime_deviation_blocks_start(
    plan_check_session_factory: sessionmaker[Session],
) -> None:
    executions, _, _, attempt_id, raw = prepared_run(plan_check_session_factory)
    changed = config_yaml(protocol="48/12")
    blocked = executions.start_attempt(
        attempt_id=attempt_id,
        request=ExecutionAttemptStartRequest(generation=1, snapshot=snapshot(changed)),
        identity=executions.authenticate_credential(raw),
        idempotency_key=uuid4(),
    )
    assert blocked.attempt.status is ExecutionAttemptStatus.BLOCKED
    assert blocked.execution_run.status is ExecutionRunStatus.BLOCKED
    assert blocked.attempt.start_conformance_status is ExecutionConformanceStatus.CRITICAL_DEVIATION
    with pytest.raises(ConflictError, match="只有 RUNNING"):
        executions.heartbeat(
            attempt_id=attempt_id,
            request=ExecutionHeartbeatRequest(
                generation=1,
                sequence=1,
                observed_at=datetime.now(UTC),
            ),
            identity=executions.authenticate_credential(raw),
        )


def test_mid_run_critical_deviation_is_sticky_and_idempotent(
    plan_check_session_factory: sessionmaker[Session],
) -> None:
    executions, caller, project_id, attempt_id, raw = prepared_run(plan_check_session_factory)
    started = executions.start_attempt(
        attempt_id=attempt_id,
        request=ExecutionAttemptStartRequest(generation=1, snapshot=snapshot()),
        identity=executions.authenticate_credential(raw),
        idempotency_key=uuid4(),
    )
    run_id = started.execution_run.execution_run_id
    observer = ExecutionObserverInfo(
        session_id=uuid4(), tool="experiment-guardian-run", version="1.0.0"
    )
    key = uuid4()
    changed = ExecutionCheckpointRequest(
        generation=1,
        sequence=1,
        observed_at=datetime.now(UTC),
        snapshot=snapshot(config_yaml(protocol="48/12")),
        observer=observer,
    )
    first = executions.checkpoint(
        attempt_id=attempt_id,
        request=changed,
        identity=executions.authenticate_credential(raw),
        idempotency_key=key,
    )
    replay = executions.checkpoint(
        attempt_id=attempt_id,
        request=changed,
        identity=executions.authenticate_credential(raw),
        idempotency_key=key,
    )
    assert first.conformance_report.status is ExecutionConformanceStatus.CRITICAL_DEVIATION
    assert first.critical_deviation_detected is True
    assert replay.replayed is True
    assert replay.event_sequence == first.event_sequence

    # 最终配置即使恢复原值，也不能抹去运行中已经记录的关键偏离。
    finished = executions.finish_attempt(
        attempt_id=attempt_id,
        request=ExecutionAttemptFinishRequest(
            generation=1,
            status=ExecutionFinishStatus.SUCCEEDED,
            final_snapshot=snapshot(),
            exit_code=0,
            observer=observer,
        ),
        identity=executions.authenticate_credential(raw),
        idempotency_key=uuid4(),
    )
    assert finished.attempt.status is ExecutionAttemptStatus.SUCCEEDED
    assert finished.attempt.critical_deviation_detected is True
    assert finished.execution_run.status is ExecutionRunStatus.BLOCKED
    detail = executions.get_run(project_id=project_id, run_id=run_id, identity=caller)
    assert detail.attempts[0].last_checkpoint_sequence == 1
    assert any(item.event_type == "attempt.checkpoint" for item in detail.events)


def test_old_generation_cannot_submit_checkpoint(
    plan_check_session_factory: sessionmaker[Session],
) -> None:
    executions, caller, project_id, attempt_id, raw = prepared_run(plan_check_session_factory)
    started = executions.start_attempt(
        attempt_id=attempt_id,
        request=ExecutionAttemptStartRequest(generation=1, snapshot=snapshot()),
        identity=executions.authenticate_credential(raw),
        idempotency_key=uuid4(),
    )
    executions.finish_attempt(
        attempt_id=attempt_id,
        request=ExecutionAttemptFinishRequest(
            generation=1,
            status=ExecutionFinishStatus.FAILED,
            final_snapshot=snapshot(),
            exit_code=1,
            failure_reason="fixture failure",
            retry_planned=True,
        ),
        identity=executions.authenticate_credential(raw),
        idempotency_key=uuid4(),
    )
    new_raw = "egx_" + "n" * 48
    resumed = executions.create_attempt(
        project_id=project_id,
        run_id=started.execution_run.execution_run_id,
        request=ExecutionAttemptCreateRequest(
            credential_sha256=hashlib.sha256(new_raw.encode()).hexdigest(),
            credential_prefix=new_raw[:12],
            resume_from_attempt_id=attempt_id,
            resume_checkpoint_sha256="a" * 64,
        ),
        identity=caller,
        idempotency_key=uuid4(),
    )
    assert resumed.attempt.generation == 2
    with pytest.raises(AuthenticationError, match="执行凭据"):
        executions.authenticate_credential(raw)


def test_execution_artifacts_handoff_reuses_fixed_versions(
    plan_check_session_factory: sessionmaker[Session],
) -> None:
    executions, caller, project_id, attempt_id, raw = prepared_run(plan_check_session_factory)
    started = executions.start_attempt(
        attempt_id=attempt_id,
        request=ExecutionAttemptStartRequest(generation=1, snapshot=snapshot()),
        identity=executions.authenticate_credential(raw),
        idempotency_key=uuid4(),
    )
    storage = FakeStorage()
    artifacts = ExecutionArtifactService(
        plan_check_session_factory,
        SqlAlchemyProjectRepository(),
        SqlAlchemyExecutionRepository(),
        SqlAlchemySubmissionRepository(),
        SqlAlchemyGovernanceRepository(),
        storage,
        900,
    )
    config = config_yaml().encode()
    result = json.dumps(
        {"schema_version": 1, "status": "COMPLETED", "metrics": {"top1": 0.83}}
    ).encode()
    observed_at = datetime.now(UTC).isoformat()
    observer = {
        "session_id": str(uuid4()),
        "tool": "experiment-guardian-run",
        "version": "test",
    }
    prepared = artifacts.prepare(
        attempt_id=attempt_id,
        request=ExecutionArtifactPrepareRequest.model_validate(
            {
                "generation": 1,
                "files": [
                    {
                        "filename": "config.yaml",
                        "artifact_type": "CONFIG",
                        "mime_type": "application/yaml",
                        "size_bytes": len(config),
                        "sha256": hashlib.sha256(config).hexdigest(),
                        "capture": {
                            "capture_kind": "CONFIG",
                            "source_reference": "config.yaml",
                            "observed_at": observed_at,
                            "observer": observer,
                        },
                    },
                    {
                        "filename": "result.json",
                        "artifact_type": "RESULT",
                        "mime_type": "application/json",
                        "size_bytes": len(result),
                        "sha256": hashlib.sha256(result).hexdigest(),
                        "capture": {
                            "capture_kind": "RESULT",
                            "source_reference": "output/result.json",
                            "observed_at": observed_at,
                            "observer": observer,
                        },
                    },
                ],
            }
        ),
        identity=executions.authenticate_credential(raw),
        idempotency_key=uuid4(),
    )
    payloads = {"config.yaml": config, "result.json": result}
    for target, call in zip(prepared.artifact_uploads, storage.calls, strict=True):
        object_key = str(call["object_key"])
        storage.objects[object_key] = StoredObjectMetadata(
            content_length=target.size_bytes,
            content_type=str(call["content_type"]),
            checksum_sha256=target.sha256,
            checksum_type="FULL_OBJECT",
            version_id=f"version-{target.artifact_id}",
            observed_at=datetime.now(UTC),
            evidence_source=f"s3://test/{object_key}",
        )
        storage.payloads[(object_key, f"version-{target.artifact_id}")] = payloads[target.filename]
    finalized = artifacts.finalize(
        attempt_id=attempt_id,
        request=ExecutionArtifactFinalizeRequest(
            generation=1,
            artifact_ids=[item.artifact_id for item in prepared.artifact_uploads],
        ),
        identity=executions.authenticate_credential(raw),
        idempotency_key=uuid4(),
    )
    assert finalized.verification_result is UploadVerificationResult.PASS
    executions.finish_attempt(
        attempt_id=attempt_id,
        request=ExecutionAttemptFinishRequest(
            generation=1,
            status=ExecutionFinishStatus.SUCCEEDED,
            final_snapshot=snapshot(),
            exit_code=0,
        ),
        identity=executions.authenticate_credential(raw),
        idempotency_key=uuid4(),
    )
    submission_identity = RequestIdentity(
        user_id=caller.user_id,
        team_id=caller.team_id,
        token_id=caller.token_id,
        project_id=caller.project_id,
        scopes=frozenset({"submission:create", "submission:finalize"}),
        authentication_method=caller.authentication_method,
    )
    handed_off = artifacts.prepare_submission(
        project_id=project_id,
        run_id=started.execution_run.execution_run_id,
        request=ExecutionSubmissionPrepareRequest(
            attempt_id=attempt_id,
            source_agent="experiment-guardian-run/test",
        ),
        identity=submission_identity,
        idempotency_key=uuid4(),
    )
    storage.inspection_calls.clear()
    guardian = GuardianApplication(
        plan_check_session_factory,
        SqlAlchemyProjectRepository(),
        SqlAlchemyPlanCheckRepository(),
        SqlAlchemyGovernanceRepository(),
        SqlAlchemySubmissionRepository(),
        storage,
    )
    receipt = guardian.submission_finalize(
        SubmissionFinalizeCommand(submission_id=handed_off.submission_id, idempotency_key=uuid4()),
        submission_identity,
    )
    assert receipt.verification_result is UploadVerificationResult.PASS
    assert storage.inspection_calls == []
