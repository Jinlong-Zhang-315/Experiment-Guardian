"""执行期 Artifact 固定版本上传与现有 Submission 草稿交接。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from experiment_guardian.application.errors import (
    AuthorizationError,
    ConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from experiment_guardian.application.identity import ExecutionIdentity, RequestIdentity
from experiment_guardian.application.ports import ArtifactStorage
from experiment_guardian.application.transactions import run_with_serialization_retry
from experiment_guardian.domain.contracts import MaterialProvenance, StoredObjectMetadata
from experiment_guardian.domain.enums import (
    ArtifactType,
    ArtifactVerificationIssueCode,
    ExecutionAttemptStatus,
    IdempotencyOperationStatus,
    MaterialOrigin,
    SubmissionStatus,
    SubmittedRunStatus,
    UploadVerificationResult,
)
from experiment_guardian.domain.execution import (
    ExecutionArtifactFinalizeRequest,
    ExecutionArtifactFinalizeResult,
    ExecutionArtifactInput,
    ExecutionArtifactIssue,
    ExecutionArtifactPrepareRequest,
    ExecutionArtifactPrepareResult,
    ExecutionArtifactUploadTarget,
    ExecutionArtifactView,
    ExecutionSubmissionPrepareRequest,
    ExecutionSubmissionPrepareResult,
    stable_execution_hash,
)
from experiment_guardian.domain.submission_analysis import (
    SubmissionDocumentError,
    parse_submitted_result,
)
from experiment_guardian.infrastructure.models import (
    Artifact,
    AuditLog,
    ExecutionAttempt,
    ExecutionRun,
    ExperimentSubmission,
    IdempotencyRecord,
    RunManifest,
)
from experiment_guardian.infrastructure.repositories import (
    SqlAlchemyExecutionRepository,
    SqlAlchemyGovernanceRepository,
    SqlAlchemyProjectRepository,
    SqlAlchemySubmissionRepository,
)

ARTIFACT_PREPARE_OPERATION = "execution.artifact.prepare"
ARTIFACT_FINALIZE_OPERATION = "execution.artifact.finalize"
SUBMISSION_HANDOFF_OPERATION = "execution.submission.prepare"
TERMINAL_ATTEMPT_STATUSES = frozenset(
    {
        ExecutionAttemptStatus.SUCCEEDED,
        ExecutionAttemptStatus.FAILED,
        ExecutionAttemptStatus.TERMINATED,
        ExecutionAttemptStatus.LOST,
    }
)
CAPTURE_ALLOWED_STATUSES = frozenset({ExecutionAttemptStatus.RUNNING, *TERMINAL_ATTEMPT_STATUSES})


class ExecutionArtifactService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        projects: SqlAlchemyProjectRepository,
        executions: SqlAlchemyExecutionRepository,
        submissions: SqlAlchemySubmissionRepository,
        governance: SqlAlchemyGovernanceRepository,
        storage: ArtifactStorage,
        upload_url_ttl_seconds: int,
    ) -> None:
        self._session_factory = session_factory
        self._projects = projects
        self._executions = executions
        self._submissions = submissions
        self._governance = governance
        self._storage = storage
        self._upload_url_ttl_seconds = upload_url_ttl_seconds

    def prepare(
        self,
        *,
        attempt_id: UUID,
        request: ExecutionArtifactPrepareRequest,
        identity: ExecutionIdentity,
        idempotency_key: UUID,
    ) -> ExecutionArtifactPrepareResult:
        request_hash = stable_execution_hash(request.model_dump(mode="json"))

        def persist() -> tuple[int, list[Artifact]]:
            with self._session_factory() as session, session.begin():
                run, attempt = self._require_execution_identity(
                    session, attempt_id=attempt_id, identity=identity
                )
                self._require_generation(attempt, request.generation)
                if "execution:artifact" not in identity.scopes:
                    raise AuthorizationError("执行凭据缺少 execution:artifact scope")
                if attempt.status not in CAPTURE_ALLOWED_STATUSES:
                    raise ConflictError("当前 Attempt 状态不允许上传执行材料")
                existing = self._governance.find_idempotency(
                    session,
                    actor_id=identity.user_id,
                    operation=ARTIFACT_PREPARE_OPERATION,
                    idempotency_key=idempotency_key,
                )
                if existing is not None:
                    if existing.request_hash != request_hash:
                        raise ConflictError("相同 Idempotency-Key 已用于不同的执行 Artifact 请求")
                    ids = (existing.response_snapshot or {}).get("artifact_ids")
                    if not isinstance(ids, list):
                        raise ConflictError("执行 Artifact 幂等记录不完整")
                    replay_artifacts: list[Artifact] = []
                    for artifact_id in ids:
                        artifact = session.get(Artifact, UUID(str(artifact_id)))
                        if artifact is None:
                            raise ConflictError("执行 Artifact 幂等记录与材料不一致")
                        replay_artifacts.append(artifact)
                    return attempt.generation, replay_artifacts

                current = self._submissions.list_attempt_artifacts(session, attempt.id)
                by_name = {item.filename.casefold(): item for item in current}
                artifacts: list[Artifact] = []
                for declared in request.files:
                    duplicate = by_name.get(declared.filename.casefold())
                    if duplicate is not None:
                        if not self._matches_declaration(duplicate, declared):
                            raise ConflictError(
                                f"Attempt 中的 filename {declared.filename!r} 已用于不同内容"
                            )
                        artifacts.append(duplicate)
                        continue
                    artifact_id = uuid4()
                    artifact = Artifact(
                        id=artifact_id,
                        submission_id=None,
                        execution_attempt_id=attempt.id,
                        experiment_id=None,
                        filename=declared.filename,
                        mime_type=declared.mime_type,
                        size_bytes=declared.size_bytes,
                        s3_key=(
                            f"projects/{run.project_id}/execution-runs/{run.id}/attempts/"
                            f"{attempt.id}/artifacts/{artifact_id}"
                        ),
                        sha256=declared.sha256.lower(),
                        artifact_type=declared.artifact_type,
                        material_origin=MaterialOrigin.CURRENT_RUN,
                        provenance=MaterialProvenance(
                            classification=MaterialOrigin.CURRENT_RUN,
                            source_reference=declared.capture.source_reference,
                        ).model_dump(mode="json"),
                        capture_metadata=declared.capture.model_dump(mode="json"),
                        cloud_hash_verified=False,
                    )
                    session.add(artifact)
                    by_name[artifact.filename.casefold()] = artifact
                    artifacts.append(artifact)
                session.flush()
                session.add(
                    IdempotencyRecord(
                        actor_id=identity.user_id,
                        operation=ARTIFACT_PREPARE_OPERATION,
                        idempotency_key=idempotency_key,
                        request_hash=request_hash,
                        response_snapshot={"artifact_ids": [str(item.id) for item in artifacts]},
                        operation_status=IdempotencyOperationStatus.COMPLETED,
                        expires_at=datetime.now(UTC) + timedelta(days=7),
                    )
                )
                self._execution_audit(
                    session,
                    run=run,
                    identity=identity,
                    action=ARTIFACT_PREPARE_OPERATION,
                    target_id=attempt.id,
                    after={"artifact_ids": [str(item.id) for item in artifacts]},
                )
                return attempt.generation, artifacts

        try:
            generation, artifacts = run_with_serialization_retry(persist)
        except IntegrityError as exc:
            raise ConflictError("执行 Artifact 声明与现有数据冲突") from exc
        return ExecutionArtifactPrepareResult(
            attempt_id=attempt_id,
            generation=generation,
            artifact_uploads=[
                self._upload_target(item) for item in artifacts if not item.cloud_hash_verified
            ],
        )

    def finalize(
        self,
        *,
        attempt_id: UUID,
        request: ExecutionArtifactFinalizeRequest,
        identity: ExecutionIdentity,
        idempotency_key: UUID,
    ) -> ExecutionArtifactFinalizeResult:
        request_hash = stable_execution_hash(request.model_dump(mode="json"))
        with self._session_factory() as session:
            run, attempt = self._require_execution_identity(
                session, attempt_id=attempt_id, identity=identity, for_update=False
            )
            self._require_generation(attempt, request.generation)
            if "execution:artifact" not in identity.scopes:
                raise AuthorizationError("执行凭据缺少 execution:artifact scope")
            artifacts = [session.get(Artifact, item) for item in request.artifact_ids]
            if any(item is None or item.execution_attempt_id != attempt.id for item in artifacts):
                raise ResourceNotFoundError("Attempt 中不存在指定 Artifact")
            targets = [item for item in artifacts if item is not None]
            existing = self._governance.find_idempotency(
                session,
                actor_id=identity.user_id,
                operation=ARTIFACT_FINALIZE_OPERATION,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                if existing.request_hash != request_hash:
                    raise ConflictError("相同 Idempotency-Key 已用于不同的 Artifact finalize")
                return ExecutionArtifactFinalizeResult.model_validate(existing.response_snapshot)

        metadata_by_id = {
            item.id: self._storage.inspect_object(object_key=item.s3_key) for item in targets
        }

        def persist_result() -> ExecutionArtifactFinalizeResult:
            with self._session_factory() as session, session.begin():
                run, attempt = self._require_execution_identity(
                    session, attempt_id=attempt_id, identity=identity
                )
                locked = [session.get(Artifact, item) for item in request.artifact_ids]
                if any(item is None or item.execution_attempt_id != attempt.id for item in locked):
                    raise ResourceNotFoundError("Attempt 中不存在指定 Artifact")
                artifacts = [item for item in locked if item is not None]
                issues: list[ExecutionArtifactIssue] = []
                verified: list[Artifact] = []
                for artifact in artifacts:
                    if artifact.cloud_hash_verified:
                        verified.append(artifact)
                        continue
                    metadata = metadata_by_id[artifact.id]
                    codes = self._metadata_issues(artifact, metadata)
                    if codes:
                        issues.extend(
                            ExecutionArtifactIssue(
                                artifact_id=artifact.id,
                                filename=artifact.filename,
                                code=code,
                                message=self._issue_message(code),
                            )
                            for code in codes
                        )
                        artifact.s3_key = (
                            f"projects/{run.project_id}/execution-runs/{run.id}/attempts/"
                            f"{attempt.id}/artifacts/{artifact.id}/uploads/{uuid4()}"
                        )
                        continue
                    assert metadata is not None and metadata.version_id is not None
                    artifact.cloud_hash_verified = True
                    artifact.verified_at = metadata.observed_at
                    artifact.s3_version_id = metadata.version_id.strip()
                    artifact.verification_evidence = {
                        "value": {
                            "content_length": metadata.content_length,
                            "content_type": metadata.content_type,
                            "checksum_sha256": metadata.checksum_sha256,
                            "version_id": artifact.s3_version_id,
                            "etag": metadata.etag,
                        },
                        "evidence_type": "CLOUD_VERIFIED",
                        "source": metadata.evidence_source,
                        "collected_at": metadata.observed_at.isoformat(),
                        "collection_tool": "experiment-guardian-server",
                    }
                    verified.append(artifact)
                    self._executions.append_event(
                        session,
                        run=run,
                        attempt=attempt,
                        event_type="artifact.verified",
                        payload={
                            "artifact_id": str(artifact.id),
                            "artifact_type": artifact.artifact_type.value,
                            "sha256": artifact.sha256,
                            "version_id": artifact.s3_version_id,
                        },
                        idempotency_key=uuid4(),
                        request_hash=stable_execution_hash(
                            {"artifact_id": str(artifact.id), "version_id": artifact.s3_version_id}
                        ),
                    )
                if issues:
                    result = ExecutionArtifactFinalizeResult(
                        attempt_id=attempt.id,
                        generation=attempt.generation,
                        verification_result=UploadVerificationResult.FAILED,
                        retryable=True,
                        artifacts=[self._artifact_view(item) for item in verified],
                        issues=issues,
                        reupload_targets=[
                            self._upload_target(item)
                            for item in artifacts
                            if not item.cloud_hash_verified
                        ],
                    )
                    operation_status = IdempotencyOperationStatus.FAILED
                else:
                    result = ExecutionArtifactFinalizeResult(
                        attempt_id=attempt.id,
                        generation=attempt.generation,
                        verification_result=UploadVerificationResult.PASS,
                        retryable=False,
                        artifacts=[self._artifact_view(item) for item in artifacts],
                    )
                    operation_status = IdempotencyOperationStatus.COMPLETED
                session.add(
                    IdempotencyRecord(
                        actor_id=identity.user_id,
                        operation=ARTIFACT_FINALIZE_OPERATION,
                        idempotency_key=idempotency_key,
                        request_hash=request_hash,
                        response_snapshot=result.model_dump(mode="json"),
                        operation_status=operation_status,
                        expires_at=datetime.now(UTC) + timedelta(days=7),
                    )
                )
                self._execution_audit(
                    session,
                    run=run,
                    identity=identity,
                    action=(
                        ARTIFACT_FINALIZE_OPERATION
                        if not issues
                        else "execution.artifact.verification_failed"
                    ),
                    target_id=attempt.id,
                    after=result.model_dump(mode="json"),
                )
                return result

        return run_with_serialization_retry(persist_result)

    def prepare_submission(
        self,
        *,
        project_id: UUID,
        run_id: UUID,
        request: ExecutionSubmissionPrepareRequest,
        identity: RequestIdentity,
        idempotency_key: UUID,
    ) -> ExecutionSubmissionPrepareResult:
        if "submission:create" not in identity.scopes:
            raise AuthorizationError("当前身份缺少 submission:create scope")
        if (
            identity.authentication_method in {"MCP_TOKEN", "MCP_OAUTH"}
            and identity.project_id != project_id
        ):
            raise AuthorizationError("MCP 身份未绑定当前项目")
        request_hash = stable_execution_hash(
            {
                "project_id": str(project_id),
                "run_id": str(run_id),
                **request.model_dump(mode="json"),
            }
        )

        def persist() -> ExecutionSubmissionPrepareResult:
            with self._session_factory() as session, session.begin():
                project = self._projects.require_project_member(
                    session,
                    project_id=project_id,
                    user_id=identity.user_id,
                    team_id=identity.team_id,
                )
                run = self._executions.get_run(session, run_id, for_update=True)
                attempt = self._executions.get_attempt(session, request.attempt_id, for_update=True)
                if (
                    run is None
                    or attempt is None
                    or run.project_id != project_id
                    or attempt.execution_run_id != run.id
                ):
                    raise ResourceNotFoundError("项目中不存在指定 ExecutionRun/Attempt")
                existing = self._submissions.get_execution_submission(session, attempt.id)
                if existing is not None:
                    if existing.request_hash != request_hash:
                        raise ConflictError("该 Attempt 已创建不同的 Submission 草稿")
                    return self._submission_result(
                        existing, len(self._submissions.list_artifacts(session, existing.id))
                    )
                if attempt.status not in TERMINAL_ATTEMPT_STATUSES:
                    raise ConflictError("只有终态 Attempt 可以准备 Submission")
                artifacts = self._submissions.list_attempt_artifacts(
                    session, attempt.id, for_update=True
                )
                if not artifacts or any(
                    not item.cloud_hash_verified or not item.s3_version_id for item in artifacts
                ):
                    raise ConflictError("Attempt 的执行 Artifact 尚未全部固定版本")
                by_type: dict[ArtifactType, list[Artifact]] = {}
                for artifact in artifacts:
                    by_type.setdefault(artifact.artifact_type, []).append(artifact)
                if (
                    len(by_type.get(ArtifactType.CONFIG, [])) != 1
                    or len(by_type.get(ArtifactType.RESULT, [])) != 1
                ):
                    raise ConflictError("执行 Submission 必须恰好包含一个 CONFIG 和一个 RESULT")
                result_artifact = by_type[ArtifactType.RESULT][0]
                payload = self._storage.read_object_version(
                    object_key=result_artifact.s3_key,
                    version_id=result_artifact.s3_version_id or "",
                    max_bytes=1024 * 1024,
                )
                if payload is None:
                    raise ConflictError("RESULT 的固定对象版本不存在")
                try:
                    result_document = parse_submitted_result(payload)
                except SubmissionDocumentError as exc:
                    raise ConflictError(str(exc)) from exc
                expected_status = (
                    SubmittedRunStatus.COMPLETED
                    if attempt.status is ExecutionAttemptStatus.SUCCEEDED
                    else SubmittedRunStatus.FAILED
                )
                if result_document.status is not expected_status:
                    raise ConflictError("RESULT 状态与 Attempt 终态不一致")
                manifest = session.get(RunManifest, run.run_manifest_id)
                if manifest is None or manifest.project_id != project_id:
                    raise ConflictError("ExecutionRun 的 Manifest 追溯缺失")
                submission = ExperimentSubmission(
                    project_id=project_id,
                    run_manifest_id=manifest.id,
                    execution_run_id=run.id,
                    execution_attempt_id=attempt.id,
                    submitted_by=identity.user_id,
                    source_agent=request.source_agent,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    manifest_hash=manifest.manifest_hash,
                    declared_experiment_status=result_document.status,
                    declared_metrics=result_document.metrics,
                    evidence_snapshot=self._execution_evidence(
                        run=run,
                        attempt=attempt,
                        manifest=manifest,
                        artifacts=artifacts,
                        source_agent=request.source_agent,
                        metrics=result_document.metrics,
                    ),
                    status=SubmissionStatus.RECEIVED,
                )
                session.add(submission)
                session.flush()
                for artifact in artifacts:
                    artifact.submission_id = submission.id
                session.add(
                    IdempotencyRecord(
                        actor_id=identity.user_id,
                        operation=SUBMISSION_HANDOFF_OPERATION,
                        idempotency_key=idempotency_key,
                        request_hash=request_hash,
                        response_snapshot={"submission_id": str(submission.id)},
                        operation_status=IdempotencyOperationStatus.COMPLETED,
                        expires_at=datetime.now(UTC) + timedelta(days=7),
                    )
                )
                session.add(
                    AuditLog(
                        team_id=project.team_id,
                        project_id=project_id,
                        actor_type="USER",
                        actor_id=identity.user_id,
                        action=SUBMISSION_HANDOFF_OPERATION,
                        target_type="EXPERIMENT_SUBMISSION",
                        target_id=submission.id,
                        before_value=None,
                        after_value={
                            "execution_run_id": str(run.id),
                            "execution_attempt_id": str(attempt.id),
                            "artifact_ids": [str(item.id) for item in artifacts],
                            "authentication_method": identity.authentication_method,
                            "credential_id": str(identity.token_id),
                        },
                    )
                )
                self._executions.append_event(
                    session,
                    run=run,
                    attempt=attempt,
                    event_type="execution.submission.prepared",
                    payload={"submission_id": str(submission.id)},
                    idempotency_key=idempotency_key,
                    request_hash=stable_execution_hash({"submission_id": str(submission.id)}),
                )
                return self._submission_result(submission, len(artifacts))

        try:
            return run_with_serialization_retry(persist)
        except IntegrityError as exc:
            raise ConflictError("执行 Submission 与现有数据冲突") from exc

    def list_attempt_artifacts(
        self, session: Session, attempt_id: UUID
    ) -> list[ExecutionArtifactView]:
        return [
            self._artifact_view(item)
            for item in self._submissions.list_attempt_artifacts(session, attempt_id)
        ]

    def attempt_submission_id(self, session: Session, attempt_id: UUID) -> UUID | None:
        submission = self._submissions.get_execution_submission(session, attempt_id)
        return submission.id if submission else None

    def _upload_target(self, artifact: Artifact) -> ExecutionArtifactUploadTarget:
        try:
            signed = self._storage.create_upload_url(
                object_key=artifact.s3_key,
                content_type=artifact.mime_type,
                content_length=artifact.size_bytes,
                sha256=artifact.sha256,
                expires_in=self._upload_url_ttl_seconds,
            )
        except ServiceUnavailableError:
            raise
        except Exception as exc:
            raise ServiceUnavailableError("S3 预签名服务暂时不可用") from exc
        return ExecutionArtifactUploadTarget(
            artifact_id=artifact.id,
            filename=artifact.filename,
            artifact_type=artifact.artifact_type,
            size_bytes=artifact.size_bytes,
            sha256=artifact.sha256,
            provenance=MaterialProvenance.model_validate(artifact.provenance),
            capture=artifact.capture_metadata,
            upload_url=signed.upload_url,
            required_headers=signed.required_headers,
            expires_at=datetime.now(UTC) + timedelta(seconds=self._upload_url_ttl_seconds),
        )

    @staticmethod
    def _artifact_view(artifact: Artifact) -> ExecutionArtifactView:
        return ExecutionArtifactView(
            artifact_id=artifact.id,
            filename=artifact.filename,
            artifact_type=artifact.artifact_type,
            mime_type=artifact.mime_type,
            size_bytes=artifact.size_bytes,
            sha256=artifact.sha256,
            capture=artifact.capture_metadata,
            cloud_hash_verified=artifact.cloud_hash_verified,
            version_id=artifact.s3_version_id,
            verified_at=artifact.verified_at,
        )

    @staticmethod
    def _matches_declaration(artifact: Artifact, declared: ExecutionArtifactInput) -> bool:
        return (
            artifact.artifact_type is declared.artifact_type
            and artifact.mime_type == declared.mime_type
            and artifact.size_bytes == declared.size_bytes
            and artifact.sha256 == declared.sha256.lower()
            and artifact.capture_metadata == declared.capture.model_dump(mode="json")
        )

    @staticmethod
    def _metadata_issues(
        artifact: Artifact, metadata: StoredObjectMetadata | None
    ) -> list[ArtifactVerificationIssueCode]:
        if metadata is None:
            return [ArtifactVerificationIssueCode.OBJECT_MISSING]
        issues: list[ArtifactVerificationIssueCode] = []
        if metadata.content_length != artifact.size_bytes:
            issues.append(ArtifactVerificationIssueCode.CONTENT_LENGTH_MISMATCH)
        if metadata.content_type != artifact.mime_type:
            issues.append(ArtifactVerificationIssueCode.CONTENT_TYPE_MISMATCH)
        if metadata.checksum_sha256 is None:
            issues.append(ArtifactVerificationIssueCode.CHECKSUM_SHA256_MISSING)
        elif metadata.checksum_sha256 != artifact.sha256:
            issues.append(ArtifactVerificationIssueCode.CHECKSUM_SHA256_MISMATCH)
        version = metadata.version_id
        if version is None or not version.strip() or version.strip().casefold() == "null":
            issues.append(ArtifactVerificationIssueCode.S3_VERSION_ID_MISSING)
        return issues

    @staticmethod
    def _issue_message(code: ArtifactVerificationIssueCode) -> str:
        return {
            ArtifactVerificationIssueCode.OBJECT_MISSING: "对象不存在",
            ArtifactVerificationIssueCode.CONTENT_LENGTH_MISMATCH: "对象大小不一致",
            ArtifactVerificationIssueCode.CONTENT_TYPE_MISMATCH: "Content-Type 不一致",
            ArtifactVerificationIssueCode.CHECKSUM_SHA256_MISSING: "对象缺少 SHA-256 checksum",
            ArtifactVerificationIssueCode.CHECKSUM_SHA256_MISMATCH: "对象 SHA-256 不一致",
            ArtifactVerificationIssueCode.S3_VERSION_ID_MISSING: "对象缺少真实 VersionId",
        }[code]

    @staticmethod
    def _require_generation(attempt: ExecutionAttempt, generation: int) -> None:
        if generation != attempt.generation:
            raise ConflictError("Artifact generation 与当前 Attempt 不一致")

    def _require_execution_identity(
        self,
        session: Session,
        *,
        attempt_id: UUID,
        identity: ExecutionIdentity,
        for_update: bool = True,
    ) -> tuple[ExecutionRun, ExecutionAttempt]:
        if identity.attempt_id != attempt_id:
            raise AuthorizationError("执行凭据未绑定当前 Attempt")
        attempt = self._executions.get_attempt(session, attempt_id, for_update=for_update)
        run = self._executions.get_run(session, identity.execution_run_id, for_update=for_update)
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
    def _execution_evidence(
        *,
        run: ExecutionRun,
        attempt: ExecutionAttempt,
        manifest: RunManifest,
        artifacts: list[Artifact],
        source_agent: str,
        metrics: dict[str, float],
    ) -> dict[str, object]:
        now = datetime.now(UTC).isoformat()
        local = (attempt.final_snapshot or {}).get("local_attestation") or {}
        final_evidence: dict[str, Any] = {
            "git_commit": local.get("git_commit"),
            "run_command": local.get("run_command"),
            "config_sha256": local.get("config_sha256"),
            "checkpoint": local.get("checkpoint_path"),
            "baseline_reference": None,
            "environment": None,
            "invariant_attestations": [],
            "deviation_explanation": attempt.deviation_explanation,
        }
        return {
            "experiment_status": {
                "value": (
                    "COMPLETED" if attempt.status is ExecutionAttemptStatus.SUCCEEDED else "FAILED"
                ),
                "evidence_type": "CLOUD_VERIFIED",
                "source": "execution_attempts.status",
                "collected_at": now,
                "collection_tool": "experiment-guardian-server",
            },
            "metrics_summary": {
                "value": metrics,
                "evidence_type": "CLOUD_VERIFIED",
                "source": "fixed-version RESULT artifact",
                "collected_at": now,
                "collection_tool": "experiment-guardian-server",
            },
            "files": [
                {
                    "filename": item.filename,
                    "artifact_type": item.artifact_type.value,
                    "declared_sha256": item.sha256,
                    "declared_size_bytes": item.size_bytes,
                    "version_id": item.s3_version_id,
                    "provenance": item.provenance,
                    "evidence_type": "CLOUD_VERIFIED",
                    "source": "execution artifact verification",
                    "collected_at": now,
                    "collection_tool": "experiment-guardian-server",
                }
                for item in artifacts
            ],
            "run_manifest": {
                "value": {"id": str(manifest.id), "hash": manifest.manifest_hash},
                "evidence_type": "CLOUD_VERIFIED",
                "source": "run_manifests",
                "collected_at": now,
                "collection_tool": "experiment-guardian-server",
            },
            "final_run_evidence": final_evidence,
            "execution": {
                "mode": "LIVE_OBSERVED",
                "run_id": str(run.id),
                "attempt_id": str(attempt.id),
                "generation": attempt.generation,
                "attempt_status": attempt.status.value,
                "final_snapshot_hash": attempt.final_snapshot_hash,
                "final_conformance_status": (
                    attempt.final_conformance_status.value
                    if attempt.final_conformance_status
                    else None
                ),
                "critical_deviation_detected": attempt.critical_deviation_detected,
                "source_agent": source_agent,
            },
        }

    @staticmethod
    def _submission_result(
        submission: ExperimentSubmission, artifact_count: int
    ) -> ExecutionSubmissionPrepareResult:
        assert submission.execution_run_id is not None
        assert submission.execution_attempt_id is not None
        return ExecutionSubmissionPrepareResult(
            submission_id=submission.id,
            project_id=submission.project_id,
            execution_run_id=submission.execution_run_id,
            execution_attempt_id=submission.execution_attempt_id,
            run_manifest_id=submission.run_manifest_id,
            experiment_status=submission.declared_experiment_status,
            metrics_summary={
                str(name): float(value) for name, value in submission.declared_metrics.items()
            },
            artifact_count=artifact_count,
            created_at=submission.created_at,
        )
