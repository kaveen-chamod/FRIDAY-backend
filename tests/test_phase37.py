import asyncio
from unittest.mock import Mock, patch, AsyncMock
import pytest
from app import private_memory, research
from app.research_sources import collect, page, verdict, public_url
from memory.private_context import Vault


def fixture(query):
    rows = [{"href": "https://" + host + "/news", "body": "River spans 777 km."}
            for host in ("example.org", "sub.example.org", "other.co.uk")]
    def fetch(url):
        n = 20 if "other" in url else 10
        return f'<meta name="author" content="A"><article><p>River spans {n} km.</p></article>'
    return collect(query, lambda q: rows, fetch)


@pytest.fixture
def lib(tmp_path):
    return research.Library(Vault(tmp_path), lambda: 1000, Mock(side_effect=fixture))


def run(lib, topic="River"):
    key = lib.answer("research " + topic).split()[0]
    return key, lib.answer("research approve " + key)


def test_sources(lib):
    key, out = run(lib)
    assert "Possible conflict" in out and "[2]" in out and "777" not in out
    assert "sub.example" not in out and "byline" in out
    assert "https://other.co.uk/news" in lib.answer("research sources " + key)


def test_encrypted_restart(lib):
    key, _ = run(lib)
    assert b"River" not in (lib.store.root/"research.db").read_bytes()
    again = research.Library(Vault(lib.store.root), lib.clock, None)
    assert key in again.answer("research library riv")
    assert "Saved copy" in again.answer("research river")
    assert "10 km" in again.answer("research show " + key)
    assert "External" in again.answer("research refresh " + key)
    again.answer("research delete " + key)
    assert "Unknown" in again.answer("research show " + key)


def test_one_use(lib):
    key, _ = run(lib)
    lib.answer("research approve " + key)
    lib.gather.assert_called_once_with("River")


def test_expiry(lib):
    key = lib.answer("research river").split()[0]
    lib.clock = lambda: 1300
    assert "expired" in lib.answer("research approve " + key)
    lib.gather.assert_not_called()


def test_cancel(lib):
    key = lib.answer("research river").split()[0]
    lib.answer("research cancel " + key)
    lib.answer("research approve " + key)
    lib.gather.assert_not_called()


def test_old(lib):
    run(lib)
    lib.clock = lambda: 99999
    assert "External" in lib.answer("research River")


def test_fresh(lib):
    run(lib, "River today")
    assert "External" in lib.answer("research River today")


def test_claim():
    item = dict(verify=True, query="River spans 10 km", sources=[dict(text="River spans 10 km.")])
    assert "matches [1]" in verdict(item)
    item["query"] = "River spans 11 km"
    assert "conflict" in verdict(item)
    item["query"] = "River spans 10 miles"
    assert "Insufficient" in verdict(item)


def test_negation():
    assert "conflict" in verdict(dict(verify=False, sources=[
        dict(text="River is navigable"), dict(text="River is not navigable")]))


def test_no_evidence(lib):
    lib.gather.side_effect = TimeoutError("secret")
    assert "No usable" in run(lib)[1]
    assert "No saved" in lib.answer("research library")


def test_sensitive(lib):
    for value in ("person@example.net", "https://host", "0712345678"):
        assert "External" not in lib.answer("research " + value)


@pytest.mark.parametrize("url", ["http://example.org", "https://foo@example.net",
                                 "https://example.net:444", "https://example.net/?secret=xyz"])
def test_bad_url(url):
    with pytest.raises(ValueError):
        public_url(url)


def test_private():
    with patch("socket.getaddrinfo", return_value=[(0,0,0,0,("127.0.0.1",443))]):
        with pytest.raises(ValueError):
            page("https://example.net")


def test_route():
    assert private_memory.command("Friday, research river")
    with patch.object(research, "reply", AsyncMock(return_value="OK")) as handler:
        assert asyncio.run(private_memory.chat_answer("research river", ("web","1"), "web")) == "OK"
        handler.assert_awaited_once_with("research river")


def test_nonowner():
    with patch("app.access_control.get_configured_telegram_owner_id", return_value=9):
        assert "Private" in asyncio.run(private_memory.telegram(None,None,1,"research library"))
