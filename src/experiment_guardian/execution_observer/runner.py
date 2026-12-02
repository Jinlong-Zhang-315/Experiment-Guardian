"""显式 wrapper：服务端核对通过后才启动用户进程。"""

from __future__ import annotations

import hashlib
import os
import secrets
import signal
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from experiment_guardian import __version__
from experiment_guardian.execution_observer.client import ObserverApiClient, ObserverApiError
from experiment_guardian.execution_observer.collector import (
    TOOL_NAME,
    CollectionError,
    CollectorConfig,
    SnapshotCollector,
)
from experiment_guardian.execution_observer.state import (
    ArtifactTransfer,
    ObserverState,
    PendingRequest,
    StateStore,
)

LOG_CHUNK_BYTES = 8 * 1024 * 1024
MAX_CAPTURE_BYTES = 100 * 1024 * 1024
MAX_CAPTURE_FILES = 32


class ObserverRunError(RuntimeError):
    pass


@dataclass(frozen=True)
class StartOptions:
    api_url: str
    api_token: str
    project_id: str
    collector: CollectorConfig
    state_root: Path
    manifest_id: str | None = None
    execution_run_id: str | None = None
    resume_from_attempt_id: str | None = None
    resume_checkpoint: Path | None = None
    retry_reason: str | None = None
    deviation_explanation: str | None = None
    heartbeat_interval: float = 30.0
    checkpoint_interval: float = 60.0


