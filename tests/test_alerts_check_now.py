"""POST /alerts/check — the Alerts page's "Check for alerts now" button.

It runs the Prometheus ingest for the caller's tenant on demand instead of
waiting for the beat task, and says plainly when there is no Prometheus.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.conftest import auth_headers


@pytest.mark.asyncio
async def test_check_now_without_prometheus_is_409(client, seeded, monkeypatch):
    async def _cfg(db, tenant_id):
        return SimpleNamespace(prometheus_url="")

    monkeypatch.setattr("daalu_automation.core.tenant_settings.get_tenant_config", _cfg)
    r = await client.post("/api/v1/alerts/check", headers=auth_headers(seeded.token_a))
    assert r.status_code == 409
    assert "Prometheus" in r.json()["detail"]


@pytest.mark.asyncio
async def test_check_now_ingests_for_caller_tenant(client, seeded, monkeypatch):
    calls = []

    async def _cfg(db, tenant_id):
        return SimpleNamespace(prometheus_url="http://prom:9090")

    class _Adapter:
        async def ingest(self, tenant_id):
            calls.append(tenant_id)
            return 3

    monkeypatch.setattr("daalu_automation.core.tenant_settings.get_tenant_config", _cfg)
    monkeypatch.setattr(
        "daalu_automation.core.integrations.get_integration", lambda provider: _Adapter()
    )
    r = await client.post("/api/v1/alerts/check", headers=auth_headers(seeded.token_a))
    assert r.status_code == 200, r.text
    assert r.json()["firing"] == 3
    assert [str(t) for t in calls] == [str(seeded.tenant_a_id)]
