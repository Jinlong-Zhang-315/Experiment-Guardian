"""add execution observer checkpoints

Revision ID: 20260805_32
Revises: 20260805_31
Create Date: 2026-08-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260805_32"
down_revision: str | Sequence[str] | None = "20260805_31"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("execution_attempts") as batch:
        batch.add_column(
            sa.Column(
                "last_checkpoint_sequence", sa.Integer(), server_default="0", nullable=False
            )
        )
        batch.add_column(sa.Column("last_checkpoint_request_hash", sa.String(64)))
        batch.add_column(sa.Column("last_checkpoint_observed_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("last_checkpoint_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("latest_checkpoint_snapshot", sa.JSON()))
        batch.add_column(sa.Column("latest_checkpoint_snapshot_hash", sa.String(64)))
        batch.add_column(sa.Column("latest_checkpoint_conformance_status", sa.String(32)))
        batch.add_column(sa.Column("latest_checkpoint_conformance_report", sa.JSON()))
        batch.add_column(
            sa.Column(
                "critical_deviation_detected",
                sa.Boolean(),
                server_default=sa.false(),
                nullable=False,
            )
        )
        batch.add_column(sa.Column("first_critical_deviation_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("observer_session_id", sa.Uuid()))
        batch.add_column(sa.Column("observer_tool", sa.String(100)))
        batch.add_column(sa.Column("observer_version", sa.String(50)))
        batch.create_check_constraint(
            op.f("ck_execution_attempts_execution_attempt_checkpoint_sequence_nonnegative"),
            "last_checkpoint_sequence >= 0",
        )
        batch.create_check_constraint(
            op.f("ck_execution_attempts_execution_attempt_checkpoint_conformance_valid"),
            "latest_checkpoint_conformance_status IS NULL OR "
            "latest_checkpoint_conformance_status IN "
            "('CONSISTENT', 'NON_CRITICAL_CHANGE', 'NEEDS_EXPLANATION', "
            "'CRITICAL_DEVIATION')",
        )


def downgrade() -> None:
    connection = op.get_bind()
    count = connection.execute(
        sa.text(
            "SELECT count(*) FROM execution_attempts "
            "WHERE last_checkpoint_sequence > 0 OR critical_deviation_detected = true"
        )
    ).scalar_one()
    if count:
        raise RuntimeError("存在执行期 checkpoint 证据，拒绝破坏性降级 revision 32")
    with op.batch_alter_table("execution_attempts") as batch:
        batch.drop_constraint(
            op.f("ck_execution_attempts_execution_attempt_checkpoint_conformance_valid"),
            type_="check",
        )
        batch.drop_constraint(
            op.f("ck_execution_attempts_execution_attempt_checkpoint_sequence_nonnegative"),
            type_="check",
        )
        for name in (
            "observer_version",
            "observer_tool",
            "observer_session_id",
            "first_critical_deviation_at",
            "critical_deviation_detected",
            "latest_checkpoint_conformance_report",
            "latest_checkpoint_conformance_status",
            "latest_checkpoint_snapshot_hash",
            "latest_checkpoint_snapshot",
            "last_checkpoint_at",
            "last_checkpoint_observed_at",
            "last_checkpoint_request_hash",
            "last_checkpoint_sequence",
        ):
            batch.drop_column(name)
