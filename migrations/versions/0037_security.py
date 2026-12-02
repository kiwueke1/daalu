"""Security posture: scans and findings.

Backs the security module (docs: plans/security). Runtime detections are
alerts with ``module='security'``, so they need no table.

Revision ID: 0037_security
Revises: 0036_maturity_four_levels
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0037_security"
down_revision = "0036_maturity_four_levels"
branch_labels = None
depends_on = None

_UUID = postgresql.UUID(as_uuid=True)


def _base_cols() -> list[sa.Column]:
    return [
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "tenant_id", _UUID,
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False, index=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "security_scans",
        *_base_cols(),
        sa.Column("cluster", sa.String(128), nullable=False, server_default="", index=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="running"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("score", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("counts", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("opened", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("resolved", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
    )
    op.create_table(
        "security_findings",
        *_base_cols(),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("cluster", sa.String(128), nullable=False, server_default="", index=True),
        sa.Column("check_id", sa.String(64), nullable=False, index=True),
        sa.Column("severity", sa.String(16), nullable=False, index=True),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("resource_kind", sa.String(64), nullable=False, server_default=""),
        sa.Column("namespace", sa.String(253), nullable=False, server_default=""),
        sa.Column("name", sa.String(253), nullable=False, server_default=""),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.Column("remediation", sa.Text(), nullable=False, server_default=""),
        sa.Column("fix", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("mitre", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("cis", sa.String(32), nullable=False, server_default=""),
        sa.Column("system", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(16), nullable=False, server_default="open", index=True),
        sa.Column("status_reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("alert_id", _UUID),
        sa.UniqueConstraint("tenant_id", "fingerprint", name="uq_security_finding_fingerprint"),
    )


def downgrade() -> None:
    op.drop_table("security_findings")
    op.drop_table("security_scans")
