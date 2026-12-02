"""Void security scans that read nothing.

Before 2026-12-02 an unreachable cluster produced an empty inventory that was
scored 100 and recorded as an ``ok`` scan. That row then counted as the
baseline, so the first real scan would have raised every finding as a "New
exposure" alert. A real cluster always yields at least one finding (kube-system
alone has workloads without limits), so an ``ok`` scan with nothing opened,
nothing resolved and a perfect score is one of those; mark it as an error. If a
genuinely clean scan is caught, the only effect is that the next scan becomes a
quiet baseline.

Revision ID: 0038_security_void_empty_scans
Revises: 0037_security
"""

from alembic import op

revision = "0038_security_void_empty_scans"
down_revision = "0037_security"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE security_scans
           SET status = 'error',
               error = 'voided: the cluster could not be read, so this scan scored an empty inventory'
         WHERE status = 'ok' AND score = 100 AND opened = 0 AND resolved = 0
           AND NOT EXISTS (
               SELECT 1 FROM security_findings f
                WHERE f.tenant_id = security_scans.tenant_id
                  AND f.cluster = security_scans.cluster)
        """
    )


def downgrade() -> None:
    pass
