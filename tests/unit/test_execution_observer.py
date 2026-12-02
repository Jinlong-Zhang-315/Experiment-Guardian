"""R19b 本地 observer 的安全采集与 journal 测试。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import experiment_guardian.execution_observer.runner as runner_module
from experiment_guardian.execution_observer.collector import (
    CollectionError,
    CollectorConfig,
    SnapshotCollector,
)
from experiment_guardian.execution_observer.runner import ObserverRunner, StartOptions
from experiment_guardian.execution_observer.state import (
    ObserverState,
    PendingRequest,
    StateStore,
)


def git_workspace(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "config", "user.email", "observer@example.com"], cwd=tmp_path, check=True
    )
    subprocess.run(["git", "config", "user.name", "Observer Test"], cwd=tmp_path, check=True)
    (tmp_path / "config.yaml").write_text("dataset: NTU60\nprotocol: 40/20\n", encoding="utf-8")
    (tmp_path / "split.json").write_text('{"classes":[1,2]}\n', encoding="utf-8")
    (tmp_path / "output").mkdir()
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=tmp_path, check=True)
    return tmp_path


def collector_config(workspace: Path) -> CollectorConfig:
    return CollectorConfig(
        workspace=workspace,
        config_path=Path("config.yaml"),
        output_directory=Path("output"),
        argv=("python", "train.py", "--config", "config.yaml"),
        dataset="NTU60",
        protocol="40/20",
        data_files=(Path("split.json"),),
    )


def test_collector_produces_stable_explicit_fingerprints(tmp_path: Path) -> None:
    workspace = git_workspace(tmp_path)
    first = SnapshotCollector(collector_config(workspace)).collect()
    second = SnapshotCollector(collector_config(workspace)).collect()
    assert first.local_attestation.git_commit.value == second.local_attestation.git_commit.value
    assert first.local_attestation.working_tree_clean.value is True
    assert first.data_fingerprint is not None
    assert first.data_fingerprint.value == second.data_fingerprint.value
    assert first.argv.value == ["python", "train.py", "--config", "config.yaml"]


def test_collector_rejects_secret_argv_and_symlink_escape(tmp_path: Path) -> None:
    workspace = git_workspace(tmp_path / "workspace")
    with pytest.raises(CollectionError, match="秘密参数"):
        SnapshotCollector(
            collector_config(workspace).__class__(
                **{
                    **collector_config(workspace).__dict__,
                    "argv": ("python", "train.py", "--api-key=hidden"),
                }
            )
        )

    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (workspace / "escaped.json").symlink_to(outside)
    unsafe = CollectorConfig(
        **{
            **collector_config(workspace).__dict__,
            "data_files": (Path("escaped.json"),),
        }
    )
    with pytest.raises(CollectionError, match="allowlist"):
        SnapshotCollector(unsafe).collect()


def test_state_store_is_private_and_finish_survives_full_queue(tmp_path: Path) -> None:
    path = tmp_path / "state" / "attempt.json"
    store = StateStore(path)
    state = ObserverState(
        api_url="http://127.0.0.1:8000",
        project_id="p",
        execution_run_id="r",
        attempt_id="a",
        generation=1,
        execution_credential="egx_secret",
        observer_session_id="session",
        observer_tool="experiment-guardian-run",
        observer_version="1.0.0",
        collector={},
        status="RUNNING",
    )
    StateStore.enqueue(
        state,
        PendingRequest(kind="heartbeat", path="/heartbeat", payload={}),
    )
    StateStore.enqueue(
        state,
        PendingRequest(kind="finish", path="/finish", payload={}, idempotency_key="key"),
    )
    store.save(state)
    assert os.stat(path).st_mode & 0o077 == 0
    loaded = store.load()
    assert [item.kind for item in loaded.pending] == ["heartbeat", "finish"]


def test_wrapper_starts_only_after_preflight_and_persists_final_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = git_workspace(tmp_path / "workspace")

    class FakeClient:
        requests: list[str] = []

        def __init__(self, api_url: str, api_token: str) -> None:
            self.api_token = api_token

        def close(self) -> None:
            return None

        def create_run(self, project_id: str, manifest_id: str, **_: Any) -> dict[str, str]:
            return {"execution_run_id": "run-1"}

        def create_attempt(self, **_: Any) -> dict[str, Any]:
            return {"attempt": {"attempt_id": "attempt-1", "generation": 1}}

        def execution_request(self, *, path: str, **_: Any) -> dict[str, Any]:
            self.requests.append(path)
            if path.endswith("/start"):
                return {"attempt": {"status": "RUNNING"}}
            if path.endswith("/finish"):
                return {"attempt": {"status": "SUCCEEDED"}}
            if path.endswith("/artifacts/prepare"):
                item = _["payload"]["files"][0]
                return {
                    "artifact_uploads": [
                        {
                            "artifact_id": "artifact-1",
                            "filename": item["filename"],
                            "upload_url": "http://object.test/upload",
                            "required_headers": {},
                        }
                    ]
                }
            if path.endswith("/artifacts/finalize"):
                return {
                    "verification_result": "PASS",
                    "artifacts": [{"artifact_id": "artifact-1"}],
                }
            return {"accepted": True}

        def upload_artifact(self, **_: Any) -> None:
            return None

        def rotate_credential(self, **_: Any) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(runner_module, "ObserverApiClient", FakeClient)
    config = collector_config(workspace)
    config = CollectorConfig(
        **{
            **config.__dict__,
            "argv": (sys.executable, "-c", "import time; time.sleep(1.2)"),
        }
    )
    state_root = tmp_path / "state-root"
    result = ObserverRunner().start(
        StartOptions(
            api_url="http://127.0.0.1:8000",
            api_token="api-token",
            project_id="project-1",
            manifest_id="manifest-1",
            collector=config,
            state_root=state_root,
            heartbeat_interval=1,
            checkpoint_interval=1,
        )
    )
    assert result == 0
    assert any(path.endswith("/start") for path in FakeClient.requests)
    assert any(path.endswith("/checkpoints") for path in FakeClient.requests)
    assert any(path.endswith("/artifacts/finalize") for path in FakeClient.requests)
    assert FakeClient.requests[-1].endswith("/finish")
    state_file = next(state_root.glob("executions/run-1/*.json"))
    state = StateStore(state_file).load()
    assert state.status == "FINISHED"
    assert state.execution_credential is None
    assert len(state.artifacts) == 1
    assert state.artifacts[0].verified is True


def test_artifact_staging_chunks_logs_and_keeps_checkpoint_out_of_uploads(
    tmp_path: Path,
) -> None:
    workspace = git_workspace(tmp_path / "workspace")
    (workspace / "result.json").write_text(
        '{"schema_version":1,"status":"COMPLETED","metrics":{"top1":0.8}}',
        encoding="utf-8",
    )
    (workspace / "metrics.jsonl").write_text('{"step":1,"top1":0.8}\n', encoding="utf-8")
    (workspace / "train.txt").write_bytes(b"x" * (8 * 1024 * 1024 + 3))
    (workspace / "checkpoint.bin").write_bytes(b"checkpoint-evidence-only")
    config = CollectorConfig(
        **{
            **collector_config(workspace).__dict__,
            "input_checkpoint": Path("checkpoint.bin"),
            "capture_result": Path("result.json"),
            "capture_logs": (Path("train.txt"),),
            "capture_metrics": (Path("metrics.jsonl"),),
            "prepare_submission": True,
        }
    )
    store = StateStore(tmp_path / "state" / "attempt.json")
    state = ObserverState(
        api_url="http://127.0.0.1:8000",
        project_id="p",
        execution_run_id="r",
        attempt_id="a",
        generation=1,
        execution_credential="egx_secret",
        observer_session_id="session",
        observer_tool="experiment-guardian-run",
        observer_version="1.0.0",
        collector={},
        status="RUNNING",
        prepare_submission=True,
    )
    ObserverRunner()._stage_artifacts(store, state, SnapshotCollector(config))
    assert [item.artifact_type for item in state.artifacts] == [
        "CONFIG",
        "RESULT",
        "LOG",
        "LOG",
        "METRIC_SERIES",
    ]
    assert [item.capture.get("chunk_index") for item in state.artifacts[2:4]] == [0, 1]
    assert all("checkpoint" not in item.filename for item in state.artifacts)
    assert all(os.stat(item.spool_path).st_mode & 0o077 == 0 for item in state.artifacts)
