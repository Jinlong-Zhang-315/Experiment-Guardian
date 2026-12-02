"""add governed execution runs and attempts

Revision ID: 20260805_31
Revises: 20260802_30
Create Date: 2026-08-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260805_31"
down_revision: str | Sequence[str] | None = "20260802_30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "execution_runs",
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("run_manifest_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("current_generation", sa.Integer(), nullable=False),
        sa.Column("expected_snapshot", sa.JSON(), nullable=False),
        sa.Column("expected_snapshot_hash", sa.String(length=64), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "current_generation >= 0",
            name=op.f("ck_execution_runs_execution_run_generation_nonnegative"),
        ),
        sa.CheckConstraint(
            "status IN ('READY', 'AWAITING_EXPLANATION', 'RUNNING', 'RETRY_PENDING', "
            "'SUCCEEDED', 'FAILED', 'TERMINATED', 'BLOCKED')",
            name=op.f("ck_execution_runs_execution_run_status_valid"),
        ),
        sa.CheckConstraint(
            "length(expected_snapshot_hash) = 64",
            name=op.f("ck_execution_runs_execution_run_expected_hash_length"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_execution_runs_created_by_users")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.id"], name=op.f("fk_execution_runs_project_id_projects")
        ),
        sa.ForeignKeyConstraint(
            ["run_manifest_id"],
            ["run_manifests.id"],
            name=op.f("fk_execution_runs_run_manifest_id_run_manifests"),
        ),
        sa.ForeignKeyConstraint(
            ["team_id"], ["teams.id"], name=op.f("fk_execution_runs_team_id_teams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_execution_runs")),
        sa.UniqueConstraint(
            "created_by", "idempotency_key", name="uq_execution_runs_creator_idempotency"
        ),
    )
    op.create_index(
        "ix_execution_runs_project_updated", "execution_runs", ["project_id", "updated_at"]
    )
    op.create_index(
        "ix_execution_runs_manifest_created", "execution_runs", ["run_manifest_id", "created_at"]
    )

    op.create_table(
        "execution_attempts",
        sa.Column("execution_run_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("start_snapshot", sa.JSON(), nullable=True),
        sa.Column("start_snapshot_hash", sa.String(length=64), nullable=True),
        sa.Column("final_snapshot", sa.JSON(), nullable=True),
        sa.Column("final_snapshot_hash", sa.String(length=64), nullable=True),
        sa.Column("start_conformance_status", sa.String(length=32), nullable=True),
        sa.Column("start_conformance_report", sa.JSON(), nullable=True),
        sa.Column("final_conformance_status", sa.String(length=32), nullable=True),
        sa.Column("final_conformance_report", sa.JSON(), nullable=True),
        sa.Column("deviation_explanation", sa.Text(), nullable=True),
        sa.Column("resume_from_attempt_id", sa.Uuid(), nullable=True),
        sa.Column("resume_checkpoint_sha256", sa.String(length=64), nullable=True),
        sa.Column("retry_reason", sa.Text(), nullable=True),
        sa.Column("last_heartbeat_sequence", sa.Integer(), nullable=False),
        sa.Column("last_heartbeat_request_hash", sa.String(length=64), nullable=True),
        sa.Column("last_heartbeat_observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("retry_planned", sa.Boolean(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "attempt_number >= 1",
            name=op.f("ck_execution_attempts_execution_attempt_number_positive"),
        ),
        sa.CheckConstraint(
            "generation >= 1",
            name=op.f("ck_execution_attempts_execution_attempt_generation_positive"),
        ),
        sa.CheckConstraint(
            "last_heartbeat_sequence >= 0",
            name=op.f("ck_execution_attempts_execution_attempt_heartbeat_sequence_nonnegative"),
        ),
        sa.CheckConstraint(
            "status IN ('CREATED', 'AWAITING_EXPLANATION', 'RUNNING', 'SUCCEEDED', "
            "'FAILED', 'TERMINATED', 'LOST', 'BLOCKED')",
            name=op.f("ck_execution_attempts_execution_attempt_status_valid"),
        ),
        sa.CheckConstraint(
            "start_conformance_status IS NULL OR start_conformance_status IN "
            "('CONSISTENT', 'NON_CRITICAL_CHANGE', 'NEEDS_EXPLANATION', "
            "'CRITICAL_DEVIATION')",
            name=op.f("ck_execution_attempts_execution_attempt_start_conformance_valid"),
        ),
        sa.CheckConstraint(
            "final_conformance_status IS NULL OR final_conformance_status IN "
            "('CONSISTENT', 'NON_CRITICAL_CHANGE', 'NEEDS_EXPLANATION', "
            "'CRITICAL_DEVIATION')",
            name=op.f("ck_execution_attempts_execution_attempt_final_conformance_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_execution_attempts_created_by_users")
        ),
        sa.ForeignKeyConstraint(
            ["execution_run_id"],
            ["execution_runs.id"],
            name=op.f("fk_execution_attempts_execution_run_id_execution_runs"),
        ),
        sa.ForeignKeyConstraint(
            ["resume_from_attempt_id"],
            ["execution_attempts.id"],
            name=op.f("fk_execution_attempts_resume_from_attempt_id_execution_attempts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_execution_attempts")),
        sa.UniqueConstraint(
            "execution_run_id", "attempt_number", name="uq_execution_attempt_run_number"
        ),
        sa.UniqueConstraint(
            "execution_run_id", "generation", name="uq_execution_attempt_run_generation"
        ),
        sa.UniqueConstraint(
            "execution_run_id", "idempotency_key", name="uq_execution_attempt_run_idempotency"
        ),
    )
    op.create_index(
        "ix_execution_attempts_run_created",
        "execution_attempts",
        ["execution_run_id", "created_at"],
    )
    op.create_index(
        "ix_execution_attempts_status_heartbeat",
        "execution_attempts",
        ["status", "last_heartbeat_at"],
    )

    op.create_table(
        "execution_events",
        sa.Column("execution_run_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_id", sa.Uuid(), nullable=True),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("previous_event_hash", sa.String(length=64), nullable=True),
        sa.Column("event_hash", sa.String(length=64), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "sequence >= 1", name=op.f("ck_execution_events_execution_event_sequence_positive")
        ),
        sa.CheckConstraint(
            "generation >= 0",
            name=op.f("ck_execution_events_execution_event_generation_nonnegative"),
        ),
        sa.CheckConstraint(
            "length(event_hash) = 64", name=op.f("ck_execution_events_execution_event_hash_length")
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["execution_attempts.id"],
            name=op.f("fk_execution_events_attempt_id_execution_attempts"),
        ),
        sa.ForeignKeyConstraint(
            ["execution_run_id"],
            ["execution_runs.id"],
            name=op.f("fk_execution_events_execution_run_id_execution_runs"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_execution_events")),
        sa.UniqueConstraint("execution_run_id", "sequence", name="uq_execution_event_run_sequence"),
        sa.UniqueConstraint(
            "execution_run_id", "idempotency_key", name="uq_execution_event_run_idempotency"
        ),
    )
    op.create_index(
        "ix_execution_events_run_created", "execution_events", ["execution_run_id", "created_at"]
    )

    op.create_table(
        "execution_credentials",
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("execution_run_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("issued_to_user_id", sa.Uuid(), nullable=False),
        sa.Column("issued_by", sa.Uuid(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("token_prefix", sa.String(length=16), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("source_auth_method", sa.String(length=32), nullable=False),
        sa.Column("source_credential_id", sa.Uuid(), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("absolute_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_reason", sa.String(length=500), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "generation >= 1",
            name=op.f("ck_execution_credentials_execution_credential_generation_positive"),
        ),
        sa.CheckConstraint(
            "length(token_hash) = 64",
            name=op.f("ck_execution_credentials_execution_credential_token_hash_length"),
        ),
        sa.CheckConstraint(
            "expires_at <= absolute_expires_at",
            name=op.f("ck_execution_credentials_execution_credential_expiry_order"),
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["execution_attempts.id"],
            name=op.f("fk_execution_credentials_attempt_id_execution_attempts"),
        ),
        sa.ForeignKeyConstraint(
            ["execution_run_id"],
            ["execution_runs.id"],
            name=op.f("fk_execution_credentials_execution_run_id_execution_runs"),
        ),
        sa.ForeignKeyConstraint(
            ["issued_by"], ["users.id"], name=op.f("fk_execution_credentials_issued_by_users")
        ),
        sa.ForeignKeyConstraint(
            ["issued_to_user_id"],
            ["users.id"],
            name=op.f("fk_execution_credentials_issued_to_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_execution_credentials_project_id_projects"),
        ),
        sa.ForeignKeyConstraint(
            ["team_id"], ["teams.id"], name=op.f("fk_execution_credentials_team_id_teams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_execution_credentials")),
        sa.UniqueConstraint("token_hash", name="uq_execution_credentials_token_hash"),
    )
    op.create_index(
        "ix_execution_credentials_attempt_active",
        "execution_credentials",
        ["attempt_id", "revoked_at"],
    )


def downgrade() -> None:
    connection = op.get_bind()
    for table in (
        "execution_events",
        "execution_credentials",
        "execution_attempts",
        "execution_runs",
    ):
        count = connection.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one()
        if count:
            raise RuntimeError("存在实际执行审计记录，拒绝破坏性降级 revision 31")
    op.drop_index("ix_execution_credentials_attempt_active", table_name="execution_credentials")
    op.drop_table("execution_credentials")
    op.drop_index("ix_execution_events_run_created", table_name="execution_events")
    op.drop_table("execution_events")
    op.drop_index("ix_execution_attempts_status_heartbeat", table_name="execution_attempts")
    op.drop_index("ix_execution_attempts_run_created", table_name="execution_attempts")
    op.drop_table("execution_attempts")
    op.drop_index("ix_execution_runs_manifest_created", table_name="execution_runs")
    op.drop_index("ix_execution_runs_project_updated", table_name="execution_runs")
    op.drop_table("execution_runs")
