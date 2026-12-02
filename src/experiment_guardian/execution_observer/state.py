"""observer 的权限受限本地 journal。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from experiment_guardian.domain.contracts import ContractModel

MAX_PENDING_REQUESTS = 256
MAX_STATE_BYTES = 16 * 1024 * 1024


class PendingRequest(ContractModel):
    kind: Literal["heartbeat", "checkpoint", "finish"]
    path: str
    payload: dict[str, Any]
    idempotency_key: str | None = None


class ArtifactTransfer(ContractModel):
    filename: str
    artifact_type: Literal["CONFIG", "RESULT", "LOG", "METRIC_SERIES"]
    mime_type: str
    size_bytes: int = Field(ge=1)
    sha256: str
    capture: dict[str, Any]
    spool_path: str
    artifact_id: str | None = None
    upload_url: str | None = None
    required_headers: dict[str, str] = Field(default_factory=dict)
    verified: bool = False


class ObserverState(ContractModel):
    schema_version: Literal[1] = 1
    api_url: str
    project_id: str
    execution_run_id: str
    attempt_id: str
    generation: int = Field(ge=1)
    execution_credential: str | None = None
    observer_session_id: str
    observer_tool: str
    observer_version: str
    heartbeat_sequence: int = Field(default=0, ge=0)
    checkpoint_sequence: int = Field(default=0, ge=0)
    pending: list[PendingRequest] = Field(default_factory=list)
    collector: dict[str, Any]
    status: Literal["CREATED", "AWAITING_EXPLANATION", "RUNNING", "PENDING_SYNC", "FINISHED"]
    telemetry_gap: bool = False
    final_receipt: dict[str, Any] | None = None
    artifacts: list[ArtifactTransfer] = Field(default_factory=list)
    artifact_capture_error: str | None = None
    artifact_prepare_idempotency_key: str | None = None
    artifact_finalize_idempotency_key: str | None = None
    prepare_submission: bool = False
    submission_idempotency_key: str | None = None
    submission_receipt: dict[str, Any] | None = None


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path.expanduser().resolve()

    def load(self) -> ObserverState:
        try:
            mode = self.path.stat().st_mode & 0o777
            if mode & 0o077:
                raise PermissionError("observer state 必须只允许当前用户读取")
            return ObserverState.model_validate_json(self.path.read_bytes())
        except (OSError, ValueError) as exc:
            raise ValueError(f"无法读取 observer state: {self.path}") from exc

    def save(self, state: ObserverState) -> None:
        payload = state.model_dump_json(indent=2).encode("utf-8")
        if len(payload) > MAX_STATE_BYTES:
            raise ValueError("observer state 超过 16 MiB 安全上限")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def enqueue(state: ObserverState, request: PendingRequest) -> bool:
        if request.kind == "heartbeat" and any(item.kind == "heartbeat" for item in state.pending):
            return False
        if len(state.pending) >= MAX_PENDING_REQUESTS:
            if request.kind == "finish":
                for index, pending in enumerate(state.pending):
                    if pending.kind == "heartbeat":
                        state.pending.pop(index)
                        break
                else:
                    state.pending.pop(0)
            else:
                state.telemetry_gap = True
                return False
            state.telemetry_gap = True
        state.pending.append(request)
        encoded_size = len(state.model_dump_json().encode("utf-8"))
        if encoded_size > MAX_STATE_BYTES:
            if request.kind != "finish":
                state.pending.pop()
                state.telemetry_gap = True
                return False
            # 终态优先于中间遥测；必要时淘汰最旧的 heartbeat/checkpoint。
            while len(state.pending) > 1 and len(state.model_dump_json().encode("utf-8")) > (
                MAX_STATE_BYTES
            ):
                state.pending.pop(0)
                state.telemetry_gap = True
            if len(state.model_dump_json().encode("utf-8")) > MAX_STATE_BYTES:
                state.pending.pop()
                raise ValueError("finish 请求本身超过 observer state 安全上限")
        return True


def default_state_root() -> Path:
    configured = os.environ.get("EXPERIMENT_GUARDIAN_OBSERVER_STATE_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    return (
        Path(xdg).expanduser() / "experiment-guardian"
        if xdg
        else Path.home() / ".local/state/experiment-guardian"
    )
