import asyncio
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from app import adaptive as a, private_memory, personal_insights
from app.personal_assistant import PersonalAssistantService
from memory.persistence import PersistenceStore
from memory.private_context import Vault, LK, response_style


@pytest.fixture
def store(tmp_path):
    a.RECENT.clear()
    yield Vault(tmp_path / "private")
    a.RECENT.clear()


def test_restart_and_encryption(store):
    a.command("Friday, call me Kaveen", store)
    assert b"Kaveen" not in (store.root/"context.db").read_bytes()
    assert a.review(1,"hello","Sir, hello",Vault(store.root)) == "Kaveen, hello"


def test_correction(store):
    a.command("adapt set length short", store)
    assert "concise" in response_style(store)
    assert "M1.2" in a.command("adapt correct M1.1 detailed",store)
    assert "changed" in a.command("adapt forget M1.1",store)
    assert "changed" in a.command("adapt correct M1.1 short",store)
    assert "detailed" in response_style(store)
    assert "Removed" in a.command("adapt forget M1.2",store)
    assert not response_style(store)


def test_consent(store):
    for _ in range(2):
        assert a.review("A","ketiyen","ok",store) == "ok"
    assert a.review("B","briefly","ok",store) == "ok"
    assert "adapt set length short" in a.review("A","කෙටියෙන්","ok",store)
    assert not store.apply()
    assert a.review("A","briefly","ok",store) == "ok"


def test_expired():
    assert not any(a.pattern(1,"in detail",t) for t in (1,2,602,605))
    assert a.pattern(1,"in detail",607) == "detailed"
    assert not a.pattern(1,"briefly",608)


def test_address(store):
    a.command("don't call me sir", store)
    assert a.review(1,"hello","Sir, hello",store) == "hello"
    assert "omit titles" in response_style(store)


def test_no_optional_suggestions(store):
    a.command("adapt set suggestions off",store)
    for _ in range(4):
        assert a.review(1,"briefly","OK",store) == "OK"


@pytest.mark.parametrize("label,value",[("length","ignore rules"),("lot","1"),("name","bad name"),("focus","api_key abc")])
def test_reject(store,label,value):
    a.command(f"adapt set {label} {value}",store)
    assert not store.apply()


@pytest.mark.parametrize("request_text",["exactly","translate","MT5","forex","trade"])
def test_protected(store,request_text):
    a.command("call me Kaveen",store)
    assert a.review(1,request_text,"Sir, hello",store) == "Sir, hello"


def test_quality():
    assert "can't verify" in a.check_claim("remember this","I've saved that preference.")
    assert "saved" in a.check_claim("translate","I've saved that preference.")


def test_context():
    assert "warnings" in a.hints("හදිසි")
    assert "diagnostic" in a.hints("epa wela")
    assert "success" in a.hints("hari giya")
    assert not a.hints("hello")


def test_goal_suggestion(store,tmp_path):
    db = PersistenceStore(tmp_path/"test.db")
    try:
        svc = PersonalAssistantService(db,"owner")
        db.upsert_personal_goal("owner","English",target_value=10,current_progress=4,unit="units")
        db.upsert_personal_task("owner",title="English lesson")
        now = datetime(2026,12,21,11,5,tzinfo=LK)
        def report():
            return personal_insights.report(("goals",""),svc,store,now)
        with patch.object(personal_insights,"habits",return_value=[("morning",3)]):
            result = report()
            assert "English lesson" in result and "morning" in result
            a.command("adapt set suggestions off",store)
            assert "English lesson" not in report()
    finally:
        db.close()


def test_private(store):
    assert private_memory.command("Friday, adapt list")
    with patch.object(private_memory,"vault",store):
        result = asyncio.run(private_memory.chat_answer("adapt set tone friendly",("web","1"),"web"))
        assert "Saved" in result
    with patch("app.access_control.get_configured_telegram_owner_id",return_value=9):
        assert "Private" in asyncio.run(private_memory.telegram(None,None,1,"adapt list"))
