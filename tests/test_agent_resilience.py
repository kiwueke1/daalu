"""The infra agent must not lose alerts to a list-shaped triage answer or to
Redis not being up yet when its pod starts."""

from __future__ import annotations

import asyncio

import pytest

from daalu_automation.core import agents as agents_mod
from daalu_automation.core.agents import Agent, AgentDescriptor
from daalu_automation.modules.infra.agent import _as_text


def test_as_text_flattens_list_answers():
    assert _as_text(["Check pod events", "- Fix the image tag", ""]) == (
        "- Check pod events\n- Fix the image tag"
    )
    assert _as_text("already text") == "already text"
    assert _as_text(None) == ""


class _Probe(Agent):
    descriptor = AgentDescriptor(
        name="probe", module="infra", description="test", subscribed_event_types=["*"]
    )

    async def handle(self, event):  # pragma: no cover - never reached
        pass


@pytest.mark.asyncio
async def test_run_forever_reconnects_after_subscribe_fails(monkeypatch):
    calls = 0
    reconnected = asyncio.Event()

    async def flaky_subscribe(consumer, **_kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionRefusedError("redis not up yet")
        reconnected.set()
        await asyncio.Event().wait()  # park like a blocking XREADGROUP
        yield  # pragma: no cover

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(agents_mod, "subscribe", flaky_subscribe)
    monkeypatch.setattr(agents_mod.asyncio, "sleep", no_sleep)
    task = asyncio.create_task(_Probe().run_forever())
    await asyncio.wait_for(reconnected.wait(), timeout=2)
    assert calls == 2 and not task.done()
    task.cancel()


# ── every agent sees every event ────────────────────────────────────────


@pytest.mark.asyncio
async def test_each_agent_gets_its_own_group_seeded_past_history(monkeypatch):
    """Agents used to share one consumer group, so Redis split the stream
    between them: the security agent took half the infra.alert.* events and
    dropped them (a cleared alert never resolved). Each agent now has its own
    group, which starts where the shared group had got to, not at 0."""
    import uuid as _uuid

    import redis.asyncio as aioredis

    from daalu_automation.config import get_settings
    from daalu_automation.core import events as events_mod

    try:
        r = aioredis.from_url("redis://localhost:6380/0")
        await r.ping()
    except Exception:  # pragma: no cover - local Redis not running
        pytest.skip("needs Redis on :6380")
    key = f"test.events.{_uuid.uuid4().hex[:8]}"
    settings = get_settings()
    monkeypatch.setattr(settings, "event_stream_key", key)

    async def _get():
        return r

    monkeypatch.setattr(events_mod, "_get_redis", _get)
    base = settings.event_stream_group
    # History the shared group has already consumed.
    old_id = await r.xadd(key, {"x": "old"})
    await r.xgroup_create(key, base, id=old_id)
    new_id = (await r.xadd(key, {"x": "new"})).decode()

    seen: dict[str, list[str]] = {}

    async def first(name: str) -> None:
        agen = events_mod.subscribe(
            f"{name}-1", group=f"{base}.{name}", seed_from_group=base, block_ms=200,
        )
        try:
            stream_id, _env = await asyncio.wait_for(agen.__anext__(), timeout=3)
        except Exception:  # EventEnvelope parse of the bare test entry
            stream_id = None
        seen[name] = [stream_id]

    # Patch the envelope parser so bare test entries parse.
    monkeypatch.setattr(events_mod.EventEnvelope, "from_redis", staticmethod(lambda f: f))
    await asyncio.gather(first("infra-agent"), first("security-agent"))
    try:
        ids = {k: (v[0].decode() if isinstance(v[0], bytes) else v[0]) for k, v in seen.items()}
        assert ids == {"infra-agent": new_id, "security-agent": new_id}
    finally:
        await r.delete(key)
        await r.aclose()
