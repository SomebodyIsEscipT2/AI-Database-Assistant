"""AI service behaviour with a fake provider — no network, no key."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openai import OpenAIError

from main import app
from src.services import ai_service
from src.services.query_history import history_store

client = TestClient(app)
STAR = "SELECT * FROM users"


class FakeProvider:
    """Stands in for AsyncOpenAI; ``reply`` is text, None, an exception or [] for no choices."""

    def __init__(self):
        self.reply = "ok"
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, messages, **_):
        self.requests.append(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        if self.reply == []:
            return SimpleNamespace(choices=[])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.reply))])


@pytest.fixture
def provider(monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(ai_service, "_get_client", lambda: fake)
    monkeypatch.setattr(ai_service, "_sessions", {})
    return fake


@pytest.fixture
def no_key(monkeypatch):
    monkeypatch.setattr(ai_service.settings, "openai_api_key", "")


def chat(message="hi", session_id="s"):
    return client.post("/api/v1/chat", json={"message": message, "session_id": session_id})


def analyze(sql=STAR):
    return client.post("/api/v1/analyze", json={"sql_query": sql})


class TestWithoutKey:
    def test_analyze_returns_static_results(self, no_key):
        response = analyze()
        assert response.status_code == 200
        assert "SELECT *" in response.json()["issues"][0]
        assert "OPENAI_API_KEY not set" in response.json()["explanation"]

    def test_chat_reports_missing_key(self, no_key):
        assert chat().status_code == 503


@pytest.mark.parametrize("reply", [None, "", "  ", [], OpenAIError("sk-secret rejected")])
class TestUnusableReply:
    def test_chat_is_a_bad_gateway(self, provider, reply):
        provider.reply = reply
        response = chat()
        assert response.status_code == 502
        assert "sk-secret" not in response.text

    def test_analyze_falls_back_to_static_results(self, provider, reply):
        provider.reply = reply
        response = analyze()
        assert response.status_code == 200
        assert response.json()["issues"] and "unavailable" in response.json()["explanation"]

    def test_failed_call_leaves_the_session_usable(self, provider, reply):
        provider.reply = reply
        chat("lost")
        provider.reply = "ok"
        assert chat("second").status_code == 200
        assert [m["role"] for m in provider.requests[-1]] == ["system", "user"]


class TestReplyParsing:
    @pytest.mark.parametrize("text, expected", [
        ("x\n```sql\nSELECT 1\n```", "SELECT 1"),
        ("x\n```SQL\nSELECT 1\n```", "SELECT 1"),
        ("x\n```postgresql\nSELECT 1\n```", "SELECT 1"),
        ("x\n```\nSeq Scan on t\n```", None),
        ("x\n```sql\nDELETE FROM t WHER", None),  # cut off by the token limit
        ("no code", None),
    ])
    def test_sql_block(self, provider, text, expected):
        provider.reply = text
        response = chat()
        assert response.status_code == 200
        assert response.json()["suggested_sql"] == expected

    def test_tips_keep_their_markdown(self):
        assert ai_service._extract_tips("- **Add an index** on t(id)") == ["**Add an index** on t(id)"]


class TestSessions:
    def test_context_is_sent_and_bounded(self, provider):
        for i in range(15):
            chat(f"m{i}")
        messages = provider.requests[-1]
        assert messages[0]["role"] == "system"
        assert "m14" in messages[-1]["content"] and "m13" in messages[-3]["content"]
        assert len(messages) <= 20

    def test_number_of_sessions_is_bounded(self, provider, monkeypatch):
        monkeypatch.setattr(ai_service, "MAX_SESSIONS", 3)
        for sid in ("a", "b", "c", "a", "d"):
            chat(session_id=sid)
        assert list(ai_service._sessions) == ["c", "a", "d"]


def test_client_has_a_timeout(monkeypatch):
    monkeypatch.setattr(ai_service.settings, "openai_api_key", "test")
    assert ai_service._get_client().timeout == ai_service.REQUEST_TIMEOUT_SECONDS


def test_history_total_respects_the_filter(no_key):
    history_store.clear()
    analyze()
    data = client.get("/api/v1/history?database_type=mysql").json()
    assert (data["total"], data["records"]) == (0, [])
    assert client.get("/api/v1/history?database_type=generic").json()["total"] == 1
