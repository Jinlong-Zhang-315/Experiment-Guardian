"""实际执行阶段的严格契约和确定性状态转换。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, model_validator

from experiment_guardian.domain.contracts import (
    MAX_ARTIFACT_BYTES,
    MAX_CONFIGURATION_BYTES,
    MAX_SUBMISSION_BYTES,
    SHA256_PATTERN,
    ConfigurationDocument,
    ContractModel,
    FieldEvidence,
    LocalAttestation,
    MaterialProvenance,
)
from experiment_guardian.domain.enums import (
    ArtifactType,
    ArtifactVerificationIssueCode,
    EvidenceApplicability,
    EvidenceType,
    ExecutionAttemptStatus,
    ExecutionConformanceStatus,
    ExecutionFinishStatus,
    ExecutionRunStatus,
    MaterialOrigin,
    SubmissionStatus,
    SubmittedRunStatus,
    UploadVerificationResult,
)

MAX_EXECUTION_ARGV_ITEMS = 256
MAX_EXECUTION_ARG_LENGTH = 4096
MAX_EXECUTION_EVENT_PAYLOAD_BYTES = 32 * 1024
MAX_EXECUTION_ARTIFACTS = 32
LOG_CHUNK_BYTES = 8 * 1024 * 1024
EXECUTION_TOKEN_PREFIX = "egx_"


def stable_execution_hash(value: Any) -> str:
    """生成执行快照和事件链使用的稳定 SHA-256。"""

    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class ExecutionObservationSnapshot(ContractModel):
    """一次启动或结束时由本地 observer 采集的实际执行条件。"""

    schema_version: Literal[1] = 1
    configuration: ConfigurationDocument
    local_attestation: LocalAttestation
    argv: FieldEvidence
    dataset: FieldEvidence
    protocol: FieldEvidence
    checkpoint_sha256: FieldEvidence | None = None
    data_fingerprint: FieldEvidence | None = None
    environment_fingerprint: FieldEvidence | None = None
    hardware_fingerprint: FieldEvidence | None = None

    @model_validator(mode="after")
    def validate_execution_evidence(self) -> ExecutionObservationSnapshot:
        evidence = [
            self.argv,
            self.dataset,
            self.protocol,
            self.checkpoint_sha256,
            self.data_fingerprint,
            self.environment_fingerprint,
            self.hardware_fingerprint,
        ]
        if any(
            item is not None and item.evidence_type is not EvidenceType.LOCAL_ATTESTED
            for item in evidence
        ):
            raise ValueError("执行快照字段必须标记为 LOCAL_ATTESTED")
        for name, item in {
            "argv": self.argv,
            "dataset": self.dataset,
            "protocol": self.protocol,
        }.items():
            if item.applicability is not EvidenceApplicability.APPLICABLE:
                raise ValueError(f"执行核心字段 {name} 不能标记为 NOT_APPLICABLE")
        argv = self.argv.value
        if (
            not isinstance(argv, list)
            or not argv
            or len(argv) > MAX_EXECUTION_ARGV_ITEMS
            or any(
                not isinstance(item, str) or not item or len(item) > MAX_EXECUTION_ARG_LENGTH
                for item in argv
            )
        ):
            raise ValueError("argv 必须是 1 到 256 个非空字符串组成的列表")
        for name, item, maximum in (
            ("dataset", self.dataset, 200),
            ("protocol", self.protocol, 200),
        ):
            if (
                not isinstance(item.value, str)
                or not item.value.strip()
                or len(item.value) > maximum
            ):
                raise ValueError(f"{name} 必须是非空字符串")
        if self.checkpoint_sha256 is not None and (
            self.checkpoint_sha256.applicability is EvidenceApplicability.APPLICABLE
        ):
            value = self.checkpoint_sha256.value
            if not isinstance(value, str) or len(value) != 64:
                raise ValueError("checkpoint_sha256 必须是 SHA-256")
            try:
                int(value, 16)
            except ValueError as exc:
                raise ValueError("checkpoint_sha256 必须是 SHA-256") from exc
        return self


class ExecutionConformanceCheck(ContractModel):
    code: str = Field(min_length=1, max_length=100)
    field_path: str = Field(min_length=1, max_length=500)
    outcome: Literal["MATCH", "NON_CRITICAL_CHANGE", "UNVERIFIED", "VIOLATED"]
    expected: Any = None
    actual: Any = None
    message: str = Field(min_length=1, max_length=2000)
    blocking: bool = False
    evidence_type: EvidenceType
    evidence_source: str = Field(min_length=1, max_length=500)


class ExecutionConformanceReport(ContractModel):
    schema_version: Literal[1] = 1
    stage: Literal["EXECUTION_START", "EXECUTION_MID_RUN", "EXECUTION_FINAL"]
    status: ExecutionConformanceStatus
    expected_snapshot_hash: str = Field(pattern=SHA256_PATTERN)
    observed_snapshot_hash: str = Field(pattern=SHA256_PATTERN)
    checks: list[ExecutionConformanceCheck]
    deviation_explanation: str | None = Field(default=None, max_length=4000)
    allowed_to_start: bool

    @model_validator(mode="after")
    def validate_start_permission(self) -> ExecutionConformanceReport:
        if self.status is ExecutionConformanceStatus.CRITICAL_DEVIATION and self.allowed_to_start:
            raise ValueError("关键偏离不能允许启动")
        if self.stage == "EXECUTION_FINAL" and self.allowed_to_start:
            raise ValueError("最终核对不使用 allowed_to_start")
        return self


class ExecutionRunCreateRequest(ContractModel):
    run_manifest_id: UUID


class ExecutionAttemptCreateRequest(ContractModel):
    credential_sha256: str = Field(pattern=SHA256_PATTERN)
    credential_prefix: str = Field(
        min_length=len(EXECUTION_TOKEN_PREFIX), max_length=16, pattern=r"^egx_[A-Za-z0-9_-]*$"
    )
    resume_from_attempt_id: UUID | None = None
    resume_checkpoint_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)
    retry_reason: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def validate_resume_pair(self) -> ExecutionAttemptCreateRequest:
        if (self.resume_from_attempt_id is None) != (self.resume_checkpoint_sha256 is None):
            raise ValueError("checkpoint 恢复必须同时提供来源 Attempt 和 checkpoint SHA-256")
        return self


class ExecutionAttemptStartRequest(ContractModel):
    generation: int = Field(ge=1)
    snapshot: ExecutionObservationSnapshot
    deviation_explanation: str | None = Field(default=None, max_length=4000)


class ExecutionHeartbeatRequest(ContractModel):
    generation: int = Field(ge=1)
    sequence: int = Field(ge=1)
    observed_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_heartbeat(self) -> ExecutionHeartbeatRequest:
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at 必须包含时区")
        encoded = json.dumps(self.payload, allow_nan=False, separators=(",", ":")).encode()
        if len(encoded) > MAX_EXECUTION_EVENT_PAYLOAD_BYTES:
            raise ValueError("heartbeat payload 不能超过 32 KiB")
        return self


class ExecutionObserverInfo(ContractModel):
    """本地 observer 的可审计身份，不包含主机名、Token 或硬件序列号。"""

    session_id: UUID
    tool: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=50)


class ExecutionCollectionIssue(ContractModel):
    """observer 无法完成某类采集时的结构化事实。"""

    component: Literal["CONFIG", "CODE", "DATA", "ENVIRONMENT", "HARDWARE", "COMMAND"]
    code: str = Field(min_length=1, max_length=100)
    message: str = Field(min_length=1, max_length=1000)


class ExecutionCheckpointRequest(ContractModel):
    generation: int = Field(ge=1)
    sequence: int = Field(ge=1)
    observed_at: datetime
    snapshot: ExecutionObservationSnapshot | None = None
    observer: ExecutionObserverInfo
    collection_issues: list[ExecutionCollectionIssue] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_checkpoint(self) -> ExecutionCheckpointRequest:
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at 必须包含时区")
        if self.snapshot is None and not self.collection_issues:
            raise ValueError("checkpoint 必须提供快照或结构化采集错误")
        return self


class ExecutionAttemptFinishRequest(ContractModel):
    generation: int = Field(ge=1)
    status: ExecutionFinishStatus
    final_snapshot: ExecutionObservationSnapshot | None = None
    exit_code: int | None = Field(default=None, ge=-255, le=255)
    failure_reason: str | None = Field(default=None, max_length=5000)
    retry_planned: bool = False
    observer: ExecutionObserverInfo | None = None
    collection_issues: list[ExecutionCollectionIssue] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_finish(self) -> ExecutionAttemptFinishRequest:
        if self.final_snapshot is None and not self.collection_issues:
            raise ValueError("结束 Attempt 必须提供最终快照或结构化采集错误")
        if self.status is ExecutionFinishStatus.SUCCEEDED:
            if (
                self.exit_code not in {None, 0}
                or self.failure_reason is not None
                or self.retry_planned
            ):
                raise ValueError("SUCCEEDED 只能使用退出码 0，且不能声明失败或重试")
        elif self.status is ExecutionFinishStatus.FAILED:
            if not self.failure_reason:
                raise ValueError("FAILED 必须说明失败原因")
        elif self.retry_planned:
            raise ValueError("TERMINATED 不能声明自动重试")
        return self


class ExecutionCredentialRotateRequest(ContractModel):
    credential_sha256: str = Field(pattern=SHA256_PATTERN)
    credential_prefix: str = Field(
        min_length=len(EXECUTION_TOKEN_PREFIX), max_length=16, pattern=r"^egx_[A-Za-z0-9_-]*$"
    )


class ExecutionCredentialReceipt(ContractModel):
    credential_id: UUID
    credential_prefix: str
    expires_at: datetime
    absolute_expires_at: datetime


class ExecutionCaptureMetadata(ContractModel):
    """不包含本机绝对路径的执行材料采集位置。"""

    capture_kind: Literal["CONFIG", "RESULT", "LOG_CHUNK", "METRIC_SERIES"]
    source_reference: str = Field(min_length=1, max_length=500)
    observed_at: datetime
    observer: ExecutionObserverInfo
    chunk_index: int | None = Field(default=None, ge=0)
    byte_start: int | None = Field(default=None, ge=0)
    byte_end: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_capture(self) -> ExecutionCaptureMetadata:
        source = self.source_reference.replace("\\", "/")
        if source.startswith("/") or any(part in {"", ".", ".."} for part in source.split("/")):
            raise ValueError("source_reference 必须是安全的相对路径")
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("Artifact observed_at 必须包含时区")
        chunk_values = (self.chunk_index, self.byte_start, self.byte_end)
        if self.capture_kind == "LOG_CHUNK":
            if any(value is None for value in chunk_values):
                raise ValueError("LOG_CHUNK 必须提供 chunk_index 和字节范围")
            assert self.byte_start is not None and self.byte_end is not None
            if (
                self.byte_end <= self.byte_start
                or self.byte_end - self.byte_start > LOG_CHUNK_BYTES
            ):
                raise ValueError("日志分块范围无效或超过 8 MiB")
        elif any(value is not None for value in chunk_values):
            raise ValueError("只有 LOG_CHUNK 可以提供分块字段")
        return self


class ExecutionArtifactInput(ContractModel):
    filename: str = Field(min_length=1, max_length=255)
    artifact_type: ArtifactType
    mime_type: str = Field(min_length=1, max_length=100)
    size_bytes: int = Field(strict=True, ge=1, le=MAX_ARTIFACT_BYTES)
    sha256: str = Field(pattern=SHA256_PATTERN)
    capture: ExecutionCaptureMetadata

    @model_validator(mode="after")
    def validate_file(self) -> ExecutionArtifactInput:
        if self.artifact_type not in {
            ArtifactType.CONFIG,
            ArtifactType.RESULT,
            ArtifactType.LOG,
            ArtifactType.METRIC_SERIES,
        }:
            raise ValueError("执行期只允许 CONFIG、RESULT、LOG 和 METRIC_SERIES")
        if self.filename in {".", ".."} or "/" in self.filename or "\\" in self.filename:
            raise ValueError("filename 必须是普通文件名")
        expected_kind = {
            ArtifactType.CONFIG: "CONFIG",
            ArtifactType.RESULT: "RESULT",
            ArtifactType.LOG: "LOG_CHUNK",
            ArtifactType.METRIC_SERIES: "METRIC_SERIES",
        }[self.artifact_type]
        if self.capture.capture_kind != expected_kind:
            raise ValueError("artifact_type 与 capture_kind 不一致")
        if self.artifact_type in {ArtifactType.CONFIG, ArtifactType.RESULT} and (
            self.size_bytes > MAX_CONFIGURATION_BYTES
        ):
            raise ValueError("CONFIG 和 RESULT 不能超过 1 MiB")
        suffix = self.filename.lower()
        allowed = {
            ArtifactType.CONFIG: (
                (".yaml", ".yml", ".json"),
                {"application/yaml", "application/x-yaml", "text/yaml", "application/json"},
            ),
            ArtifactType.RESULT: ((".json",), {"application/json"}),
            ArtifactType.LOG: ((".txt",), {"text/plain"}),
            ArtifactType.METRIC_SERIES: ((".jsonl", ".csv"), {"application/x-ndjson", "text/csv"}),
        }
        suffixes, mime_types = allowed[self.artifact_type]
        if not suffix.endswith(suffixes) or self.mime_type not in mime_types:
            raise ValueError("执行 Artifact 的扩展名、类型和 Content-Type 不一致")
        return self


class ExecutionArtifactPrepareRequest(ContractModel):
    generation: int = Field(ge=1)
    files: list[ExecutionArtifactInput] = Field(min_length=1, max_length=MAX_EXECUTION_ARTIFACTS)

    @model_validator(mode="after")
    def validate_batch(self) -> ExecutionArtifactPrepareRequest:
        names = [item.filename.casefold() for item in self.files]
        if len(names) != len(set(names)):
            raise ValueError("同一批执行 Artifact 的 filename 不能重复")
        if sum(item.size_bytes for item in self.files) > MAX_SUBMISSION_BYTES:
            raise ValueError("单批执行 Artifact 不能超过 100 MiB")
        return self


class ExecutionArtifactUploadTarget(ContractModel):
    artifact_id: UUID
    filename: str
    artifact_type: ArtifactType
    size_bytes: int
    sha256: str = Field(pattern=SHA256_PATTERN)
    provenance: MaterialProvenance
    capture: ExecutionCaptureMetadata
    upload_url: str
    required_headers: dict[str, str]
    expires_at: datetime


class ExecutionArtifactPrepareResult(ContractModel):
    attempt_id: UUID
    generation: int
    artifact_uploads: list[ExecutionArtifactUploadTarget]


class ExecutionArtifactFinalizeRequest(ContractModel):
    generation: int = Field(ge=1)
    artifact_ids: list[UUID] = Field(min_length=1, max_length=MAX_EXECUTION_ARTIFACTS)

    @model_validator(mode="after")
    def unique_ids(self) -> ExecutionArtifactFinalizeRequest:
        if len(self.artifact_ids) != len(set(self.artifact_ids)):
            raise ValueError("artifact_ids 不能重复")
        return self


class ExecutionArtifactIssue(ContractModel):
    artifact_id: UUID
    filename: str
    code: ArtifactVerificationIssueCode
    message: str


class ExecutionArtifactView(ContractModel):
    artifact_id: UUID
    filename: str
    artifact_type: ArtifactType
    mime_type: str
    size_bytes: int
    sha256: str = Field(pattern=SHA256_PATTERN)
    material_origin: Literal[MaterialOrigin.CURRENT_RUN] = MaterialOrigin.CURRENT_RUN
    capture: ExecutionCaptureMetadata
    cloud_hash_verified: bool
    version_id: str | None = None
    verified_at: datetime | None = None


class ExecutionArtifactFinalizeResult(ContractModel):
    attempt_id: UUID
    generation: int
    verification_result: UploadVerificationResult
    retryable: bool
    artifacts: list[ExecutionArtifactView] = Field(default_factory=list)
    issues: list[ExecutionArtifactIssue] = Field(default_factory=list)
    reupload_targets: list[ExecutionArtifactUploadTarget] = Field(default_factory=list)


class ExecutionSubmissionPrepareRequest(ContractModel):
    attempt_id: UUID
    source_agent: str = Field(min_length=1, max_length=300)


class ExecutionSubmissionPrepareResult(ContractModel):
    submission_id: UUID
    project_id: UUID
    execution_run_id: UUID
    execution_attempt_id: UUID
    run_manifest_id: UUID
    status: Literal[SubmissionStatus.RECEIVED] = SubmissionStatus.RECEIVED
    experiment_status: SubmittedRunStatus
    metrics_summary: dict[str, float]
    artifact_count: int = Field(ge=2)
    execution_evidence_mode: Literal["LIVE_OBSERVED"] = "LIVE_OBSERVED"
    created_at: datetime


class ExecutionAttemptView(ContractModel):
    attempt_id: UUID
    execution_run_id: UUID
    attempt_number: int = Field(ge=1)
    generation: int = Field(ge=1)
    status: ExecutionAttemptStatus
    effective_status: ExecutionAttemptStatus
    heartbeat_stale: bool
    start_conformance_status: ExecutionConformanceStatus | None = None
    start_conformance_report: ExecutionConformanceReport | None = None
    final_conformance_status: ExecutionConformanceStatus | None = None
    final_conformance_report: ExecutionConformanceReport | None = None
    resume_from_attempt_id: UUID | None = None
    resume_checkpoint_sha256: str | None = None
    last_heartbeat_sequence: int = Field(default=0, ge=0)
    last_heartbeat_observed_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    last_checkpoint_sequence: int = Field(default=0, ge=0)
    last_checkpoint_observed_at: datetime | None = None
    last_checkpoint_at: datetime | None = None
    latest_checkpoint_conformance_status: ExecutionConformanceStatus | None = None
    latest_checkpoint_conformance_report: ExecutionConformanceReport | None = None
    critical_deviation_detected: bool = False
    first_critical_deviation_at: datetime | None = None
    observer_session_id: UUID | None = None
    observer_tool: str | None = None
    observer_version: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    exit_code: int | None = None
    failure_reason: str | None = None
    retry_planned: bool = False
    artifacts: list[ExecutionArtifactView] = Field(default_factory=list)
    submission_id: UUID | None = None
    created_at: datetime


class ExecutionRunView(ContractModel):
    execution_run_id: UUID
    project_id: UUID
    run_manifest_id: UUID
    manifest_hash: str = Field(pattern=SHA256_PATTERN)
    created_by: UUID
    status: ExecutionRunStatus
    expected_snapshot_hash: str = Field(pattern=SHA256_PATTERN)
    current_generation: int = Field(ge=0)
    attempts: list[ExecutionAttemptView] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ExecutionRunPage(ContractModel):
    items: list[ExecutionRunView]
    next_cursor: str | None = None


class ExecutionEventView(ContractModel):
    event_id: UUID
    execution_run_id: UUID
    attempt_id: UUID | None = None
    sequence: int = Field(ge=1)
    generation: int = Field(ge=0)
    event_type: str
    payload: dict[str, Any]
    previous_event_hash: str | None = Field(default=None, pattern=SHA256_PATTERN)
    event_hash: str = Field(pattern=SHA256_PATTERN)
    created_at: datetime


class ExecutionRunDetail(ExecutionRunView):
    expected_snapshot: dict[str, Any]
    events: list[ExecutionEventView] = Field(default_factory=list)


class ExecutionHeartbeatReceipt(ContractModel):
    attempt_id: UUID
    generation: int
    sequence: int
    received_at: datetime
    expires_at: datetime
    replayed: bool = False


class ExecutionCheckpointReceipt(ContractModel):
    attempt_id: UUID
    generation: int
    sequence: int
    event_sequence: int = Field(ge=1)
    received_at: datetime
    conformance_report: ExecutionConformanceReport
    critical_deviation_detected: bool
    replayed: bool = False


class ExecutionAttemptMutationResult(ContractModel):
    execution_run: ExecutionRunView
    attempt: ExecutionAttemptView
    credential: ExecutionCredentialReceipt | None = None


def attempt_start_transition(
    status: ExecutionAttemptStatus,
    report: ExecutionConformanceReport,
) -> ExecutionAttemptStatus:
    if status not in {
        ExecutionAttemptStatus.CREATED,
        ExecutionAttemptStatus.AWAITING_EXPLANATION,
    }:
        raise ValueError("当前 Attempt 状态不允许启动")
    if report.status is ExecutionConformanceStatus.CRITICAL_DEVIATION:
        return ExecutionAttemptStatus.BLOCKED
    if not report.allowed_to_start:
        return ExecutionAttemptStatus.AWAITING_EXPLANATION
    return ExecutionAttemptStatus.RUNNING


def attempt_finish_transition(
    status: ExecutionAttemptStatus,
    finish_status: ExecutionFinishStatus,
) -> ExecutionAttemptStatus:
    if status is not ExecutionAttemptStatus.RUNNING:
        raise ValueError("只有 RUNNING Attempt 可以结束")
    return ExecutionAttemptStatus(finish_status.value)


def run_status_after_finish(
    finish_status: ExecutionFinishStatus,
    *,
    retry_planned: bool,
) -> ExecutionRunStatus:
    if finish_status is ExecutionFinishStatus.SUCCEEDED:
        return ExecutionRunStatus.SUCCEEDED
    if finish_status is ExecutionFinishStatus.TERMINATED:
        return ExecutionRunStatus.TERMINATED
    return ExecutionRunStatus.RETRY_PENDING if retry_planned else ExecutionRunStatus.FAILED
