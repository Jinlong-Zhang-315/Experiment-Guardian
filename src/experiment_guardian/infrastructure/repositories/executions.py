"""实际执行记录的 SQLAlchemy 仓储。"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from experiment_guardian.application.errors import ConflictError
from experiment_guardian.domain.execution import stable_execution_hash
from experiment_guardian.infrastructure.models import (
    ExecutionAttempt,
    ExecutionCredential,
    ExecutionEvent,
    ExecutionRun,
)


class SqlAlchemyExecutionRepository:
    @staticmethod
    def get_run(session: Session, run_id: UUID, *, for_update: bool = False) -> ExecutionRun | None:
        statement = select(ExecutionRun).where(ExecutionRun.id == run_id)
        if for_update:
            statement = statement.with_for_update()
        return session.scalar(statement)

    @staticmethod
    def find_run_idempotency(
        session: Session, *, created_by: UUID, idempotency_key: UUID
    ) -> ExecutionRun | None:
        return session.scalar(
            select(ExecutionRun).where(
                ExecutionRun.created_by == created_by,
                ExecutionRun.idempotency_key == idempotency_key,
            )
        )

    @staticmethod
    def list_runs(session: Session, *, project_id: UUID, limit: int) -> list[ExecutionRun]:
        return list(
            session.scalars(
                select(ExecutionRun)
                .where(ExecutionRun.project_id == project_id)
                .order_by(ExecutionRun.created_at.desc(), ExecutionRun.id.desc())
                .limit(limit)
            ).all()
        )

    @staticmethod
    def list_attempts(session: Session, run_id: UUID) -> list[ExecutionAttempt]:
        return list(
            session.scalars(
                select(ExecutionAttempt)
                .where(ExecutionAttempt.execution_run_id == run_id)
                .order_by(ExecutionAttempt.attempt_number)
            ).all()
        )

    @staticmethod
    def get_attempt(
        session: Session, attempt_id: UUID, *, for_update: bool = False
    ) -> ExecutionAttempt | None:
        statement = select(ExecutionAttempt).where(ExecutionAttempt.id == attempt_id)
        if for_update:
            statement = statement.with_for_update()
        return session.scalar(statement)

    @staticmethod
    def find_attempt_idempotency(
        session: Session, *, run_id: UUID, idempotency_key: UUID
    ) -> ExecutionAttempt | None:
        return session.scalar(
            select(ExecutionAttempt).where(
                ExecutionAttempt.execution_run_id == run_id,
                ExecutionAttempt.idempotency_key == idempotency_key,
            )
        )

    @staticmethod
    def latest_attempt(session: Session, run_id: UUID) -> ExecutionAttempt | None:
        return session.scalar(
            select(ExecutionAttempt)
            .where(ExecutionAttempt.execution_run_id == run_id)
            .order_by(ExecutionAttempt.attempt_number.desc())
            .limit(1)
        )

    @staticmethod
    def append_event(
        session: Session,
        *,
        run: ExecutionRun,
        attempt: ExecutionAttempt | None,
        event_type: str,
        payload: dict[str, object],
        idempotency_key: UUID,
        request_hash: str,
    ) -> ExecutionEvent:
        existing = session.scalar(
            select(ExecutionEvent).where(
                ExecutionEvent.execution_run_id == run.id,
                ExecutionEvent.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            if existing.request_hash != request_hash:
                raise ConflictError("相同执行事件幂等键已用于不同请求")
            return existing
        previous = session.scalar(
            select(ExecutionEvent)
            .where(ExecutionEvent.execution_run_id == run.id)
            .order_by(ExecutionEvent.sequence.desc())
            .limit(1)
        )
        sequence = 1 if previous is None else previous.sequence + 1
        previous_hash = None if previous is None else previous.event_hash
        event_hash = stable_execution_hash(
            {
                "execution_run_id": str(run.id),
                "attempt_id": str(attempt.id) if attempt else None,
                "sequence": sequence,
                "generation": attempt.generation if attempt else run.current_generation,
                "event_type": event_type,
                "payload": payload,
                "previous_event_hash": previous_hash,
            }
        )
        event = ExecutionEvent(
            execution_run_id=run.id,
            attempt_id=attempt.id if attempt else None,
            sequence=sequence,
            generation=attempt.generation if attempt else run.current_generation,
            event_type=event_type,
            payload=payload,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            previous_event_hash=previous_hash,
            event_hash=event_hash,
        )
        session.add(event)
        session.flush()
        return event

    @staticmethod
    def event_by_idempotency(
        session: Session, *, run_id: UUID, idempotency_key: UUID
    ) -> ExecutionEvent | None:
        return session.scalar(
            select(ExecutionEvent).where(
                ExecutionEvent.execution_run_id == run_id,
                ExecutionEvent.idempotency_key == idempotency_key,
            )
        )

    @staticmethod
    def list_events(
        session: Session, *, run_id: UUID, after: int = 0, limit: int = 100
    ) -> list[ExecutionEvent]:
        return list(
            session.scalars(
                select(ExecutionEvent)
                .where(
                    ExecutionEvent.execution_run_id == run_id,
                    ExecutionEvent.sequence > after,
                )
                .order_by(ExecutionEvent.sequence)
                .limit(limit)
            ).all()
        )

    @staticmethod
    def active_credential(session: Session, attempt_id: UUID) -> ExecutionCredential | None:
        return session.scalar(
            select(ExecutionCredential)
            .where(
                ExecutionCredential.attempt_id == attempt_id,
                ExecutionCredential.revoked_at.is_(None),
            )
            .order_by(ExecutionCredential.created_at.desc())
            .limit(1)
        )

    @staticmethod
    def credential_by_hash(
        session: Session, token_hash: str, *, for_update: bool = False
    ) -> ExecutionCredential | None:
        statement = select(ExecutionCredential).where(ExecutionCredential.token_hash == token_hash)
        if for_update:
            statement = statement.with_for_update()
        return session.scalar(statement)

    @staticmethod
    def revoke_attempt_credentials(session: Session, *, attempt_id: UUID, reason: str) -> None:
        now = datetime.now(UTC)
        for credential in session.scalars(
            select(ExecutionCredential).where(
                ExecutionCredential.attempt_id == attempt_id,
                ExecutionCredential.revoked_at.is_(None),
            )
        ).all():
            credential.revoked_at = now
            credential.revoke_reason = reason

    @staticmethod
    def next_attempt_number(session: Session, run_id: UUID) -> int:
        current = session.scalar(
            select(func.max(ExecutionAttempt.attempt_number)).where(
                ExecutionAttempt.execution_run_id == run_id
            )
        )
        return int(current or 0) + 1
