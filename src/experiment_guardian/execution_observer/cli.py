"""`experiment-guardian-run` 命令行入口。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from experiment_guardian.execution_observer.client import ObserverApiError
from experiment_guardian.execution_observer.collector import CollectionError, CollectorConfig
from experiment_guardian.execution_observer.runner import (
    ObserverRunError,
    ObserverRunner,
    StartOptions,
)
from experiment_guardian.execution_observer.state import default_state_root


def _positive_interval(value: str) -> float:
    parsed = float(value)
    if parsed < 1 or parsed > 3600:
        raise argparse.ArgumentTypeError("间隔必须在 1 到 3600 秒之间")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="experiment-guardian-run")
    subparsers = parser.add_subparsers(dest="action", required=True)

    start = subparsers.add_parser("start", help="核对通过后包装启动一个本地进程")
    start.add_argument(
        "--api-url", default=os.getenv("EXPERIMENT_GUARDIAN_API_URL", "http://127.0.0.1:8000")
    )
    start.add_argument("--project-id", required=True)
    source = start.add_mutually_exclusive_group(required=True)
    source.add_argument("--manifest-id")
    source.add_argument("--execution-run-id")
    start.add_argument("--workspace", type=Path, required=True)
    start.add_argument("--config", type=Path, required=True)
    start.add_argument("--output-directory", type=Path, required=True)
    start.add_argument("--dataset", required=True)
    start.add_argument("--protocol", required=True)
    start.add_argument("--data-file", type=Path, action="append", default=[])
    start.add_argument("--input-checkpoint", type=Path)
    start.add_argument("--environment-file", type=Path)
    start.add_argument("--allow-path", type=Path, action="append", default=[])
    start.add_argument("--capture-result", type=Path)
    start.add_argument("--capture-log", type=Path, action="append", default=[])
    start.add_argument("--capture-metrics", type=Path, action="append", default=[])
    start.add_argument(
        "--prepare-submission",
        action="store_true",
        help="执行终态且材料固定版本后创建 Submission 草稿；不会自动 finalize 或确认",
    )
    start.add_argument("--resume-from-attempt-id")
    start.add_argument("--resume-checkpoint", type=Path)
    start.add_argument("--retry-reason")
    start.add_argument("--deviation-explanation")
    start.add_argument("--heartbeat-interval", type=_positive_interval, default=30.0)
    start.add_argument("--checkpoint-interval", type=_positive_interval, default=60.0)
    start.add_argument("--state-dir", type=Path, default=default_state_root())
    start.add_argument("command", nargs=argparse.REMAINDER)

    continuation = subparsers.add_parser("continue", help="为等待说明的 Attempt 补充说明并启动")
    continuation.add_argument("--state", type=Path, required=True)
    continuation.add_argument("--deviation-explanation", required=True)
    continuation.add_argument("--heartbeat-interval", type=_positive_interval, default=30.0)
    continuation.add_argument("--checkpoint-interval", type=_positive_interval, default=60.0)

    sync = subparsers.add_parser("sync", help="网络恢复后重放未发送的 checkpoint/终态")
    sync.add_argument("--state", type=Path, required=True)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    api_token = os.getenv("EXPERIMENT_GUARDIAN_API_TOKEN", "").strip()
    if not api_token:
        print(
            json.dumps({"error": "缺少 EXPERIMENT_GUARDIAN_API_TOKEN"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    runner = ObserverRunner()
    try:
        if args.action == "start":
            command = list(args.command)
            if command and command[0] == "--":
                command.pop(0)
            options = StartOptions(
                api_url=args.api_url,
                api_token=api_token,
                project_id=args.project_id,
                manifest_id=args.manifest_id,
                execution_run_id=args.execution_run_id,
                collector=CollectorConfig(
                    workspace=args.workspace,
                    config_path=args.config,
                    output_directory=args.output_directory,
                    argv=tuple(command),
                    dataset=args.dataset,
                    protocol=args.protocol,
                    data_files=tuple(args.data_file),
                    input_checkpoint=args.input_checkpoint,
                    environment_file=args.environment_file,
                    allow_paths=tuple(args.allow_path),
                    capture_result=args.capture_result,
                    capture_logs=tuple(args.capture_log),
                    capture_metrics=tuple(args.capture_metrics),
                    prepare_submission=args.prepare_submission,
                ),
                state_root=args.state_dir,
                resume_from_attempt_id=args.resume_from_attempt_id,
                resume_checkpoint=args.resume_checkpoint,
                retry_reason=args.retry_reason,
                deviation_explanation=args.deviation_explanation,
                heartbeat_interval=args.heartbeat_interval,
                checkpoint_interval=args.checkpoint_interval,
            )
            return runner.start(options)
        if args.action == "continue":
            return runner.continue_start(
                state_path=args.state,
                api_token=api_token,
                deviation_explanation=args.deviation_explanation,
                heartbeat_interval=args.heartbeat_interval,
                checkpoint_interval=args.checkpoint_interval,
            )
        completed = runner.sync(state_path=args.state, api_token=api_token)
        print(json.dumps({"synced": completed, "state": str(args.state)}, ensure_ascii=False))
        return 0 if completed else 1
    except (CollectionError, ObserverApiError, ObserverRunError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
