"""bind fixed-version artifacts and submissions to execution attempts

Revision ID: 20260805_33
Revises: 20260805_32
Create Date: 2026-08-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260805_33"
down_revision: str | Sequence[str] | None = "20260805_32"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("experiment_submissions") as batch:
        batch.add_column(sa.Column("execution_run_id", sa.Uuid()))
        batch.add_column(sa.Column("execution_attempt_id", sa.Uuid()))
        batch.create_foreign_key(
            op.f("fk_experiment_submissions_execution_run_id_execution_runs"),
            "execution_runs",
            ["execution_run_id"],
            ["id"],
        )
        batch.create_foreign_key(
            op.f("fk_experiment_submissions_execution_attempt_id_execution_attempts"),
            "execution_attempts",
            ["execution_attempt_id"],
            ["id"],
        )
        batch.create_check_constraint(
            op.f("ck_experiment_submissions_submission_execution_trace_pair"),
            "(execution_run_id IS NULL AND execution_attempt_id IS NULL) OR "
            "(execution_run_id IS NOT NULL AND execution_attempt_id IS NOT NULL)",
        )
        batch.create_unique_constraint(
            "uq_experiment_submissions_execution_attempt", ["execution_attempt_id"]
        )

    with op.batch_alter_table("artifacts") as batch:
        batch.alter_column("submission_id", existing_type=sa.Uuid(), nullable=True)
        batch.add_column(sa.Column("execution_attempt_id", sa.Uuid()))
        batch.add_column(
            sa.Column("capture_metadata", sa.JSON(), server_default="{}", nullable=False)
        )
        batch.create_foreign_key(
            op.f("fk_artifacts_execution_attempt_id_execution_attempts"),
            "execution_attempts",
            ["execution_attempt_id"],
            ["id"],
        )
        batch.create_check_constraint(
            op.f("ck_artifacts_artifact_parent_required"),
            "submission_id IS NOT NULL OR execution_attempt_id IS NOT NULL",
        )
        batch.create_unique_constraint(
            "uq_artifacts_execution_attempt_filename", ["execution_attempt_id", "filename"]
        )
        batch.create_index(
            "ix_artifact_execution_attempt_type", ["execution_attempt_id", "artifact_type"]
        )


def downgrade() -> None:
    connection = op.get_bind()
    execution_artifacts = connection.execute(
        sa.text("SELECT count(*) FROM artifacts WHERE execution_attempt_id IS NOT NULL")
    ).scalar_one()
    execution_submissions = connection.execute(
        sa.text(
            "SELECT count(*) FROM experiment_submissions "
            "WHERE execution_run_id IS NOT NULL OR execution_attempt_id IS NOT NULL"
        )
    ).scalar_one()
    if execution_artifacts or execution_submissions:
        raise RuntimeError("存在执行期 Artifact 或执行绑定 Submission，拒绝破坏性降级 revision 33")

    with op.batch_alter_table("artifacts") as batch:
        batch.drop_index("ix_artifact_execution_attempt_type")
        batch.drop_constraint("uq_artifacts_execution_attempt_filename", type_="unique")
        batch.drop_constraint(op.f("ck_artifacts_artifact_parent_required"), type_="check")
        batch.drop_constraint(
            op.f("fk_artifacts_execution_attempt_id_execution_attempts"), type_="foreignkey"
        )
        batch.drop_column("capture_metadata")
        batch.drop_column("execution_attempt_id")
        batch.alter_column("submission_id", existing_type=sa.Uuid(), nullable=False)

    with op.batch_alter_table("experiment_submissions") as batch:
        batch.drop_constraint("uq_experiment_submissions_execution_attempt", type_="unique")
        batch.drop_constraint(
            op.f("ck_experiment_submissions_submission_execution_trace_pair"), type_="check"
        )
        batch.drop_constraint(
            op.f("fk_experiment_submissions_execution_attempt_id_execution_attempts"),
            type_="foreignkey",
        )
        batch.drop_constraint(
            op.f("fk_experiment_submissions_execution_run_id_execution_runs"),
            type_="foreignkey",
        )
        batch.drop_column("execution_attempt_id")
        batch.drop_column("execution_run_id")