class ObserverRunner:
    def start(self, options: StartOptions) -> int:
        if (options.manifest_id is None) == (options.execution_run_id is None):
            raise ObserverRunError("必须且只能提供 manifest_id 或 execution_run_id")
        if options.collector.prepare_submission and options.collector.capture_result is None:
            raise ObserverRunError("--prepare-submission 必须同时提供 --capture-result")
        client = ObserverApiClient(options.api_url, options.api_token)
        try:
            run_id = options.execution_run_id
            if run_id is None:
                assert options.manifest_id is not None
                run = client.create_run(
                    options.project_id, options.manifest_id, idempotency_key=uuid4()
                )
                run_id = str(run["execution_run_id"])
            # 先完成完整本地采集，失败时不创建 Attempt，更不会启动训练进程。
            snapshot = SnapshotCollector(options.collector).collect()
            raw_credential = "egx_" + secrets.token_urlsafe(36)
            attempt_payload: dict[str, Any] = {
                "credential_sha256": hashlib.sha256(raw_credential.encode()).hexdigest(),
                "credential_prefix": raw_credential[:12],
                "retry_reason": options.retry_reason,
            }
            if options.resume_from_attempt_id is not None:
                if options.resume_checkpoint is None:
                    raise ObserverRunError("恢复 Attempt 必须提供 --resume-checkpoint")
                checkpoint = SnapshotCollector(options.collector).resolve_explicit_file(
                    options.resume_checkpoint
                )
                attempt_payload.update(
                    {
                        "resume_from_attempt_id": options.resume_from_attempt_id,
                        "resume_checkpoint_sha256": self._hash_file(checkpoint),
                    }
                )
            attempt_result = client.create_attempt(
                project_id=options.project_id,
                run_id=run_id,
                payload=attempt_payload,
                idempotency_key=uuid4(),
            )
            attempt = attempt_result["attempt"]
            attempt_id = str(attempt["attempt_id"])
            generation = int(attempt["generation"])
            observer_session_id = str(uuid4())
            state_path = (
                options.state_root.expanduser() / "executions" / run_id / f"{attempt_id}.json"
            )
            store = StateStore(state_path)
            state = ObserverState(
                api_url=options.api_url,
                project_id=options.project_id,
                execution_run_id=run_id,
                attempt_id=attempt_id,
                generation=generation,
                execution_credential=raw_credential,
                observer_session_id=observer_session_id,
                observer_tool=TOOL_NAME,
                observer_version=__version__,
                collector=self._collector_to_json(options.collector),
                status="CREATED",
                prepare_submission=options.collector.prepare_submission,
                submission_idempotency_key=(
                    str(uuid4()) if options.collector.prepare_submission else None
                ),
            )
            store.save(state)
            started = self._start_attempt(
                client,
                store,
                state,
                snapshot.model_dump(mode="json"),
                options.deviation_explanation,
            )
            if not started:
                raise ObserverRunError(f"PRE_START 尚未允许启动；observer state: {state_path}")
            return self._launch_and_observe(
                client=client,
                store=store,
                state=state,
                collector=SnapshotCollector(options.collector),
                heartbeat_interval=options.heartbeat_interval,
                checkpoint_interval=options.checkpoint_interval,
            )
        finally:
            client.close()

    def continue_start(
        self,
        *,
        state_path: Path,
        api_token: str,
        deviation_explanation: str,
        heartbeat_interval: float,
        checkpoint_interval: float,
    ) -> int:
        store = StateStore(state_path)
        state = store.load()
        if state.status != "AWAITING_EXPLANATION":
            raise ObserverRunError("只有 AWAITING_EXPLANATION state 可以继续启动")
        if state.execution_credential is None:
            raise ObserverRunError("observer state 不包含可用执行凭据")
        collector = SnapshotCollector(self._collector_from_json(state.collector))
        snapshot = collector.collect()
        client = ObserverApiClient(state.api_url, api_token)
        try:
            if not self._start_attempt(
                client,
                store,
                state,
                snapshot.model_dump(mode="json"),
                deviation_explanation,
            ):
                raise ObserverRunError("补充说明后服务端仍未允许启动")
            return self._launch_and_observe(
                client=client,
                store=store,
                state=state,
                collector=collector,
                heartbeat_interval=heartbeat_interval,
                checkpoint_interval=checkpoint_interval,
            )
        finally:
            client.close()

    def sync(self, *, state_path: Path, api_token: str) -> bool:
        store = StateStore(state_path)
        state = store.load()
        if state.status == "FINISHED":
            return True
        client = ObserverApiClient(state.api_url, api_token)
        try:
            self._flush(client, store, state, api_token=api_token)
            collector = SnapshotCollector(self._collector_from_json(state.collector))
            if state.final_receipt is not None and not state.artifacts:
                self._stage_artifacts(store, state, collector)
            self._sync_artifacts(client, store, state)
            self._prepare_submission(client, store, state)
            self._settle_state(store, state)
            return state.final_receipt is not None and state.execution_credential is None
        finally:
            client.close()

    def _start_attempt(
        self,
        client: ObserverApiClient,
        store: StateStore,
        state: ObserverState,
        snapshot: dict[str, Any],
        deviation_explanation: str | None,
    ) -> bool:
        assert state.execution_credential is not None
        result = client.execution_request(
            path=f"/execution-attempts/{state.attempt_id}/start",
            execution_token=state.execution_credential,
            payload={
                "generation": state.generation,
                "snapshot": snapshot,
                "deviation_explanation": deviation_explanation,
            },
            idempotency_key=str(uuid4()),
        )
        status = str(result["attempt"]["status"])
        if status == "RUNNING":
            state.status = "RUNNING"
            store.save(state)
            return True
        state.status = "AWAITING_EXPLANATION" if status == "AWAITING_EXPLANATION" else "FINISHED"
        if state.status == "FINISHED":
            state.execution_credential = None
        state.final_receipt = result
        store.save(state)
        return False

    def _launch_and_observe(
        self,
        *,
        client: ObserverApiClient,
        store: StateStore,
        state: ObserverState,
        collector: SnapshotCollector,
        heartbeat_interval: float,
        checkpoint_interval: float,
    ) -> int:
        child_environment = dict(os.environ)
        for key in (
            "EXPERIMENT_GUARDIAN_API_TOKEN",
            "MCP_ACCESS_TOKEN",
            "EG_EXECUTION_TOKEN",
        ):
            child_environment.pop(key, None)
        argv = list(collector.config.argv)
        process: subprocess.Popen[bytes] | None = None
        forwarded_signal: int | None = None

        def forward(signum: int, _: object) -> None:
            nonlocal forwarded_signal
            forwarded_signal = signum
            if process is not None and process.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signum)

        previous_handlers = {
            signum: signal.signal(signum, forward) for signum in (signal.SIGINT, signal.SIGTERM)
        }
        started = time.monotonic()
        next_heartbeat = started
        next_checkpoint = started
        failures = 0
        next_flush = started
        try:
            try:
                process = subprocess.Popen(
                    argv,
                    cwd=collector.workspace,
                    env=child_environment,
                    start_new_session=True,
                )
            except OSError as exc:
                issues: list[dict[str, str]] = []
                try:
                    self._stage_artifacts(store, state, collector)
                    self._sync_artifacts(client, store, state)
                except (
                    CollectionError,
                    ObserverApiError,
                    ObserverRunError,
                    OSError,
                    ValueError,
                ) as capture_exc:
                    state.artifact_capture_error = str(capture_exc)[:1000]
                    issues.append(
                        {
                            "component": "ARTIFACT",
                            "code": "EXECUTION_ARTIFACT_CAPTURE_PENDING",
                            "message": state.artifact_capture_error,
                        }
                    )
                self._enqueue_finish(
                    state,
                    status="FAILED",
                    exit_code=None,
                    failure_reason=f"进程启动失败: {type(exc).__name__}",
                    snapshot=collector.collect().model_dump(mode="json"),
                    issues=issues,
                )
                state.status = "PENDING_SYNC"
                store.save(state)
                try:
                    self._flush(client, store, state, api_token=client.api_token)
                    self._settle_state(store, state)
                except ObserverApiError:
                    state.telemetry_gap = True
                    store.save(state)
                return 1

            observed = time.monotonic()
            self._enqueue_heartbeat(state, process.pid, observed - started)
            self._enqueue_checkpoint(state, collector)
            next_heartbeat = observed + heartbeat_interval
            next_checkpoint = observed + checkpoint_interval
            store.save(state)
            try:
                self._flush(client, store, state, api_token=client.api_token)
            except ObserverApiError:
                state.telemetry_gap = True
                store.save(state)

            while process.poll() is None:
                now = time.monotonic()
                if now >= next_heartbeat:
                    self._enqueue_heartbeat(state, process.pid, now - started)
                    next_heartbeat = now + heartbeat_interval
                if now >= next_checkpoint:
                    self._enqueue_checkpoint(state, collector)
                    next_checkpoint = now + checkpoint_interval
                store.save(state)
                if now >= next_flush:
                    try:
                        self._flush(client, store, state, api_token=client.api_token)
                        failures = 0
                        next_flush = now + 1
                    except ObserverApiError as exc:
                        state.telemetry_gap = True
                        store.save(state)
                        failures += 1
                        next_flush = now + (min(30, 2 ** min(failures, 5)) if exc.retryable else 30)
                time.sleep(0.25)

            return_code = int(process.returncode or 0)
            issues: list[dict[str, str]] = []
            final_snapshot: dict[str, Any] | None
            try:
                final_snapshot = collector.collect().model_dump(mode="json")
            except (CollectionError, OSError, ValueError) as exc:
                final_snapshot = None
                issues.append(
                    {
                        "component": "CONFIG",
                        "code": "FINAL_OBSERVATION_FAILED",
                        "message": str(exc)[:1000],
                    }
                )
            if forwarded_signal is not None or return_code < 0:
                finish_status = "TERMINATED"
                failure_reason = f"进程收到信号 {forwarded_signal or -return_code}"
            elif return_code == 0:
                finish_status = "SUCCEEDED"
                failure_reason = None
            else:
                finish_status = "FAILED"
                failure_reason = f"进程以非零状态退出: {return_code}"
            try:
                self._stage_artifacts(store, state, collector)
                self._sync_artifacts(client, store, state)
            except (
                CollectionError,
                ObserverApiError,
                ObserverRunError,
                OSError,
                ValueError,
            ) as exc:
                state.artifact_capture_error = str(exc)[:1000]
                issues.append(
                    {
                        "component": "ARTIFACT",
                        "code": "EXECUTION_ARTIFACT_CAPTURE_PENDING",
                        "message": state.artifact_capture_error,
                    }
                )
                store.save(state)
            self._enqueue_finish(
                state,
                status=finish_status,
                exit_code=return_code,
                failure_reason=failure_reason,
                snapshot=final_snapshot,
                issues=issues,
            )
            state.status = "PENDING_SYNC"
            store.save(state)
            try:
                self._flush(client, store, state, api_token=client.api_token)
                self._prepare_submission(client, store, state)
                self._settle_state(store, state)
            except ObserverApiError:
                state.telemetry_gap = True
                store.save(state)
            if forwarded_signal is not None:
                return 128 + forwarded_signal
            return 128 + (-return_code) if return_code < 0 else return_code
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)

    def _enqueue_heartbeat(self, state: ObserverState, pid: int, elapsed: float) -> None:
        if any(item.kind == "heartbeat" for item in state.pending):
            return
        sequence = state.heartbeat_sequence + 1
        accepted = StateStore.enqueue(
            state,
            PendingRequest(
                kind="heartbeat",
                path=f"/execution-attempts/{state.attempt_id}/heartbeat",
                payload={
                    "generation": state.generation,
                    "sequence": sequence,
                    "observed_at": datetime.now(UTC).isoformat(),
                    "payload": {
                        "pid": pid,
                        "observer_session_id": state.observer_session_id,
                        "elapsed_seconds": round(elapsed, 3),
                        "telemetry_gap": state.telemetry_gap,
                    },
                },
            ),
        )
        if accepted:
            state.heartbeat_sequence = sequence

    def _enqueue_checkpoint(self, state: ObserverState, collector: SnapshotCollector) -> None:
        sequence = state.checkpoint_sequence + 1
        issues: list[dict[str, str]] = []
        try:
            snapshot: dict[str, Any] | None = collector.collect().model_dump(mode="json")
        except (CollectionError, OSError, ValueError) as exc:
            snapshot = None
            issues.append(
                {
                    "component": "CONFIG",
                    "code": "MID_RUN_OBSERVATION_FAILED",
                    "message": str(exc)[:1000],
                }
            )
        accepted = StateStore.enqueue(
            state,
            PendingRequest(
                kind="checkpoint",
                path=f"/execution-attempts/{state.attempt_id}/checkpoints",
                idempotency_key=str(uuid4()),
                payload={
                    "generation": state.generation,
                    "sequence": sequence,
                    "observed_at": datetime.now(UTC).isoformat(),
                    "snapshot": snapshot,
                    "observer": self._observer_payload(state),
                    "collection_issues": issues,
                },
            ),
        )
        if accepted:
            state.checkpoint_sequence = sequence

    def _enqueue_finish(
        self,
        state: ObserverState,
        *,
        status: str,
        exit_code: int | None,
        failure_reason: str | None,
        snapshot: dict[str, Any] | None,
        issues: list[dict[str, str]],
    ) -> None:
        StateStore.enqueue(
            state,
            PendingRequest(
                kind="finish",
                path=f"/execution-attempts/{state.attempt_id}/finish",
                idempotency_key=str(uuid4()),
                payload={
                    "generation": state.generation,
                    "status": status,
                    "final_snapshot": snapshot,
                    "exit_code": exit_code,
                    "failure_reason": failure_reason,
                    "retry_planned": False,
                    "observer": self._observer_payload(state),
                    "collection_issues": issues,
                },
            ),
        )

    def _flush(
        self,
        client: ObserverApiClient,
        store: StateStore,
        state: ObserverState,
        *,
        api_token: str,
    ) -> None:
        if state.execution_credential is None:
            if state.status == "FINISHED":
                return
            raise ObserverRunError("observer state 缺少执行凭据")
        while state.pending:
            request = state.pending[0]
            credential = state.execution_credential
            if credential is None:
                raise ObserverRunError("observer state 缺少执行凭据")
            try:
                response = client.execution_request(
                    path=request.path,
                    execution_token=credential,
                    payload=request.payload,
                    idempotency_key=request.idempotency_key,
                )
            except ObserverApiError as exc:
                if exc.status_code == 401 and api_token:
                    self._rotate_credential(client, store, state)
                    continue
                raise
            state.pending.pop(0)
            if request.kind == "finish":
                state.status = "PENDING_SYNC"
                state.final_receipt = response
            store.save(state)

    def _stage_artifacts(
        self, store: StateStore, state: ObserverState, collector: SnapshotCollector
    ) -> None:
        if state.artifacts:
            return
        observed_at = datetime.now(UTC).isoformat()
        spool_root = store.path.parent / (store.path.stem + "-artifacts")
        spool_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(spool_root, 0o700)
        staged: list[ArtifactTransfer] = []

        def add_file(
            *,
            source: Path,
            filename: str,
            artifact_type: str,
            mime_type: str,
            capture_kind: str,
            chunk_index: int | None = None,
            byte_start: int | None = None,
            byte_end: int | None = None,
            content: bytes | None = None,
        ) -> None:
            resolved = collector.resolve_explicit_file(source)
            payload = resolved.read_bytes() if content is None else content
            if not payload:
                raise CollectionError(f"执行 Artifact 不能为空: {collector.display_path(resolved)}")
            spool_path = spool_root / filename
            descriptor = os.open(spool_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            capture: dict[str, Any] = {
                "capture_kind": capture_kind,
                "source_reference": collector.display_path(resolved),
                "observed_at": observed_at,
                "observer": self._observer_payload(state),
            }
            if capture_kind == "LOG_CHUNK":
                capture.update(
                    {
                        "chunk_index": chunk_index,
                        "byte_start": byte_start,
                        "byte_end": byte_end,
                    }
                )
            staged.append(
                ArtifactTransfer(
                    filename=filename,
                    artifact_type=artifact_type,
                    mime_type=mime_type,
                    size_bytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    capture=capture,
                    spool_path=str(spool_path),
                )
            )

        config_path = collector.resolve_explicit_file(collector.config.config_path)
        config_suffix = config_path.suffix.lower()
        add_file(
            source=collector.config.config_path,
            filename="config.json" if config_suffix == ".json" else "config.yaml",
            artifact_type="CONFIG",
            mime_type="application/json" if config_suffix == ".json" else "application/yaml",
            capture_kind="CONFIG",
        )
        if collector.config.capture_result is not None:
            add_file(
                source=collector.config.capture_result,
                filename="result.json",
                artifact_type="RESULT",
                mime_type="application/json",
                capture_kind="RESULT",
            )
        chunk_index = 0
        for configured in collector.config.capture_logs:
            resolved = collector.resolve_explicit_file(configured)
            size = resolved.stat().st_size
            if size == 0:
                raise CollectionError(f"执行日志不能为空: {collector.display_path(resolved)}")
            with resolved.open("rb") as stream:
                offset = 0
                while offset < size:
                    payload = stream.read(LOG_CHUNK_BYTES)
                    end = offset + len(payload)
                    add_file(
                        source=configured,
                        filename=f"log-{chunk_index:04d}.txt",
                        artifact_type="LOG",
                        mime_type="text/plain",
                        capture_kind="LOG_CHUNK",
                        chunk_index=chunk_index,
                        byte_start=offset,
                        byte_end=end,
                        content=payload,
                    )
                    chunk_index += 1
                    offset = end
        for index, configured in enumerate(collector.config.capture_metrics):
            suffix = configured.suffix.lower()
            if suffix not in {".jsonl", ".csv"}:
                raise CollectionError("--capture-metrics 只支持 .jsonl 或 .csv")
            add_file(
                source=configured,
                filename=f"metrics-{index:04d}{suffix}",
                artifact_type="METRIC_SERIES",
                mime_type="application/x-ndjson" if suffix == ".jsonl" else "text/csv",
                capture_kind="METRIC_SERIES",
            )
        if len(staged) > MAX_CAPTURE_FILES:
            raise CollectionError(f"执行 Artifact 最多允许 {MAX_CAPTURE_FILES} 个")
        if sum(item.size_bytes for item in staged) > MAX_CAPTURE_BYTES:
            raise CollectionError("执行 Artifact 单批总量不能超过 100 MiB")
        state.artifacts = staged
        state.artifact_capture_error = None
        state.artifact_prepare_idempotency_key = str(uuid4())
        store.save(state)

    def _sync_artifacts(
        self, client: ObserverApiClient, store: StateStore, state: ObserverState
    ) -> None:
        if not state.artifacts or all(item.verified for item in state.artifacts):
            return
        if state.execution_credential is None:
            raise ObserverRunError("observer state 缺少执行 Artifact 凭据")
        if state.artifact_prepare_idempotency_key is None:
            state.artifact_prepare_idempotency_key = str(uuid4())
        response = client.execution_request(
            path=f"/execution-attempts/{state.attempt_id}/artifacts/prepare",
            execution_token=state.execution_credential,
            payload={
                "generation": state.generation,
                "files": [
                    {
                        "filename": item.filename,
                        "artifact_type": item.artifact_type,
                        "mime_type": item.mime_type,
                        "size_bytes": item.size_bytes,
                        "sha256": item.sha256,
                        "capture": item.capture,
                    }
                    for item in state.artifacts
                ],
            },
            idempotency_key=state.artifact_prepare_idempotency_key,
        )
        by_name = {item.filename: item for item in state.artifacts}
        for target in response.get("artifact_uploads", []):
            transfer = by_name.get(str(target.get("filename")))
            if transfer is None:
                raise ObserverRunError("服务端返回了未知 Artifact 上传目标")
            transfer.artifact_id = str(target["artifact_id"])
            transfer.upload_url = str(target["upload_url"])
            transfer.required_headers = {
                str(key): str(value) for key, value in target.get("required_headers", {}).items()
            }
        store.save(state)
        for transfer in state.artifacts:
            if transfer.verified:
                continue
            if transfer.artifact_id is None or transfer.upload_url is None:
                raise ObserverRunError("Artifact 上传目标不完整")
            content = Path(transfer.spool_path).read_bytes()
            if len(content) != transfer.size_bytes or hashlib.sha256(content).hexdigest() != (
                transfer.sha256
            ):
                raise ObserverRunError("本地 Artifact spool 已发生变化")
            client.upload_artifact(
                upload_url=transfer.upload_url,
                required_headers=transfer.required_headers,
                content=content,
            )
        if state.artifact_finalize_idempotency_key is None:
            state.artifact_finalize_idempotency_key = str(uuid4())
            store.save(state)
        result = client.execution_request(
            path=f"/execution-attempts/{state.attempt_id}/artifacts/finalize",
            execution_token=state.execution_credential,
            payload={
                "generation": state.generation,
                "artifact_ids": [item.artifact_id for item in state.artifacts],
            },
            idempotency_key=state.artifact_finalize_idempotency_key,
        )
        verified_ids = {str(item["artifact_id"]) for item in result.get("artifacts", [])}
        for transfer in state.artifacts:
            transfer.verified = transfer.artifact_id in verified_ids
        if result.get("verification_result") != "PASS":
            for target in result.get("reupload_targets", []):
                transfer = by_name.get(str(target.get("filename")))
                if transfer is not None:
                    transfer.upload_url = str(target["upload_url"])
                    transfer.required_headers = {
                        str(key): str(value)
                        for key, value in target.get("required_headers", {}).items()
                    }
            state.artifact_finalize_idempotency_key = None
            store.save(state)
            raise ObserverApiError(
                "执行 Artifact 固定版本验证失败，可通过 sync 重试",
                status_code=409,
                retryable=True,
            )
        state.artifact_capture_error = None
        store.save(state)

    def _prepare_submission(
        self, client: ObserverApiClient, store: StateStore, state: ObserverState
    ) -> None:
        if (
            not state.prepare_submission
            or state.submission_receipt is not None
            or state.final_receipt is None
            or not state.artifacts
            or any(not item.verified for item in state.artifacts)
        ):
            return
        if state.submission_idempotency_key is None:
            state.submission_idempotency_key = str(uuid4())
            store.save(state)
        state.submission_receipt = client.prepare_submission(
            project_id=state.project_id,
            run_id=state.execution_run_id,
            attempt_id=state.attempt_id,
            source_agent=f"{state.observer_tool}/{state.observer_version}",
            idempotency_key=UUID(state.submission_idempotency_key),
        )
        store.save(state)

    @staticmethod
    def _settle_state(store: StateStore, state: ObserverState) -> None:
        artifacts_complete = bool(state.artifacts) and all(
            item.verified for item in state.artifacts
        )
        handoff_complete = not state.prepare_submission or state.submission_receipt is not None
        if state.final_receipt is not None and artifacts_complete and handoff_complete:
            state.status = "FINISHED"
            state.execution_credential = None
            store.save(state)

    @staticmethod
    def _rotate_credential(
        client: ObserverApiClient, store: StateStore, state: ObserverState
    ) -> None:
        raw = "egx_" + secrets.token_urlsafe(36)
        client.rotate_credential(
            project_id=state.project_id,
            attempt_id=state.attempt_id,
            payload={
                "credential_sha256": hashlib.sha256(raw.encode()).hexdigest(),
                "credential_prefix": raw[:12],
            },
            idempotency_key=uuid4(),
        )
        state.execution_credential = raw
        store.save(state)

    @staticmethod
    def _observer_payload(state: ObserverState) -> dict[str, str]:
        return {
            "session_id": state.observer_session_id,
            "tool": state.observer_tool,
            "version": state.observer_version,
        }

    @staticmethod
    def _collector_to_json(config: CollectorConfig) -> dict[str, Any]:
        return {
            "workspace": str(config.workspace),
            "config_path": str(config.config_path),
            "output_directory": str(config.output_directory),
            "argv": list(config.argv),
            "dataset": config.dataset,
            "protocol": config.protocol,
            "data_files": [str(item) for item in config.data_files],
            "input_checkpoint": str(config.input_checkpoint) if config.input_checkpoint else None,
            "environment_file": str(config.environment_file) if config.environment_file else None,
            "allow_paths": [str(item) for item in config.allow_paths],
            "capture_result": str(config.capture_result) if config.capture_result else None,
            "capture_logs": [str(item) for item in config.capture_logs],
            "capture_metrics": [str(item) for item in config.capture_metrics],
            "prepare_submission": config.prepare_submission,
        }

    @staticmethod
    def _collector_from_json(value: dict[str, Any]) -> CollectorConfig:
        return CollectorConfig(
            workspace=Path(value["workspace"]),
            config_path=Path(value["config_path"]),
            output_directory=Path(value["output_directory"]),
            argv=tuple(value["argv"]),
            dataset=str(value["dataset"]),
            protocol=str(value["protocol"]),
            data_files=tuple(Path(item) for item in value.get("data_files", [])),
            input_checkpoint=(
                Path(value["input_checkpoint"]) if value.get("input_checkpoint") else None
            ),
            environment_file=(
                Path(value["environment_file"]) if value.get("environment_file") else None
            ),
            allow_paths=tuple(Path(item) for item in value.get("allow_paths", [])),
            capture_result=(Path(value["capture_result"]) if value.get("capture_result") else None),
            capture_logs=tuple(Path(item) for item in value.get("capture_logs", [])),
            capture_metrics=tuple(Path(item) for item in value.get("capture_metrics", [])),
            prepare_submission=bool(value.get("prepare_submission", False)),
        )

    @staticmethod
    def _hash_file(path: Path) -> str:
        if path.stat().st_size > 50 * 1024 * 1024 * 1024:
            raise ObserverRunError("恢复 checkpoint 超过 50 GiB 指纹上限")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
