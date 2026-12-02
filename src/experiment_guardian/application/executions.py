"""Run Manifest 与 Submission 之间的实际执行应用服务。"""

from __future__ import annotations

import hashlib
import json
import shlex
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from experiment_guardian.application.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    InputValidationError,
    ResourceNotFoundError,
)
from experiment_guardian.application.identity import ExecutionIdentity, RequestIdentity
from experiment_guardian.application.transactions import run_with_serialization_retry
from experiment_guardian.domain.enums import (
    EvidenceApplicability,
    EvidenceType,
    ExecutionAttemptStatus,
    ExecutionConformanceStatus,
    ExecutionRunStatus,
    TeamRole,
)
from experiment_guardian.domain.execution import (
    EXECUTION_TOKEN_PREFIX,
    MAX_EXECUTION_EVENT_PAYLOAD_BYTES,
    ExecutionArtifactView,
    ExecutionAttemptCreateRequest,
    ExecutionAttemptFinishRequest,
    ExecutionAttemptMutationResult,
    ExecutionAttemptStartRequest,
    ExecutionAttemptView,
    ExecutionCheckpointReceipt,
    ExecutionCheckpointRequest,
    ExecutionCollectionIssue,
    ExecutionConformanceCheck,
    ExecutionConformanceReport,
    ExecutionCredentialReceipt,
    ExecutionCredentialRotateRequest,
    ExecutionEventView,
    ExecutionHeartbeatReceipt,
    ExecutionHeartbeatRequest,
    ExecutionObservationSnapshot,
    ExecutionObserverInfo,
    ExecutionRunCreateRequest,
    ExecutionRunDetail,
    ExecutionRunPage,
    ExecutionRunView,
    attempt_finish_transition,
    attempt_start_transition,
    run_status_after_finish,
    stable_execution_hash,
)
from experiment_guardian.domain.plan_check import (
    ConfigurationError,
    canonical_config_hash,
    parse_configuration,
)
from experiment_guardian.infrastructure.models import (
    AuditLog,
    ExecutionAttempt,
    ExecutionCredential,
    ExecutionEvent,
    ExecutionRun,
    RunManifest,
    TeamMember,
)
from experiment_guardian.infrastructure.repositories import (
    SqlAlchemyExecutionRepository,
    SqlAlchemyProjectRepository,
    SqlAlchemySubmissionRepository,
)

EXECUTION_WRITE_SCOPES = frozenset(
    {"execution:heartbeat", "execution:finish", "execution:artifact"}
)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _document_hash(snapshot: ExecutionObservationSnapshot) -> str:
    return hashlib.sha256(snapshot.configuration.content.encode("utf-8")).hexdigest()


CRITICAL_COLLECTION_COMPONENTS = frozenset({"CONFIG", "CODE", "DATA", "COMMAND"})


def _field_value(field: object) -> object | None:
    applicability = getattr(field, "applicability", None)
    return (
        getattr(field, "value", None) if applicability is EvidenceApplicability.APPLICABLE else None
    )


def _compact_event_check(item: ExecutionConformanceCheck) -> dict[str, object]:
    """事件保存可定位差异；大值用哈希代替，完整最新报告仍保存在 Attempt。"""

    def bounded(value: object) -> object:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, default=str).encode()
        return value if len(encoded) <= 512 else {"sha256": stable_execution_hash(value)}

    return {
        "code": item.code,
        "field_path": item.field_path,
        "outcome": item.outcome,
        "blocking": item.blocking,
        "expected": bounded(item.expected),
        "actual": bounded(item.actual),
        "message": item.message,
    }


