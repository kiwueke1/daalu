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

    async def flaky_subscribe(consumer):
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
