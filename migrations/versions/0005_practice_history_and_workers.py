"""Keep original questions and review decisions, track live consumers."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "worker_signals",
        sa.Column("worker_id", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), primary_key=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "practice_versions",
        sa.Column("digest", sa.String(), primary_key=True),
        sa.Column("unit_id", sa.String(), sa.ForeignKey("generation_units.id"), nullable=False, index=True),
        sa.Column("package", sa.Text(), nullable=False),
    )
    op.create_table(
        "review_decisions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("unit_id", sa.String(), sa.ForeignKey("generation_units.id"), nullable=False, index=True),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("decision", sa.String(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("review_decisions")
    op.drop_table("practice_versions")
    op.drop_table("worker_signals")