class ExecutionService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        projects: SqlAlchemyProjectRepository,
        executions: SqlAlchemyExecutionRepository,
        submissions: SqlAlchemySubmissionRepository | None = None,
        *,
        heartbeat_stale_seconds: int,
        credential_idle_seconds: int,
        credential_absolute_seconds: int,
    ) -> None:
        self._session_factory = session_factory
        self._projects = projects
        self._executions = executions
        self._submissions = submissions
        self._heartbeat_stale_seconds = heartbeat_stale_seconds
        self._credential_idle_seconds = credential_idle_seconds
        self._credential_absolute_seconds = credential_absolute_seconds

    def create_run(
        self,
        *,
        project_id: UUID,
        request: ExecutionRunCreateRequest,
        identity: RequestIdentity,
        idempotency_key: UUID,
    ) -> ExecutionRunView:
        self._require_project_scope(
            identity, api_scope="execution:create", mcp_scope="manifest:create"
        )
        if (
            identity.authentication_method in {"MCP_TOKEN", "MCP_OAUTH"}
            and identity.project_id != project_id
        ):
            raise AuthorizationError("MCP 身份未绑定当前项目")
        request_hash = stable_execution_hash(
            {"project_id": str(project_id), **request.model_dump(mode="json")}
        )

        def persist() -> ExecutionRunView:
            with self._session_factory() as session, session.begin():
                project = self._projects.require_project_member(
                    session,
                    project_id=project_id,
                    user_id=identity.user_id,
                    team_id=identity.team_id,
                )
                existing = self._executions.find_run_idempotency(
                    session, created_by=identity.user_id, idempotency_key=idempotency_key
                )
                if existing is not None:
                    if existing.request_hash != request_hash:
                        raise ConflictError("相同 Idempotency-Key 已用于不同的 ExecutionRun 请求")
                    return self._run_view(session, existing)
                manifest = session.get(RunManifest, request.run_manifest_id)
                if manifest is None or manifest.project_id != project_id:
                    raise ResourceNotFoundError("项目中不存在该 Run Manifest")
                expected = self._expected_snapshot(manifest)
                now = datetime.now(UTC)
                run = ExecutionRun(
                    team_id=project.team_id,
                    project_id=project_id,
                    run_manifest_id=manifest.id,
                    created_by=identity.user_id,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    status=ExecutionRunStatus.READY,
                    current_generation=0,
                    expected_snapshot=expected,
                    expected_snapshot_hash=stable_execution_hash(expected),
                    last_activity_at=now,
                )
                session.add(run)
                session.flush()
                self._event(
                    session,
                    run=run,
                    attempt=None,
                    event_type="run.created",
                    payload={"status": run.status.value, "manifest_id": str(manifest.id)},
                    idempotency_key=idempotency_key,
                )
                self._audit(
                    session,
                    run=run,
                    identity=identity,
                    action="execution.run.create",
                    target_type="EXECUTION_RUN",
                    target_id=run.id,
                    after={
                        "status": run.status.value,
                        "manifest_id": str(manifest.id),
                        "expected_snapshot_hash": run.expected_snapshot_hash,
                    },
                )
                return self._run_view(session, run)

        try:
            return run_with_serialization_retry(persist)
        except IntegrityError as exc:
            raise ConflictError("ExecutionRun 与现有数据冲突，请使用相同幂等键重试") from exc

    def create_attempt(
        self,
        *,
        project_id: UUID,
        run_id: UUID,
        request: ExecutionAttemptCreateRequest,
        identity: RequestIdentity,
        idempotency_key: UUID,
    ) -> ExecutionAttemptMutationResult:
        self._require_api_scope(identity, "execution:start")
        request_hash = stable_execution_hash(request.model_dump(mode="json"))

        def persist() -> ExecutionAttemptMutationResult:
            with self._session_factory() as session, session.begin():
                run = self._require_run_member(
                    session,
                    project_id=project_id,
                    run_id=run_id,
                    identity=identity,
                    for_update=True,
                )
                role = self._projects.require_member(
                    session, user_id=identity.user_id, team_id=run.team_id
                )
                if identity.user_id != run.created_by and role is not TeamRole.OWNER:
                    raise AuthorizationError("只有 ExecutionRun 创建者或 Owner 可以创建 Attempt")
                existing = self._executions.find_attempt_idempotency(
                    session, run_id=run.id, idempotency_key=idempotency_key
                )
                if existing is not None:
                    if existing.request_hash != request_hash:
                        raise ConflictError("相同 Idempotency-Key 已用于不同的 Attempt 请求")
                    credential = self._executions.active_credential(session, existing.id)
                    return ExecutionAttemptMutationResult(
                        execution_run=self._run_view(session, run),
                        attempt=self._attempt_view(session, existing),
                        credential=self._credential_receipt(credential) if credential else None,
                    )
                if run.status in {
                    ExecutionRunStatus.SUCCEEDED,
                    ExecutionRunStatus.FAILED,
                    ExecutionRunStatus.TERMINATED,
                }:
                    raise ConflictError("终态 ExecutionRun 不能创建新 Attempt")
                latest = self._executions.latest_attempt(session, run.id)
                if latest is not None and latest.status in {
                    ExecutionAttemptStatus.CREATED,
                    ExecutionAttemptStatus.AWAITING_EXPLANATION,
                    ExecutionAttemptStatus.RUNNING,
                }:
                    if latest.status is ExecutionAttemptStatus.RUNNING and self._is_stale(latest):
                        latest.status = ExecutionAttemptStatus.LOST
                        latest.ended_at = datetime.now(UTC)
                        self._executions.revoke_attempt_credentials(
                            session, attempt_id=latest.id, reason="HEARTBEAT_STALE"
                        )
                        self._event(
                            session,
                            run=run,
                            attempt=latest,
                            event_type="attempt.lost",
                            payload={"reason": "HEARTBEAT_STALE"},
                            idempotency_key=uuid4(),
                        )
                    else:
                        raise ConflictError("ExecutionRun 已存在尚未结束的 Attempt")
                if latest is not None:
                    self._executions.revoke_attempt_credentials(
                        session,
                        attempt_id=latest.id,
                        reason="SUPERSEDED_BY_NEW_ATTEMPT",
                    )
                self._validate_resume(session, run, request)
                run.current_generation += 1
                run.status = ExecutionRunStatus.READY
                run.ended_at = None
                now = datetime.now(UTC)
                run.last_activity_at = now
                attempt = ExecutionAttempt(
                    execution_run_id=run.id,
                    created_by=identity.user_id,
                    attempt_number=self._executions.next_attempt_number(session, run.id),
                    generation=run.current_generation,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    status=ExecutionAttemptStatus.CREATED,
                    resume_from_attempt_id=request.resume_from_attempt_id,
                    resume_checkpoint_sha256=request.resume_checkpoint_sha256,
                    retry_reason=request.retry_reason,
                    last_heartbeat_sequence=0,
                )
                session.add(attempt)
                session.flush()
                credential = self._new_credential(
                    session,
                    run=run,
                    attempt=attempt,
                    identity=identity,
                    token_hash=request.credential_sha256.lower(),
                    token_prefix=request.credential_prefix,
                )
                self._event(
                    session,
                    run=run,
                    attempt=attempt,
                    event_type="attempt.created",
                    payload={
                        "attempt_number": attempt.attempt_number,
                        "generation": attempt.generation,
                        "resume_from_attempt_id": (
                            str(attempt.resume_from_attempt_id)
                            if attempt.resume_from_attempt_id
                            else None
                        ),
                    },
                    idempotency_key=idempotency_key,
                )
                self._audit(
                    session,
                    run=run,
                    identity=identity,
                    action="execution.attempt.create",
                    target_type="EXECUTION_ATTEMPT",
                    target_id=attempt.id,
                    after={
                        "generation": attempt.generation,
                        "credential_id": str(credential.id),
                        "credential_prefix": credential.token_prefix,
                    },
                )
                return ExecutionAttemptMutationResult(
                    execution_run=self._run_view(session, run),
                    attempt=self._attempt_view(session, attempt),
                    credential=self._credential_receipt(credential),
                )

        return run_with_serialization_retry(persist)

    def authenticate_credential(self, raw_token: str) -> ExecutionIdentity:
        if not raw_token.startswith(EXECUTION_TOKEN_PREFIX):
            raise AuthenticationError("执行凭据无效、已过期或已撤销")
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        with self._session_factory() as session, session.begin():
            credential = self._executions.credential_by_hash(session, digest, for_update=True)
            now = datetime.now(UTC)
            if (
                credential is None
                or credential.revoked_at is not None
                or _aware(credential.expires_at) <= now
                or _aware(credential.absolute_expires_at) <= now
            ):
                raise AuthenticationError("执行凭据无效、已过期或已撤销")
            attempt = self._executions.get_attempt(session, credential.attempt_id)
            run = self._executions.get_run(session, credential.execution_run_id)
            membership = session.get(
                TeamMember,
                {"team_id": credential.team_id, "user_id": credential.issued_to_user_id},
            )
            if (
                attempt is None
                or run is None
                or membership is None
                or run.project_id != credential.project_id
                or run.current_generation != credential.generation
                or attempt.generation != credential.generation
                or attempt.status is ExecutionAttemptStatus.LOST
            ):
                raise AuthenticationError("执行凭据与当前 Attempt 状态不一致")
            credential.last_used_at = now
            credential.expires_at = min(
                now + timedelta(seconds=self._credential_idle_seconds),
                _aware(credential.absolute_expires_at),
            )
            return ExecutionIdentity(
                credential_id=credential.id,
                attempt_id=attempt.id,
                execution_run_id=run.id,
                project_id=run.project_id,
                team_id=run.team_id,
                user_id=credential.issued_to_user_id,
                generation=credential.generation,
                scopes=frozenset(credential.scopes),
                expires_at=_aware(credential.expires_at),
            )

    def start_attempt(
        self,
        *,
        attempt_id: UUID,
        request: ExecutionAttemptStartRequest,
        identity: ExecutionIdentity,
        idempotency_key: UUID,
    ) -> ExecutionAttemptMutationResult:
        return run_with_serialization_retry(
            lambda: self._start_attempt_once(attempt_id, request, identity, idempotency_key)
        )

    def _start_attempt_once(
        self,
        attempt_id: UUID,
        request: ExecutionAttemptStartRequest,
        identity: ExecutionIdentity,
        idempotency_key: UUID,
    ) -> ExecutionAttemptMutationResult:
        with self._session_factory() as session, session.begin():
            run, attempt = self._require_execution_identity(
                session, attempt_id=attempt_id, identity=identity
            )
            if request.generation != identity.generation:
                raise ConflictError("启动请求 generation 与执行凭据不一致")
            snapshot = request.snapshot.model_dump(mode="json")
            snapshot_hash = stable_execution_hash(snapshot)
            if attempt.start_snapshot_hash is not None:
                if attempt.start_snapshot_hash != snapshot_hash:
                    raise ConflictError("Attempt 不能替换已提交的启动快照")
                if attempt.deviation_explanation == request.deviation_explanation:
                    return ExecutionAttemptMutationResult(
                        execution_run=self._run_view(session, run),
                        attempt=self._attempt_view(session, attempt),
                    )
            report = self._evaluate_snapshot(
                run=run,
                snapshot=request.snapshot,
                stage="EXECUTION_START",
                deviation_explanation=request.deviation_explanation,
            )
            try:
                next_status = attempt_start_transition(attempt.status, report)
            except ValueError as exc:
                raise ConflictError(str(exc)) from exc
            now = datetime.now(UTC)
            attempt.start_snapshot = snapshot
            attempt.start_snapshot_hash = snapshot_hash
            attempt.start_conformance_status = report.status
            attempt.start_conformance_report = report.model_dump(mode="json")
            attempt.deviation_explanation = request.deviation_explanation
            attempt.status = next_status
            run.last_activity_at = now
            if next_status is ExecutionAttemptStatus.RUNNING:
                attempt.started_at = now
                attempt.last_heartbeat_at = now
                run.status = ExecutionRunStatus.RUNNING
                run.started_at = run.started_at or now
                event_type = "attempt.started"
            elif next_status is ExecutionAttemptStatus.AWAITING_EXPLANATION:
                run.status = ExecutionRunStatus.AWAITING_EXPLANATION
                event_type = "attempt.awaiting_explanation"
            else:
                run.status = ExecutionRunStatus.BLOCKED
                run.ended_at = now
                event_type = "attempt.blocked"
            self._event(
                session,
                run=run,
                attempt=attempt,
                event_type=event_type,
                payload={
                    "status": next_status.value,
                    "conformance_status": report.status.value,
                    "allowed_to_start": report.allowed_to_start,
                    "snapshot_hash": snapshot_hash,
                },
                idempotency_key=idempotency_key,
            )
            self._execution_audit(
                session,
                run=run,
                identity=identity,
                action=f"execution.{event_type}",
                target_id=attempt.id,
                after={
                    "status": next_status.value,
                    "conformance_status": report.status.value,
                    "snapshot_hash": snapshot_hash,
                },
            )
            return ExecutionAttemptMutationResult(
                execution_run=self._run_view(session, run),
                attempt=self._attempt_view(session, attempt),
            )

    def heartbeat(
        self,
        *,
        attempt_id: UUID,
        request: ExecutionHeartbeatRequest,
        identity: ExecutionIdentity,
    ) -> ExecutionHeartbeatReceipt:
        request_hash = stable_execution_hash(request.model_dump(mode="json"))
        with self._session_factory() as session, session.begin():
            run, attempt = self._require_execution_identity(
                session, attempt_id=attempt_id, identity=identity
            )
            if request.generation != identity.generation:
                raise ConflictError("心跳 generation 与执行凭据不一致")
            if attempt.status is not ExecutionAttemptStatus.RUNNING:
                raise ConflictError("只有 RUNNING Attempt 可以发送心跳")
            if request.sequence < attempt.last_heartbeat_sequence:
                raise ConflictError("心跳 sequence 早于服务端已接收值")
            if request.sequence == attempt.last_heartbeat_sequence:
                if attempt.last_heartbeat_request_hash != request_hash:
                    raise ConflictError("相同心跳 sequence 携带了不同内容")
                credential = session.get(ExecutionCredential, identity.credential_id)
                assert credential is not None
                return ExecutionHeartbeatReceipt(
                    attempt_id=attempt.id,
                    generation=attempt.generation,
                    sequence=request.sequence,
                    received_at=_aware(attempt.last_heartbeat_at or datetime.now(UTC)),
                    expires_at=_aware(credential.expires_at),
                    replayed=True,
                )
            if request.sequence != attempt.last_heartbeat_sequence + 1:
                raise ConflictError("心跳 sequence 必须连续递增")
            now = datetime.now(UTC)
            if _aware(request.observed_at) > now + timedelta(minutes=5):
                raise InputValidationError("observed_at 不能超过服务端时间五分钟")
            attempt.last_heartbeat_sequence = request.sequence
            attempt.last_heartbeat_request_hash = request_hash
            attempt.last_heartbeat_observed_at = request.observed_at
            attempt.last_heartbeat_at = now
            run.last_activity_at = now
            credential = session.get(ExecutionCredential, identity.credential_id)
            assert credential is not None
            return ExecutionHeartbeatReceipt(
                attempt_id=attempt.id,
                generation=attempt.generation,
                sequence=request.sequence,
                received_at=now,
                expires_at=_aware(credential.expires_at),
            )

    def checkpoint(
        self,
        *,
        attempt_id: UUID,
        request: ExecutionCheckpointRequest,
        identity: ExecutionIdentity,
        idempotency_key: UUID,
    ) -> ExecutionCheckpointReceipt:
        return run_with_serialization_retry(
            lambda: self._checkpoint_once(attempt_id, request, identity, idempotency_key)
        )

    def _checkpoint_once(
        self,
        attempt_id: UUID,
        request: ExecutionCheckpointRequest,
        identity: ExecutionIdentity,
        idempotency_key: UUID,
    ) -> ExecutionCheckpointReceipt:
        request_hash = stable_execution_hash(request.model_dump(mode="json"))
        with self._session_factory() as session, session.begin():
            run, attempt = self._require_execution_identity(
                session, attempt_id=attempt_id, identity=identity
            )
            if request.generation != identity.generation:
                raise ConflictError("checkpoint generation 与执行凭据不一致")
            if attempt.status is not ExecutionAttemptStatus.RUNNING:
                raise ConflictError("只有 RUNNING Attempt 可以提交 checkpoint")
            if request.sequence < attempt.last_checkpoint_sequence:
                raise ConflictError("checkpoint sequence 早于服务端已接收值")
            if request.sequence == attempt.last_checkpoint_sequence:
                if attempt.last_checkpoint_request_hash != request_hash:
                    raise ConflictError("相同 checkpoint sequence 携带了不同内容")
                event = self._executions.event_by_idempotency(
                    session, run_id=run.id, idempotency_key=idempotency_key
                )
                if event is None or attempt.latest_checkpoint_conformance_report is None:
                    raise ConflictError("checkpoint 重放记录不完整")
                return ExecutionCheckpointReceipt(
                    attempt_id=attempt.id,
                    generation=attempt.generation,
                    sequence=request.sequence,
                    event_sequence=event.sequence,
                    received_at=_aware(attempt.last_checkpoint_at or datetime.now(UTC)),
                    conformance_report=ExecutionConformanceReport.model_validate(
                        attempt.latest_checkpoint_conformance_report
                    ),
                    critical_deviation_detected=attempt.critical_deviation_detected,
                    replayed=True,
                )
            if request.sequence != attempt.last_checkpoint_sequence + 1:
                raise ConflictError("checkpoint sequence 必须连续递增")
            now = datetime.now(UTC)
            if _aware(request.observed_at) > now + timedelta(minutes=5):
                raise InputValidationError("observed_at 不能超过服务端时间五分钟")
            self._bind_observer(attempt, request.observer)
            if request.snapshot is None:
                report = self._unavailable_snapshot_report(
                    run=run,
                    stage="EXECUTION_MID_RUN",
                    collection_issues=request.collection_issues,
                    deviation_explanation=attempt.deviation_explanation,
                )
                snapshot = None
                snapshot_hash = report.observed_snapshot_hash
            else:
                report = self._evaluate_snapshot(
                    run=run,
                    snapshot=request.snapshot,
                    stage="EXECUTION_MID_RUN",
                    deviation_explanation=attempt.deviation_explanation,
                    reference_snapshot=attempt.start_snapshot,
                    collection_issues=request.collection_issues,
                )
                snapshot = request.snapshot.model_dump(mode="json")
                snapshot_hash = stable_execution_hash(snapshot)
            attempt.last_checkpoint_sequence = request.sequence
            attempt.last_checkpoint_request_hash = request_hash
            attempt.last_checkpoint_observed_at = request.observed_at
            attempt.last_checkpoint_at = now
            attempt.latest_checkpoint_snapshot = snapshot
            attempt.latest_checkpoint_snapshot_hash = snapshot_hash
            attempt.latest_checkpoint_conformance_status = report.status
            attempt.latest_checkpoint_conformance_report = report.model_dump(mode="json")
            if report.status is ExecutionConformanceStatus.CRITICAL_DEVIATION:
                attempt.critical_deviation_detected = True
                attempt.first_critical_deviation_at = attempt.first_critical_deviation_at or now
            run.last_activity_at = now
            payload: dict[str, object] = {
                "checkpoint_sequence": request.sequence,
                "observed_at": request.observed_at.isoformat(),
                "snapshot_hash": snapshot_hash,
                "conformance_status": report.status.value,
                "checks": [_compact_event_check(item) for item in report.checks],
                "collection_issues": [
                    item.model_dump(mode="json") for item in request.collection_issues
                ],
            }
            self._event(
                session,
                run=run,
                attempt=attempt,
                event_type="attempt.checkpoint",
                payload=payload,
                idempotency_key=idempotency_key,
            )
            event = self._executions.event_by_idempotency(
                session, run_id=run.id, idempotency_key=idempotency_key
            )
            assert event is not None
            self._execution_audit(
                session,
                run=run,
                identity=identity,
                action="execution.attempt.checkpoint",
                target_id=attempt.id,
                after={
                    "checkpoint_sequence": request.sequence,
                    "conformance_status": report.status.value,
                    "critical_deviation_detected": attempt.critical_deviation_detected,
                },
            )
            return ExecutionCheckpointReceipt(
                attempt_id=attempt.id,
                generation=attempt.generation,
                sequence=request.sequence,
                event_sequence=event.sequence,
                received_at=now,
                conformance_report=report,
                critical_deviation_detected=attempt.critical_deviation_detected,
            )

    def finish_attempt(
        self,
        *,
        attempt_id: UUID,
        request: ExecutionAttemptFinishRequest,
        identity: ExecutionIdentity,
        idempotency_key: UUID,
    ) -> ExecutionAttemptMutationResult:
        return run_with_serialization_retry(
            lambda: self._finish_attempt_once(attempt_id, request, identity, idempotency_key)
        )

    def _finish_attempt_once(
        self,
        attempt_id: UUID,
        request: ExecutionAttemptFinishRequest,
        identity: ExecutionIdentity,
        idempotency_key: UUID,
    ) -> ExecutionAttemptMutationResult:
        with self._session_factory() as session, session.begin():
            run, attempt = self._require_execution_identity(
                session, attempt_id=attempt_id, identity=identity
            )
            if request.generation != identity.generation:
                raise ConflictError("结束请求 generation 与执行凭据不一致")
            final_snapshot = (
                request.final_snapshot.model_dump(mode="json")
                if request.final_snapshot is not None
                else None
            )
            final_snapshot_hash = stable_execution_hash(
                final_snapshot
                if final_snapshot is not None
                else {
                    "unavailable": True,
                    "collection_issues": [
                        item.model_dump(mode="json") for item in request.collection_issues
                    ],
                }
            )
            if attempt.final_snapshot_hash is not None:
                if (
                    attempt.final_snapshot_hash != final_snapshot_hash
                    or attempt.status.value != request.status.value
                    or attempt.exit_code != request.exit_code
                    or attempt.failure_reason != request.failure_reason
                    or attempt.retry_planned != request.retry_planned
                ):
                    raise ConflictError("终态 Attempt 不能使用不同结果重放")
                return ExecutionAttemptMutationResult(
                    execution_run=self._run_view(session, run),
                    attempt=self._attempt_view(session, attempt),
                )
            try:
                attempt_status = attempt_finish_transition(attempt.status, request.status)
            except ValueError as exc:
                raise ConflictError(str(exc)) from exc
            if request.observer is not None:
                self._bind_observer(attempt, request.observer)
            if request.final_snapshot is None:
                report = self._unavailable_snapshot_report(
                    run=run,
                    stage="EXECUTION_FINAL",
                    collection_issues=request.collection_issues,
                    deviation_explanation=attempt.deviation_explanation,
                )
            else:
                report = self._evaluate_snapshot(
                    run=run,
                    snapshot=request.final_snapshot,
                    stage="EXECUTION_FINAL",
                    deviation_explanation=attempt.deviation_explanation,
                    reference_snapshot=attempt.start_snapshot,
                    collection_issues=request.collection_issues,
                )
            now = datetime.now(UTC)
            attempt.status = attempt_status
            attempt.final_snapshot = final_snapshot
            attempt.final_snapshot_hash = final_snapshot_hash
            attempt.final_conformance_status = report.status
            attempt.final_conformance_report = report.model_dump(mode="json")
            if report.status is ExecutionConformanceStatus.CRITICAL_DEVIATION:
                attempt.critical_deviation_detected = True
                attempt.first_critical_deviation_at = attempt.first_critical_deviation_at or now
            attempt.exit_code = request.exit_code
            attempt.failure_reason = request.failure_reason
            attempt.retry_planned = request.retry_planned
            attempt.ended_at = now
            run.last_activity_at = now
            run.ended_at = now
            run.status = (
                ExecutionRunStatus.BLOCKED
                if report.status is ExecutionConformanceStatus.CRITICAL_DEVIATION
                or attempt.critical_deviation_detected
                else run_status_after_finish(request.status, retry_planned=request.retry_planned)
            )
            self._event(
                session,
                run=run,
                attempt=attempt,
                event_type="attempt.finished",
                payload={
                    "status": attempt.status.value,
                    "run_status": run.status.value,
                    "exit_code": attempt.exit_code,
                    "retry_planned": request.retry_planned,
                    "conformance_status": report.status.value,
                },
                idempotency_key=idempotency_key,
            )
            self._execution_audit(
                session,
                run=run,
                identity=identity,
                action="execution.attempt.finish",
                target_id=attempt.id,
                after={
                    "attempt_status": attempt.status.value,
                    "run_status": run.status.value,
                    "conformance_status": report.status.value,
                    "final_snapshot_hash": final_snapshot_hash,
                },
            )
            return ExecutionAttemptMutationResult(
                execution_run=self._run_view(session, run),
                attempt=self._attempt_view(session, attempt),
            )

    def rotate_credential(
        self,
        *,
        project_id: UUID,
        attempt_id: UUID,
        request: ExecutionCredentialRotateRequest,
        identity: RequestIdentity,
        idempotency_key: UUID,
    ) -> ExecutionCredentialReceipt:
        self._require_api_scope(identity, "execution:start")
        with self._session_factory() as session, session.begin():
            attempt = self._executions.get_attempt(session, attempt_id, for_update=True)
            run = (
                self._executions.get_run(session, attempt.execution_run_id, for_update=True)
                if attempt
                else None
            )
            if run is None or attempt is None or run.project_id != project_id:
                raise ResourceNotFoundError("项目中不存在该 ExecutionAttempt")
            self._projects.require_project_member(
                session,
                project_id=project_id,
                user_id=identity.user_id,
                team_id=identity.team_id,
            )
            role = self._projects.require_member(
                session, user_id=identity.user_id, team_id=run.team_id
            )
            if identity.user_id != run.created_by and role is not TeamRole.OWNER:
                raise AuthorizationError("只有 Run 创建者或 Owner 可以轮换执行凭据")
            if attempt.status not in {
                ExecutionAttemptStatus.CREATED,
                ExecutionAttemptStatus.AWAITING_EXPLANATION,
                ExecutionAttemptStatus.RUNNING,
            }:
                raise ConflictError("终态 Attempt 不能轮换执行凭据")
            active = self._executions.active_credential(session, attempt.id)
            requested_hash = request.credential_sha256.lower()
            if active is not None and active.token_hash == requested_hash:
                return self._credential_receipt(active)
            self._executions.revoke_attempt_credentials(
                session, attempt_id=attempt.id, reason="CREDENTIAL_ROTATED"
            )
            credential = self._new_credential(
                session,
                run=run,
                attempt=attempt,
                identity=identity,
                token_hash=requested_hash,
                token_prefix=request.credential_prefix,
            )
            self._event(
                session,
                run=run,
                attempt=attempt,
                event_type="credential.rotated",
                payload={"credential_id": str(credential.id), "prefix": credential.token_prefix},
                idempotency_key=idempotency_key,
            )
            self._audit(
                session,
                run=run,
                identity=identity,
                action="execution.credential.rotate",
                target_type="EXECUTION_CREDENTIAL",
                target_id=credential.id,
                after={"attempt_id": str(attempt.id), "prefix": credential.token_prefix},
            )
            return self._credential_receipt(credential)

    def list_runs(
        self, *, project_id: UUID, identity: RequestIdentity, limit: int = 20
    ) -> ExecutionRunPage:
        self._require_read_scope(identity)
        with self._session_factory() as session:
            self._projects.require_project_member(
                session,
                project_id=project_id,
                user_id=identity.user_id,
                team_id=identity.team_id,
            )
            return ExecutionRunPage(
                items=[
                    self._run_view(session, row)
                    for row in self._executions.list_runs(
                        session, project_id=project_id, limit=min(max(limit, 1), 50)
                    )
                ]
            )

    def get_run(
        self,
        *,
        project_id: UUID,
        run_id: UUID,
        identity: RequestIdentity,
        after_event_sequence: int = 0,
        event_limit: int = 100,
    ) -> ExecutionRunDetail:
        self._require_read_scope(identity)
        with self._session_factory() as session:
            run = self._require_run_member(
                session, project_id=project_id, run_id=run_id, identity=identity
            )
            base = self._run_view(session, run)
            events = self._executions.list_events(
                session,
                run_id=run.id,
                after=max(after_event_sequence, 0),
                limit=min(max(event_limit, 1), 100),
            )
            return ExecutionRunDetail(
                **base.model_dump(),
                expected_snapshot=run.expected_snapshot,
                events=[self._event_view(item) for item in events],
            )

    def get_run_for_mcp(
        self,
        *,
        run_id: UUID,
        identity: RequestIdentity,
        after_event_sequence: int,
        event_limit: int,
    ) -> ExecutionRunDetail:
        if identity.project_id is None:
            raise AuthorizationError("MCP 身份未绑定项目")
        return self.get_run(
            project_id=identity.project_id,
            run_id=run_id,
            identity=identity,
            after_event_sequence=after_event_sequence,
            event_limit=event_limit,
        )

    @staticmethod
    def _expected_snapshot(manifest: RunManifest) -> dict[str, object]:
        return {
            "schema_version": manifest.schema_version,
            "project_id": str(manifest.project_id),
            "manifest_id": str(manifest.id),
            "manifest_hash": manifest.manifest_hash,
            "plan_check_id": str(manifest.plan_check_id),
            "context_id": str(manifest.context_id),
            "context_version": manifest.context_version,
            "intent_id": str(manifest.intent_id),
            "intent_version": manifest.intent_version,
            "configuration": manifest.config_snapshot.get("document"),
            "parsed_configuration": manifest.config_snapshot.get("parsed"),
            "config_hash": manifest.config_hash,
            "config_document_hash": manifest.config_document_hash,
            "git_branch": manifest.git_branch,
            "git_commit": manifest.git_commit,
            "git_diff_hash": manifest.git_diff_hash,
            "dataset": manifest.dataset,
            "protocol": manifest.protocol,
            "seed": manifest.seed,
            "checkpoint": manifest.checkpoint,
            "command": manifest.command,
            "environment": manifest.environment,
            "experiment_plan": manifest.evidence_snapshot.get("experiment_plan"),
            "invariant_check": manifest.evidence_snapshot.get("invariant_check"),
        }

    def _evaluate_snapshot(
        self,
        *,
        run: ExecutionRun,
        snapshot: ExecutionObservationSnapshot,
        stage: Literal["EXECUTION_START", "EXECUTION_MID_RUN", "EXECUTION_FINAL"],
        deviation_explanation: str | None,
        reference_snapshot: dict[str, object] | None = None,
        collection_issues: list[ExecutionCollectionIssue] | None = None,
    ) -> ExecutionConformanceReport:
        expected = run.expected_snapshot
        try:
            parsed = parse_configuration(snapshot.configuration)
        except ConfigurationError as exc:
            raise InputValidationError(str(exc)) from exc
        document_hash = _document_hash(snapshot)
        canonical_hash = canonical_config_hash(parsed)
        local = snapshot.local_attestation
        checks: list[ExecutionConformanceCheck] = []

        def compare(
            code: str,
            field_path: str,
            actual: object,
            expected_value: object,
            *,
            blocking: bool,
        ) -> None:
            matches = type(actual) is type(expected_value) and actual == expected_value
            checks.append(
                ExecutionConformanceCheck(
                    code=code,
                    field_path=field_path,
                    outcome="MATCH" if matches else "VIOLATED",
                    expected=expected_value,
                    actual=actual,
                    message=(
                        f"{field_path} 与 Manifest 一致"
                        if matches
                        else f"{field_path} 与 Manifest 不一致"
                    ),
                    blocking=blocking and not matches,
                    evidence_type=EvidenceType.LOCAL_ATTESTED,
                    evidence_source="execution observation snapshot",
                )
            )

        compare(
            "CONFIG_DOCUMENT_HASH",
            "configuration.document_sha256",
            document_hash,
            expected["config_document_hash"],
            blocking=True,
        )
        compare(
            "CONFIG_CANONICAL_HASH",
            "configuration.canonical_sha256",
            canonical_hash,
            expected["config_hash"],
            blocking=True,
        )
        compare(
            "CONFIG_ATTESTED_HASH",
            "local_attestation.config_sha256",
            _field_value(local.config_sha256),
            document_hash,
            blocking=True,
        )
        compare(
            "GIT_BRANCH",
            "git.branch",
            _field_value(local.git_branch),
            expected["git_branch"],
            blocking=False,
        )
        compare(
            "GIT_COMMIT",
            "git.commit",
            _field_value(local.git_commit),
            expected["git_commit"],
            blocking=True,
        )
        compare(
            "RUN_COMMAND",
            "command",
            _field_value(local.run_command),
            expected["command"],
            blocking=True,
        )
        compare(
            "PROCESS_ARGV",
            "argv",
            shlex.join(snapshot.argv.value),
            expected["command"],
            blocking=True,
        )
        compare("DATASET", "dataset", snapshot.dataset.value, expected["dataset"], blocking=True)
        compare(
            "PROTOCOL", "protocol", snapshot.protocol.value, expected["protocol"], blocking=True
        )
        if expected.get("git_diff_hash") is not None:
            compare(
                "GIT_DIFF_HASH",
                "git.diff_sha256",
                _field_value(local.git_diff_sha256),
                expected["git_diff_hash"],
                blocking=True,
            )
        if expected.get("checkpoint") is not None:
            compare(
                "CHECKPOINT",
                "checkpoint",
                _field_value(local.checkpoint_path),
                expected["checkpoint"],
                blocking=True,
            )
        expected_environment = expected.get("environment")
        if isinstance(expected_environment, dict):
            for name in ("python", "cuda", "pytorch"):
                expected_value = expected_environment.get(name)
                if expected_value is None:
                    continue
                actual_field = getattr(local.environment, name)
                actual = _field_value(actual_field) if actual_field is not None else None
                compare(
                    "ENVIRONMENT_MISMATCH",
                    f"environment.{name}",
                    actual,
                    expected_value,
                    blocking=False,
                )

        reference = (
            ExecutionObservationSnapshot.model_validate(reference_snapshot)
            if reference_snapshot is not None
            else None
        )
        if reference is not None:
            compare(
                "WORKING_TREE_DRIFT",
                "git.working_tree_clean",
                _field_value(local.working_tree_clean),
                _field_value(reference.local_attestation.working_tree_clean),
                # 训练通常会产生未跟踪输出；实际代码漂移由 commit/diff hash 负责阻断。
                blocking=False,
            )
            if expected.get("git_diff_hash") is None:
                compare(
                    "GIT_DIFF_DRIFT",
                    "git.diff_sha256",
                    _field_value(local.git_diff_sha256),
                    _field_value(reference.local_attestation.git_diff_sha256),
                    blocking=True,
                )
            for code, path, actual_field, reference_field, is_blocking in (
                (
                    "CHECKPOINT_HASH_DRIFT",
                    "checkpoint.sha256",
                    snapshot.checkpoint_sha256,
                    reference.checkpoint_sha256,
                    True,
                ),
                (
                    "DATA_FINGERPRINT_DRIFT",
                    "data.fingerprint",
                    snapshot.data_fingerprint,
                    reference.data_fingerprint,
                    True,
                ),
                (
                    "HARDWARE_FINGERPRINT_DRIFT",
                    "hardware.fingerprint",
                    snapshot.hardware_fingerprint,
                    reference.hardware_fingerprint,
                    False,
                ),
                (
                    "ENVIRONMENT_FINGERPRINT_DRIFT",
                    "environment.fingerprint",
                    snapshot.environment_fingerprint,
                    reference.environment_fingerprint,
                    False,
                ),
            ):
                expected_value = _field_value(reference_field) if reference_field else None
                actual_value = _field_value(actual_field) if actual_field else None
                compare(code, path, actual_value, expected_value, blocking=is_blocking)
            if not isinstance(expected_environment, dict):
                for name in ("python", "cuda", "pytorch"):
                    actual_field = getattr(local.environment, name)
                    reference_field = getattr(reference.local_attestation.environment, name)
                    compare(
                        "ENVIRONMENT_DRIFT",
                        f"environment.{name}",
                        _field_value(actual_field) if actual_field else None,
                        _field_value(reference_field) if reference_field else None,
                        blocking=False,
                    )

        for issue in collection_issues or []:
            critical = issue.component in CRITICAL_COLLECTION_COMPONENTS
            checks.append(
                ExecutionConformanceCheck(
                    code=issue.code,
                    field_path=f"collection.{issue.component.lower()}",
                    outcome="VIOLATED",
                    expected="采集成功",
                    actual=issue.message,
                    message=f"observer 无法采集 {issue.component}: {issue.message}",
                    blocking=critical,
                    evidence_type=EvidenceType.LOCAL_ATTESTED,
                    evidence_source="execution observer collection issue",
                )
            )

        blocking = any(item.blocking for item in checks)
        unverified = any(item.outcome == "VIOLATED" and not item.blocking for item in checks)
        if blocking:
            status = ExecutionConformanceStatus.CRITICAL_DEVIATION
        elif unverified:
            status = ExecutionConformanceStatus.NEEDS_EXPLANATION
        else:
            status = ExecutionConformanceStatus.CONSISTENT
        allowed = bool(
            stage == "EXECUTION_START"
            and not blocking
            and (not unverified or bool(deviation_explanation and deviation_explanation.strip()))
        )
        return ExecutionConformanceReport(
            stage=stage,
            status=status,
            expected_snapshot_hash=run.expected_snapshot_hash,
            observed_snapshot_hash=stable_execution_hash(snapshot.model_dump(mode="json")),
            checks=checks,
            deviation_explanation=deviation_explanation,
            allowed_to_start=allowed,
        )

    def _unavailable_snapshot_report(
        self,
        *,
        run: ExecutionRun,
        stage: Literal["EXECUTION_MID_RUN", "EXECUTION_FINAL"],
        collection_issues: list[ExecutionCollectionIssue],
        deviation_explanation: str | None,
    ) -> ExecutionConformanceReport:
        checks = [
            ExecutionConformanceCheck(
                code=item.code,
                field_path=f"collection.{item.component.lower()}",
                outcome="VIOLATED",
                expected="采集成功",
                actual=item.message,
                message=f"observer 无法采集 {item.component}: {item.message}",
                blocking=item.component in CRITICAL_COLLECTION_COMPONENTS,
                evidence_type=EvidenceType.LOCAL_ATTESTED,
                evidence_source="execution observer collection issue",
            )
            for item in collection_issues
        ]
        status = (
            ExecutionConformanceStatus.CRITICAL_DEVIATION
            if any(item.blocking for item in checks)
            else ExecutionConformanceStatus.NEEDS_EXPLANATION
        )
        return ExecutionConformanceReport(
            stage=stage,
            status=status,
            expected_snapshot_hash=run.expected_snapshot_hash,
            observed_snapshot_hash=stable_execution_hash(
                {"snapshot_unavailable": True, "issues": [item.model_dump() for item in checks]}
            ),
            checks=checks,
            deviation_explanation=deviation_explanation,
            allowed_to_start=False,
        )

    @staticmethod
    def _bind_observer(attempt: ExecutionAttempt, observer: ExecutionObserverInfo) -> None:
        if attempt.observer_session_id is None:
            attempt.observer_session_id = observer.session_id
            attempt.observer_tool = observer.tool
            attempt.observer_version = observer.version
            return
        if (
            attempt.observer_session_id != observer.session_id
            or attempt.observer_tool != observer.tool
            or attempt.observer_version != observer.version
        ):
            raise ConflictError("同一 Attempt 只能由原 observer session 继续写入")

    def _require_run_member(
        self,
        session: Session,
        *,
        project_id: UUID,
        run_id: UUID,
        identity: RequestIdentity,
        for_update: bool = False,
    ) -> ExecutionRun:
        self._projects.require_project_member(
            session,
            project_id=project_id,
            user_id=identity.user_id,
            team_id=identity.team_id,
        )
        run = self._executions.get_run(session, run_id, for_update=for_update)
        if run is None or run.project_id != project_id:
            raise ResourceNotFoundError("项目中不存在该 ExecutionRun")
        return run

    def _require_execution_identity(
        self,
        session: Session,
        *,
        attempt_id: UUID,
        identity: ExecutionIdentity,
    ) -> tuple[ExecutionRun, ExecutionAttempt]:
        if identity.attempt_id != attempt_id:
            raise AuthorizationError("执行凭据未绑定当前 Attempt")
        attempt = self._executions.get_attempt(session, attempt_id, for_update=True)
        run = (
            self._executions.get_run(session, identity.execution_run_id, for_update=True)
            if attempt
            else None
        )
        if (
            attempt is None
            or run is None
            or attempt.execution_run_id != run.id
            or run.project_id != identity.project_id
            or attempt.generation != identity.generation
            or run.current_generation != identity.generation
        ):
            raise AuthorizationError("执行凭据 generation 或追溯关系已经失效")
        return run, attempt

    def _new_credential(
        self,
        session: Session,
        *,
        run: ExecutionRun,
        attempt: ExecutionAttempt,
        identity: RequestIdentity,
        token_hash: str,
        token_prefix: str,
    ) -> ExecutionCredential:
        now = datetime.now(UTC)
        credential = ExecutionCredential(
            attempt_id=attempt.id,
            execution_run_id=run.id,
            project_id=run.project_id,
            team_id=run.team_id,
            issued_to_user_id=run.created_by,
            issued_by=identity.user_id,
            generation=attempt.generation,
            token_prefix=token_prefix,
            token_hash=token_hash,
            source_auth_method=identity.authentication_method,
            source_credential_id=identity.token_id,
            scopes=sorted(EXECUTION_WRITE_SCOPES),
            expires_at=now + timedelta(seconds=self._credential_idle_seconds),
            absolute_expires_at=now + timedelta(seconds=self._credential_absolute_seconds),
        )
        session.add(credential)
        session.flush()
        return credential

    def _validate_resume(
        self,
        session: Session,
        run: ExecutionRun,
        request: ExecutionAttemptCreateRequest,
    ) -> None:
        if request.resume_from_attempt_id is None:
            return
        source = self._executions.get_attempt(session, request.resume_from_attempt_id)
        if (
            source is None
            or source.execution_run_id != run.id
            or source.status not in {ExecutionAttemptStatus.FAILED, ExecutionAttemptStatus.LOST}
        ):
            raise ConflictError("恢复来源必须是同一 Run 中 FAILED 或 LOST 的 Attempt")

    def _run_view(self, session: Session, run: ExecutionRun) -> ExecutionRunView:
        manifest = session.get(RunManifest, run.run_manifest_id)
        if manifest is None or manifest.project_id != run.project_id:
            raise ConflictError("ExecutionRun 的 Manifest 追溯缺失")
        return ExecutionRunView(
            execution_run_id=run.id,
            project_id=run.project_id,
            run_manifest_id=run.run_manifest_id,
            manifest_hash=manifest.manifest_hash,
            created_by=run.created_by,
            status=run.status,
            expected_snapshot_hash=run.expected_snapshot_hash,
            current_generation=run.current_generation,
            attempts=[
                self._attempt_view(session, item)
                for item in self._executions.list_attempts(session, run.id)
            ],
            created_at=run.created_at,
            updated_at=run.updated_at,
        )

    def _attempt_view(self, session: Session, attempt: ExecutionAttempt) -> ExecutionAttemptView:
        stale = attempt.status is ExecutionAttemptStatus.RUNNING and self._is_stale(attempt)
        artifacts = (
            self._submissions.list_attempt_artifacts(session, attempt.id)
            if self._submissions is not None
            else []
        )
        submission = (
            self._submissions.get_execution_submission(session, attempt.id)
            if self._submissions is not None
            else None
        )
        return ExecutionAttemptView(
            attempt_id=attempt.id,
            execution_run_id=attempt.execution_run_id,
            attempt_number=attempt.attempt_number,
            generation=attempt.generation,
            status=attempt.status,
            effective_status=ExecutionAttemptStatus.LOST if stale else attempt.status,
            heartbeat_stale=stale,
            start_conformance_status=attempt.start_conformance_status,
            start_conformance_report=(
                ExecutionConformanceReport.model_validate(attempt.start_conformance_report)
                if attempt.start_conformance_report
                else None
            ),
            final_conformance_status=attempt.final_conformance_status,
            final_conformance_report=(
                ExecutionConformanceReport.model_validate(attempt.final_conformance_report)
                if attempt.final_conformance_report
                else None
            ),
            resume_from_attempt_id=attempt.resume_from_attempt_id,
            resume_checkpoint_sha256=attempt.resume_checkpoint_sha256,
            last_heartbeat_sequence=attempt.last_heartbeat_sequence,
            last_heartbeat_observed_at=attempt.last_heartbeat_observed_at,
            last_heartbeat_at=attempt.last_heartbeat_at,
            last_checkpoint_sequence=attempt.last_checkpoint_sequence,
            last_checkpoint_observed_at=attempt.last_checkpoint_observed_at,
            last_checkpoint_at=attempt.last_checkpoint_at,
            latest_checkpoint_conformance_status=attempt.latest_checkpoint_conformance_status,
            latest_checkpoint_conformance_report=(
                ExecutionConformanceReport.model_validate(
                    attempt.latest_checkpoint_conformance_report
                )
                if attempt.latest_checkpoint_conformance_report
                else None
            ),
            critical_deviation_detected=attempt.critical_deviation_detected,
            first_critical_deviation_at=attempt.first_critical_deviation_at,
            observer_session_id=attempt.observer_session_id,
            observer_tool=attempt.observer_tool,
            observer_version=attempt.observer_version,
            started_at=attempt.started_at,
            ended_at=attempt.ended_at,
            exit_code=attempt.exit_code,
            failure_reason=attempt.failure_reason,
            retry_planned=attempt.retry_planned,
            artifacts=[
                ExecutionArtifactView(
                    artifact_id=item.id,
                    filename=item.filename,
                    artifact_type=item.artifact_type,
                    mime_type=item.mime_type,
                    size_bytes=item.size_bytes,
                    sha256=item.sha256,
                    capture=item.capture_metadata,
                    cloud_hash_verified=item.cloud_hash_verified,
                    version_id=item.s3_version_id,
                    verified_at=item.verified_at,
                )
                for item in artifacts
            ],
            submission_id=submission.id if submission else None,
            created_at=attempt.created_at,
        )

    @staticmethod
    def _event_view(event: ExecutionEvent) -> ExecutionEventView:
        return ExecutionEventView(
            event_id=event.id,
            execution_run_id=event.execution_run_id,
            attempt_id=event.attempt_id,
            sequence=event.sequence,
            generation=event.generation,
            event_type=event.event_type,
            payload=event.payload,
            previous_event_hash=event.previous_event_hash,
            event_hash=event.event_hash,
            created_at=event.created_at,
        )

    def _is_stale(self, attempt: ExecutionAttempt) -> bool:
        if attempt.last_heartbeat_at is None:
            return False
        return _aware(attempt.last_heartbeat_at) + timedelta(
            seconds=self._heartbeat_stale_seconds
        ) <= datetime.now(UTC)

    def _event(
        self,
        session: Session,
        *,
        run: ExecutionRun,
        attempt: ExecutionAttempt | None,
        event_type: str,
        payload: dict[str, object],
        idempotency_key: UUID,
    ) -> None:
        if len(json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()) > (
            MAX_EXECUTION_EVENT_PAYLOAD_BYTES
        ):
            raise InputValidationError("执行事件 payload 不能超过 32 KiB")
        self._executions.append_event(
            session,
            run=run,
            attempt=attempt,
            event_type=event_type,
            payload=payload,
            idempotency_key=idempotency_key,
            request_hash=stable_execution_hash({"event_type": event_type, "payload": payload}),
        )

    @staticmethod
    def _credential_receipt(credential: ExecutionCredential) -> ExecutionCredentialReceipt:
        return ExecutionCredentialReceipt(
            credential_id=credential.id,
            credential_prefix=credential.token_prefix,
            expires_at=credential.expires_at,
            absolute_expires_at=credential.absolute_expires_at,
        )

    @staticmethod
    def _audit(
        session: Session,
        *,
        run: ExecutionRun,
        identity: RequestIdentity,
        action: str,
        target_type: str,
        target_id: UUID,
        after: dict[str, object],
    ) -> None:
        session.add(
            AuditLog(
                team_id=run.team_id,
                project_id=run.project_id,
                actor_type="USER",
                actor_id=identity.user_id,
                action=action,
                target_type=target_type,
                target_id=target_id,
                before_value=None,
                after_value={
                    **after,
                    "authentication_method": identity.authentication_method,
                    "credential_id": str(identity.token_id),
                },
            )
        )

    @staticmethod
    def _execution_audit(
        session: Session,
        *,
        run: ExecutionRun,
        identity: ExecutionIdentity,
        action: str,
        target_id: UUID,
        after: dict[str, object],
    ) -> None:
        session.add(
            AuditLog(
                team_id=run.team_id,
                project_id=run.project_id,
                actor_type="EXECUTION_CREDENTIAL",
                actor_id=identity.user_id,
                action=action,
                target_type="EXECUTION_ATTEMPT",
                target_id=target_id,
                before_value=None,
                after_value={
                    **after,
                    "credential_id": str(identity.credential_id),
                    "generation": identity.generation,
                },
            )
        )

    @staticmethod
    def _require_api_scope(identity: RequestIdentity, scope: str) -> None:
        if (
            identity.authentication_method not in {"API_TOKEN", "WEB_SESSION"}
            or scope not in identity.scopes
        ):
            raise AuthorizationError(f"当前身份缺少 {scope} scope")

    @staticmethod
    def _require_project_scope(
        identity: RequestIdentity, *, api_scope: str, mcp_scope: str
    ) -> None:
        required = (
            mcp_scope if identity.authentication_method in {"MCP_TOKEN", "MCP_OAUTH"} else api_scope
        )
        if required not in identity.scopes:
            raise AuthorizationError(f"当前身份缺少 {required} scope")

    @staticmethod
    def _require_read_scope(identity: RequestIdentity) -> None:
        acceptable = {"execution:read", "project:read"}
        if not acceptable.intersection(identity.scopes):
            raise AuthorizationError("当前身份缺少 execution:read 或 project:read scope")
