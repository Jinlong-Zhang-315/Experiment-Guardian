"""只读采集本地执行事实，不扫描工作区或上传文件内容。"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from experiment_guardian import __version__
from experiment_guardian.domain.contracts import (
    MAX_CONFIGURATION_BYTES,
    ConfigurationDocument,
    FieldEvidence,
    LocalAttestation,
    LocalEnvironment,
    MaterialProvenance,
)
from experiment_guardian.domain.enums import (
    ConfigFormat,
    EvidenceApplicability,
    EvidenceType,
    MaterialOrigin,
)
from experiment_guardian.domain.execution import ExecutionObservationSnapshot, stable_execution_hash
from experiment_guardian.domain.plan_check import parse_configuration

TOOL_NAME = "experiment-guardian-run"
TOOL_VERSION = __version__
MAX_DATA_FILES = 64
MAX_DATA_FILE_BYTES = 256 * 1024 * 1024
MAX_CHECKPOINT_BYTES = 50 * 1024 * 1024 * 1024
MAX_PROBE_OUTPUT_BYTES = 64 * 1024
SENSITIVE_OPTION = re.compile(
    r"(?:^|[-_])(password|passwd|token|secret|api[-_]?key|access[-_]?key)(?:$|[=_-])",
    re.IGNORECASE,
)


class CollectionError(ValueError):
    """本地事实无法安全、完整采集。"""


@dataclass(frozen=True)
class CollectorConfig:
    workspace: Path
    config_path: Path
    output_directory: Path
    argv: tuple[str, ...]
    dataset: str
    protocol: str
    data_files: tuple[Path, ...] = ()
    input_checkpoint: Path | None = None
    environment_file: Path | None = None
    allow_paths: tuple[Path, ...] = ()
    capture_result: Path | None = None
    capture_logs: tuple[Path, ...] = ()
    capture_metrics: tuple[Path, ...] = ()
    prepare_submission: bool = False


def _sha256_file(path: Path, *, maximum: int) -> tuple[str, int]:
    size = path.stat().st_size
    if size > maximum:
        raise CollectionError(f"文件超过采集上限: {path.name}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest(), size


class SnapshotCollector:
    """对显式路径进行采集；所有返回事实均保持 LOCAL_ATTESTED。"""

    def __init__(self, config: CollectorConfig) -> None:
        self.config = config
        self.workspace = config.workspace.expanduser().resolve(strict=True)
        if not self.workspace.is_dir():
            raise CollectionError("workspace 必须是目录")
        roots = [self.workspace]
        for path in config.allow_paths:
            resolved = path.expanduser().resolve(strict=True)
            if not resolved.is_dir():
                raise CollectionError("--allow-path 必须是已存在目录")
            roots.append(resolved)
        self.allowed_roots = tuple(roots)
        self._validate_argv(config.argv)

    def collect(self) -> ExecutionObservationSnapshot:
        collected_at = datetime.now(UTC)
        config_path = self._resolve_file(self.config.config_path)
        content = config_path.read_text(encoding="utf-8")
        if len(content.encode("utf-8")) > MAX_CONFIGURATION_BYTES:
            raise CollectionError("配置文件超过 1 MiB 契约上限")
        config_format = (
            ConfigFormat.JSON if config_path.suffix.lower() == ".json" else ConfigFormat.YAML
        )

        document = ConfigurationDocument(format=config_format, content=content)
        # 在创建 Attempt 之前复用服务端严格解析器，尽早拦截重复键和 YAML 隐式类型。
        parse_configuration(document)
        config_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

        branch = self._git_text("rev-parse", "--abbrev-ref", "HEAD")
        commit = self._git_text("rev-parse", "HEAD")
        status = self._git_bytes("status", "--porcelain=v1", "--untracked-files=all")
        diff = self._git_bytes("diff", "--binary", "HEAD")
        diff_hash = hashlib.sha256(diff).hexdigest()
        command = shlex.join(self.config.argv)
        output_directory = self._resolve_path(self.config.output_directory, require_exists=False)

        checkpoint_exists, checkpoint_path, checkpoint_sha = self._checkpoint_evidence(collected_at)
        python_value, cuda_value, pytorch_value = self._environment_values()
        data_fingerprint = self._data_fingerprint(collected_at)
        hardware_fingerprint = self._hardware_fingerprint(collected_at)
        environment_lock = self._environment_lock_fingerprint()
        environment_fingerprint = self._field(
            stable_execution_hash(
                {
                    "python": python_value,
                    "cuda": cuda_value,
                    "pytorch": pytorch_value,
                    "lock_sha256": environment_lock,
                }
            ),
            "runtime versions and optional environment lock",
            collected_at,
        )

        return ExecutionObservationSnapshot(
            configuration=document,
            local_attestation=LocalAttestation(
                working_tree_clean=self._field(
                    not bool(status), "git status --porcelain", collected_at
                ),
                git_branch=self._field(branch, "git rev-parse --abbrev-ref HEAD", collected_at),
                git_commit=self._field(commit, "git rev-parse HEAD", collected_at),
                run_command=self._field(command, "observer argv", collected_at),
                output_directory_exists=self._field(
                    output_directory.exists(), "local filesystem", collected_at
                ),
                checkpoint_exists=checkpoint_exists,
                checkpoint_path=checkpoint_path,
                config_sha256=self._field(
                    config_hash, self._display_path(config_path), collected_at
                ),
                git_diff_sha256=self._field(diff_hash, "git diff --binary HEAD", collected_at),
                environment=LocalEnvironment(
                    python=self._field(python_value, "python runtime probe", collected_at),
                    cuda=self._optional_field(
                        cuda_value, "PyTorch CUDA runtime probe", collected_at
                    ),
                    pytorch=self._optional_field(
                        pytorch_value, "PyTorch version probe", collected_at
                    ),
                ),
            ),
            argv=self._field(list(self.config.argv), "observer process argv", collected_at),
            dataset=self._field(self.config.dataset, "Manifest expected dataset", collected_at),
            protocol=self._field(self.config.protocol, "Manifest expected protocol", collected_at),
            checkpoint_sha256=checkpoint_sha,
            data_fingerprint=data_fingerprint,
            environment_fingerprint=environment_fingerprint,
            hardware_fingerprint=hardware_fingerprint,
        )

    def resolve_explicit_file(self, path: Path) -> Path:
        """供恢复参数复用同一 allowlist 和 symlink 边界。"""

        return self._resolve_file(path)

    def display_path(self, path: Path) -> str:
        return self._display_path(path)

    def _checkpoint_evidence(
        self, collected_at: datetime
    ) -> tuple[FieldEvidence, FieldEvidence, FieldEvidence | None]:
        if self.config.input_checkpoint is None:
            reason = "本次执行未声明输入 checkpoint"
            return (
                self._not_applicable("local filesystem", reason, collected_at),
                self._not_applicable("observer arguments", reason, collected_at),
                None,
            )
        path = self._resolve_file(self.config.input_checkpoint)
        digest, _ = _sha256_file(path, maximum=MAX_CHECKPOINT_BYTES)
        return (
            self._field(True, "local filesystem", collected_at),
            self._field(str(self.config.input_checkpoint), "observer arguments", collected_at),
            self._field(digest, self._display_path(path), collected_at),
        )

    def _data_fingerprint(self, collected_at: datetime) -> FieldEvidence | None:
        if not self.config.data_files:
            return None
        if len(self.config.data_files) > MAX_DATA_FILES:
            raise CollectionError(f"--data-file 最多允许 {MAX_DATA_FILES} 个")
        entries: list[dict[str, object]] = []
        for configured in self.config.data_files:
            path = self._resolve_file(configured)
            digest, size = _sha256_file(path, maximum=MAX_DATA_FILE_BYTES)
            entries.append({"path": self._display_path(path), "size": size, "sha256": digest})
        entries.sort(key=lambda item: str(item["path"]))
        return self._field(
            stable_execution_hash(entries),
            f"explicit data file manifest ({len(entries)} files)",
            collected_at,
        )

    def _hardware_fingerprint(self, collected_at: datetime) -> FieldEvidence:
        value: dict[str, Any] = {
            "system": platform.system(),
            "machine": platform.machine(),
            "cpu_model": platform.processor() or "unknown",
            "cpu_count": os.cpu_count(),
        }
        executable = shutil.which("nvidia-smi")
        if executable:
            result = self._run_probe(
                [
                    executable,
                    "--query-gpu=name,memory.total",
                    "--format=csv,noheader,nounits",
                ]
            )
            if result:
                value["gpus"] = [line.strip() for line in result.splitlines() if line.strip()]
        return self._field(value, "platform + nvidia-smi without serial identifiers", collected_at)

    def _environment_values(self) -> tuple[str, str | None, str | None]:
        executable = self._command_python()
        version = self._run_probe([executable, "--version"]) or platform.python_version()
        probe = self._run_probe(
            [
                executable,
                "-c",
                "import json;\n"
                "try:\n"
                " import torch; print(json.dumps({"
                "'torch':torch.__version__,'cuda':torch.version.cuda}))\n"
                "except Exception:\n"
                " print(json.dumps({'torch':None,'cuda':None}))",
            ]
        )
        try:
            parsed = json.loads(probe) if probe else {}
        except json.JSONDecodeError:
            parsed = {}
        return version.strip().removeprefix("Python "), parsed.get("cuda"), parsed.get("torch")

    def _environment_lock_fingerprint(self) -> str | None:
        if self.config.environment_file is None:
            return None
        path = self._resolve_file(self.config.environment_file)
        digest, _ = _sha256_file(path, maximum=MAX_DATA_FILE_BYTES)
        return digest

    def _command_python(self) -> str:
        first = self.config.argv[0]
        name = Path(first).name.lower()
        if name.startswith("python"):
            return shutil.which(first) or first
        return sys.executable

    def _git_text(self, *args: str) -> str:
        value = self._git_bytes(*args).decode("utf-8", errors="strict").strip()
        if not value:
            raise CollectionError(f"Git 命令没有返回必要信息: {' '.join(args)}")
        return value

    def _git_bytes(self, *args: str) -> bytes:
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=self.workspace,
                capture_output=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CollectionError("无法采集 Git 执行身份") from exc
        if result.returncode != 0:
            raise CollectionError("workspace 不是可读取的 Git 工作区")
        if len(result.stdout) > MAX_DATA_FILE_BYTES:
            raise CollectionError("Git diff/status 输出超过安全上限")
        return result.stdout

    @staticmethod
    def _run_probe(argv: list[str]) -> str:
        try:
            result = subprocess.run(argv, capture_output=True, check=False, timeout=10, text=True)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        output = (result.stdout or result.stderr).strip()
        return output[:MAX_PROBE_OUTPUT_BYTES] if result.returncode == 0 else ""

    def _resolve_file(self, configured: Path) -> Path:
        path = self._resolve_path(configured, require_exists=True)
        if not path.is_file():
            raise CollectionError(f"采集路径必须是普通文件: {configured}")
        return path

    def _resolve_path(self, configured: Path, *, require_exists: bool) -> Path:
        candidate = configured.expanduser()
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        try:
            resolved = candidate.resolve(strict=require_exists)
        except OSError as exc:
            raise CollectionError(f"采集路径不存在或不可读取: {configured}") from exc
        if not any(resolved == root or root in resolved.parents for root in self.allowed_roots):
            raise CollectionError(f"采集路径超出 workspace/allowlist: {configured}")
        return resolved

    def _display_path(self, path: Path) -> str:
        try:
            value = path.relative_to(self.workspace).as_posix()
        except ValueError:
            value = path.as_posix()
        if len(value) > 400:
            raise CollectionError("采集路径超过可审计长度上限")
        return value

    @staticmethod
    def _validate_argv(argv: tuple[str, ...]) -> None:
        if not argv:
            raise CollectionError("必须在 -- 后提供实际运行命令")
        for item in argv:
            option = item.split("=", 1)[0]
            if SENSITIVE_OPTION.search(option):
                raise CollectionError("运行命令包含疑似秘密参数名，请改用环境变量或受控文件")

    @staticmethod
    def _field(value: object, source: str, collected_at: datetime) -> FieldEvidence:
        return FieldEvidence(
            value=value,
            evidence_type=EvidenceType.LOCAL_ATTESTED,
            source=source,
            collected_at=collected_at,
            collection_tool=f"{TOOL_NAME}/{TOOL_VERSION}",
            provenance=MaterialProvenance(classification=MaterialOrigin.CURRENT_RUN),
        )

    @classmethod
    def _optional_field(
        cls, value: object | None, source: str, collected_at: datetime
    ) -> FieldEvidence:
        if value is None:
            return cls._not_applicable(source, "当前运行环境不提供该组件", collected_at)
        return cls._field(value, source, collected_at)

    @staticmethod
    def _not_applicable(source: str, reason: str, collected_at: datetime) -> FieldEvidence:
        return FieldEvidence(
            value=None,
            evidence_type=EvidenceType.LOCAL_ATTESTED,
            source=source,
            collected_at=collected_at,
            collection_tool=f"{TOOL_NAME}/{TOOL_VERSION}",
            applicability=EvidenceApplicability.NOT_APPLICABLE,
            not_applicable_reason=reason,
            provenance=MaterialProvenance(classification=MaterialOrigin.CURRENT_RUN),
        )
