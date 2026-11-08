"""pre_gateway_dispatch must see messages that arrive while their session is busy.

A message that lands while the agent is still answering never reaches
``_handle_message``: the adapter parks it and the running turn later consumes
it directly as its next input.  Plugins therefore never saw it — a photo sent
as a file right after another message went to the model instead of the plugin
registered to take it.  The busy path now offers the event to the hook at
ingress, and the hook still fires once per inbound message whichever path the
message takes.
"""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import MessageEvent, MessageType, build_session_key
from gateway.session import SessionSource


def _photo_event(text: str = "") -> MessageEvent:
    return MessageEvent(
        text=text,
        message_type=MessageType.PHOTO,
        message_id="m2",
        media_urls=["/tmp/img_test.heic"],
        media_types=["image/heic"],
        source=SessionSource(
            platform=Platform.TELEGRAM,
            user_id="owner-1",
            chat_id="owner-1",
            user_name="owner",
            chat_type="dm",
        ),
    )


def _counting_hook(results):
    calls = []

    def _hook(name, **kwargs):
        if name == "pre_gateway_dispatch":
            calls.append(kwargs["event"])
            return list(results)
        return []

    return _hook, calls


def _busy_runner():
    """Runner whose session for the event is busy with a running agent."""
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._running_agents = {}
    runner._running_agents_ts = {}
    runner._pending_messages = {}
    runner._busy_ack_ts = {}
    runner._draining = False
    runner._busy_input_mode = "interrupt"
    runner.config = MagicMock()
    runner.session_store = None
    runner.hooks = MagicMock()
    runner.hooks.emit = AsyncMock()
    runner.pairing_store = MagicMock()
    runner._is_user_authorized = lambda source: True

    adapter = MagicMock()
    adapter._pending_messages = {}
    adapter._send_with_retry = AsyncMock()
    adapter.config = MagicMock()
    adapter.config.extra = {}
    runner.adapters = {Platform.TELEGRAM: adapter}

    event = _photo_event()
    session_key = build_session_key(event.source)
    running_agent = MagicMock()
    running_agent.get_activity_summary.return_value = {}
    runner._running_agents[session_key] = running_agent
    runner._running_agents_ts[session_key] = time.time()
    return runner, adapter, running_agent, event, session_key


def _idle_runner():
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True)})
    runner.adapters = {Platform.TELEGRAM: SimpleNamespace(send=AsyncMock())}
    runner.pairing_store = MagicMock()
    runner.pairing_store.is_approved.return_value = False
    runner.pairing_store._is_rate_limited.return_value = False
    runner.session_store = MagicMock()
    runner._running_agents = {}
    runner._update_prompt_pending = {}
    return runner


@pytest.mark.asyncio
async def test_busy_skip_takes_the_message_instead_of_parking_it(monkeypatch):
    """A plugin that takes a message during a busy turn: nothing queued, interrupted or acked."""
    from gateway.run import GatewayRunner

    hook, calls = _counting_hook([{"action": "skip", "reason": "photo-ingest"}])
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", hook)
    runner, adapter, running_agent, event, sk = _busy_runner()

    handled = await GatewayRunner._handle_active_session_busy_message(runner, event, sk)

    assert handled is True
    assert calls == [event]
    assert sk not in adapter._pending_messages
    running_agent.interrupt.assert_not_called()
    adapter._send_with_retry.assert_not_called()


@pytest.mark.asyncio
async def test_busy_no_opinion_parks_the_event_as_before(monkeypatch):
    """No plugin wants it: the event is parked for the next turn exactly as before."""
    from gateway.run import GatewayRunner

    hook, calls = _counting_hook([])
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", hook)
    runner, adapter, _agent, event, sk = _busy_runner()

    handled = await GatewayRunner._handle_active_session_busy_message(runner, event, sk)

    assert handled is True
    assert calls == [event]
    assert sk in adapter._pending_messages


@pytest.mark.asyncio
async def test_busy_rewrite_parks_the_rewritten_text(monkeypatch):
    """A rewrite at ingress is what the next turn receives."""
    from gateway.run import GatewayRunner

    hook, _calls = _counting_hook([{"action": "rewrite", "text": "REWRITTEN"}])
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", hook)
    runner, adapter, _agent, event, sk = _busy_runner()

    await GatewayRunner._handle_active_session_busy_message(runner, event, sk)

    assert event.text == "REWRITTEN"
    assert adapter._pending_messages[sk].text == "REWRITTEN"


@pytest.mark.asyncio
async def test_busy_internal_event_bypasses_the_hook(monkeypatch):
    """Internal synthetic events never go to plugins, busy or not."""
    from gateway.run import GatewayRunner

    hook, calls = _counting_hook([{"action": "skip"}])
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", hook)
    runner, _adapter, _agent, event, sk = _busy_runner()
    event.internal = True

    await GatewayRunner._handle_active_session_busy_message(runner, event, sk)

    assert calls == []


@pytest.mark.asyncio
async def test_parked_event_drained_through_handle_message_is_not_offered_twice(monkeypatch):
    """Ingress fired the hook; draining the parked event later must not fire it again."""
    from gateway.run import GatewayRunner

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "*")
    hook, calls = _counting_hook([])
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", hook)
    runner, _adapter, _agent, event, sk = _busy_runner()
    await GatewayRunner._handle_active_session_busy_message(runner, event, sk)
    assert len(calls) == 1

    idle = _idle_runner()
    dispatched = []

    async def _capture(evt, source, _quick_key, _run_generation):
        dispatched.append(evt)
        return "ok"

    idle._handle_message_with_agent = _capture  # noqa: SLF001
    await idle._handle_message(event)

    assert len(calls) == 1
    assert dispatched == [event]


@pytest.mark.asyncio
async def test_idle_path_fires_once_per_message(monkeypatch):
    """The idle path offers a message once, even if the same event re-enters."""
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "*")
    hook, calls = _counting_hook([])
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", hook)
    runner = _idle_runner()

    async def _capture(evt, source, _quick_key, _run_generation):
        return "ok"

    runner._handle_message_with_agent = _capture  # noqa: SLF001
    event = _photo_event()

    await runner._handle_message(event)
    await runner._handle_message(event)

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_busy_hook_exception_still_parks_the_event(monkeypatch):
    """A raising plugin never loses the message: it is parked as before."""
    from gateway.run import GatewayRunner

    def _boom(name, **kwargs):
        raise RuntimeError("plugin blew up")

    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", _boom)
    runner, adapter, _agent, event, sk = _busy_runner()

    handled = await GatewayRunner._handle_active_session_busy_message(runner, event, sk)

    assert handled is True
    assert sk in adapter._pending_messages
