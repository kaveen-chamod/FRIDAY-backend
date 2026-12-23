"""Exercise the real chat router and role boundary without starting any services."""
from unittest.mock import Mock, patch

from app import access_control as ac
from app.agent import FridayAgent
from friday_workspace_agent.forex_trading_agent import friday_forex as fx
from plugins import forex_report


def test_private_owner_chat(monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID","123")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS","123")
    identity=ac.resolve_telegram_identity(123)
    context=ac.enter_telegram_identity_context(identity)
    tokens=ac.enter_request_context(identity["role"])
    try:
        assert ac.role_for_tool("forex_report")
        with patch.object(fx,"query",return_value="from ledger") as query:
            answer=FridayAgent._chat_sync(Mock(),"telegram-123","ada trades kohomada")
            assert answer=="from ledger"
            assert query.call_args.args[1]=="today"
            assert forex_report.run({"topic":"status"})=="from ledger"
    finally:
        ac.leave_request_context(tokens)
        ac.leave_telegram_identity_context(context)


def test_spoofed_session_name_does_not_authorize():
    tokens=ac.enter_request_context("GUEST")
    tg=ac.enter_telegram_identity_context(None)
    try:
        assert not ac.role_for_tool("forex_report")
        assert "required" in forex_report.run({"topic":"account"})
        agent=Mock()
        agent._chat_sync_inner.return_value="normal"
        with patch.object(fx,"route") as route:
            assert FridayAgent._chat_sync(agent,"telegram-123","ada trades kohomada")=="normal"
            route.assert_not_called()
    finally:
        ac.leave_telegram_identity_context(tg)
        ac.leave_request_context(tokens)


def test_verified_desktop_or_voice_turn():
    tokens=ac.enter_request_context("MASTER")
    try:
        with patch.object(fx,"query",return_value="local") as query:
            assert FridayAgent._chat_sync(Mock(),"desktop","අද ලාභය කීයද?")=="local"
            assert query.call_args.args[1]=="today"
        with patch.object(fx.owner_plans,"draft",return_value="draft only") as draft:
            with patch.object(fx.owner_plans,"command") as confirm:
                result=forex_report.run({"topic":"draft","question":"GOLD BUY entry 101 SL 90 TP1 105"})
                assert result=="draft only"
                draft.assert_called_once()
                confirm.assert_not_called()
    finally:
        ac.leave_request_context(tokens)
