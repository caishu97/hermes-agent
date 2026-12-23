"""Matrix clarify via reaction picker (send_clarify + _on_reaction + retire)."""

import types
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.base import SendResult
from tools import clarify_gateway as cg


def _clear():
    with cg._lock:
        cg._entries.clear()
        cg._session_index.clear()
        cg._notify_cbs.clear()


def _make_adapter(monkeypatch, allowed="@owner:example.org"):
    monkeypatch.setenv("MATRIX_ALLOWED_USERS", allowed)
    from plugins.platforms.matrix.adapter import MatrixAdapter

    adapter = MatrixAdapter(PlatformConfig(
        enabled=True, token="tok", extra={"homeserver": "https://matrix.example.org"}))
    adapter._user_id = "@bot:example.org"
    adapter._client = object()
    adapter._reaction_redaction_delay_seconds = 0
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="$msg"))
    adapter._send_reaction = AsyncMock(return_value="$react")
    adapter.redact_message = AsyncMock(return_value=True)
    return adapter


def _reaction(sender, key, target="$msg", room="!room:example.org", eid="$r1"):
    return types.SimpleNamespace(
        sender=sender, event_id=eid, room_id=room,
        content={"m.relates_to": {"event_id": target, "key": key}},
    )


class TestMatrixClarifyReactions:
    def setup_method(self):
        _clear()

    @pytest.mark.asyncio
    async def test_send_clarify_maps_yes_no_and_other(self, monkeypatch):
        adapter = _make_adapter(monkeypatch)
        cg.register(clarify_id="cid1", session_key="s1", question="执行？", choices=["执行", "不执行"])
        res = await adapter.send_clarify(
            chat_id="!room:example.org", question="执行 ticket 吗？", choices=["执行", "不执行"],
            clarify_id="cid1", session_key="s1")
        assert res.success
        prompt = adapter._clarify_prompts_by_event["$msg"]
        assert prompt.choices == {"✅": 0, "❌": 1, "✏️": "__other__"}
        text = adapter.send.await_args.args[1]
        assert "执行 ticket 吗？" in text and "✅ 执行" in text and "❌ 不执行" in text
        seeded = [c.args[2] for c in adapter._send_reaction.await_args_list]
        assert seeded == ["✅", "❌", "✏️"]

    @pytest.mark.asyncio
    async def test_reaction_resolves_clarify_and_redacts(self, monkeypatch):
        adapter = _make_adapter(monkeypatch)
        cg.register(clarify_id="cid2", session_key="s1", question="q", choices=["执行", "不执行"])
        await adapter.send_clarify(
            chat_id="!room:example.org", question="q", choices=["执行", "不执行"],
            clarify_id="cid2", session_key="s1")
        adapter.send.reset_mock()
        await adapter._on_reaction(_reaction("@owner:example.org", "✅"))
        entry = cg._entries.get("cid2")
        assert entry is not None and entry.event.is_set() and entry.response == "执行"
        assert "$msg" not in adapter._clarify_prompts_by_event
        assert adapter.send.await_count >= 1

    @pytest.mark.asyncio
    async def test_unauthorized_sender_ignored(self, monkeypatch):
        adapter = _make_adapter(monkeypatch)
        cg.register(clarify_id="cid3", session_key="s1", question="q", choices=["执行", "不执行"])
        await adapter.send_clarify(
            chat_id="!room:example.org", question="q", choices=["执行", "不执行"],
            clarify_id="cid3", session_key="s1")
        await adapter._on_reaction(_reaction("@stranger:example.org", "✅"))
        entry = cg._entries.get("cid3")
        assert entry is not None and not entry.event.is_set()
        assert "$msg" in adapter._clarify_prompts_by_event

    @pytest.mark.asyncio
    async def test_other_flips_to_text_capture(self, monkeypatch):
        adapter = _make_adapter(monkeypatch)
        cg.register(clarify_id="cid4", session_key="s1", question="q", choices=["执行", "不执行"])
        await adapter.send_clarify(
            chat_id="!room:example.org", question="q", choices=["执行", "不执行"],
            clarify_id="cid4", session_key="s1")
        await adapter._on_reaction(_reaction("@owner:example.org", "✏️"))
        entry = cg._entries.get("cid4")
        assert entry is not None and entry.awaiting_text and not entry.event.is_set()

    @pytest.mark.asyncio
    async def test_retire_clarify_card_reports_and_ignores_late_reaction(self, monkeypatch):
        adapter = _make_adapter(monkeypatch)
        cg.register(clarify_id="cid5", session_key="s1", question="q", choices=["执行", "不执行"])
        await adapter.send_clarify(
            chat_id="!room:example.org", question="q", choices=["执行", "不执行"],
            clarify_id="cid5", session_key="s1")
        adapter.send.reset_mock()
        await adapter.retire_clarify_card("cid5", "⏳ expired")
        assert "$msg" not in adapter._clarify_prompts_by_event
        assert adapter.send.await_args.args[1] == "⏳ expired"
        entry = cg._entries.get("cid5")
        assert entry is not None and not entry.event.is_set()

    @pytest.mark.asyncio
    async def test_multiselect_falls_back_to_text_prompt(self, monkeypatch):
        adapter = _make_adapter(monkeypatch)
        cg.register(clarify_id="cid6", session_key="s1", question="q", choices=["A", "B"], multi_select=True)
        await adapter.send_clarify(
            chat_id="!room:example.org", question="pick", choices=["A", "B"],
            clarify_id="cid6", session_key="s1")
        assert "$msg" not in adapter._clarify_prompts_by_event
        call = adapter.send.await_args
        text = call.kwargs.get("content") or call.args[1]
        assert "1. A" in text and "2. B" in text

    @pytest.mark.asyncio
    async def test_generic_choices_use_keycaps(self, monkeypatch):
        adapter = _make_adapter(monkeypatch)
        cg.register(clarify_id="cid7", session_key="s1", question="q", choices=["Alpha", "Beta"])
        await adapter.send_clarify(
            chat_id="!room:example.org", question="pick", choices=["Alpha", "Beta"],
            clarify_id="cid7", session_key="s1")
        prompt = adapter._clarify_prompts_by_event["$msg"]
        assert prompt.choices.get("1️⃣") == 0 and prompt.choices.get("2️⃣") == 1
        assert "__other__" in prompt.choices.values()

    @pytest.mark.asyncio
    async def test_no_choices_falls_back_to_text(self, monkeypatch):
        adapter = _make_adapter(monkeypatch)
        cg.register(clarify_id="cid8", session_key="s1", question="open", choices=None)
        await adapter.send_clarify(
            chat_id="!room:example.org", question="say something", choices=None,
            clarify_id="cid8", session_key="s1")
        assert "$msg" not in adapter._clarify_prompts_by_event
        call = adapter.send.await_args
        text = call.kwargs.get("content") or call.args[1]
        assert "say something" in text
