"""Security posture: scans and the findings they produce.

A scan reads one cluster's objects and runs the posture checks in
``modules/security/checks.py``. Each failing check is a *finding*, keyed by a
stable fingerprint (check + cluster + resource) so a finding that is still
there on the next scan is the same row (``last_seen_at`` moves), and one that
is gone is marked ``resolved``.

Runtime detections (Falco, a new cluster-admin binding) are not stored here:
they are Alerts with ``module="security"`` so they get dedup, investigation,
approvals and audit for free.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from daalu_automation.database import Base
from daalu_automation.models._mixins import (
    TenantScopedMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)

# Plain strings (not DB enums) so adding a severity or status needs no migration.
SEVERITIES = ("low", "medium", "high", "critical")
FINDING_STATUSES = ("open", "resolved", "accepted")


class SecurityScan(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "security_scans"

    cluster: Mapped[str] = mapped_column(String(128), default="", nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 0-100, 100 = no open findings. See modules/security/checks.score().
    score: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    counts: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    opened: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    resolved: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str] = mapped_column(Text, default="", nullable=False)


class SecurityFinding(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "security_findings"
    __table_args__ = (
        UniqueConstraint("tenant_id", "fingerprint", name="uq_security_finding_fingerprint"),
    )

    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    cluster: Mapped[str] = mapped_column(String(128), default="", nullable=False, index=True)
    check_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    resource_kind: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    namespace: Mapped[str] = mapped_column(String(253), default="", nullable=False)
    name: Mapped[str] = mapped_column(String(253), default="", nullable=False)
    detail: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # Why it matters + what to do, for a human.
    remediation: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # Machine fix: {"tool": "...", "input": {...}} for a gated write tool, or {}.
    fix: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    # MITRE ATT&CK technique ids, e.g. ["T1611"].
    mitre: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    cis: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    # True for kube-system & co: scored, but never raised as an alert.
    system: Mapped[bool] = mapped_column(default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="open", nullable=False, index=True)
    status_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The security alert raised for it (critical/high, non-system), if any.
    alert_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
