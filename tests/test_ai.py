"""AI feature tests — recommend, parse-habit, report."""

import pytest


class _UnavailableLLM:
    """Mock LLM that records — and fails the test on — accidental calls.

    ``available=False`` ensures the route takes the fallback path and never
    invokes ``chat()`` / ``chat_with_tools()``.  If a refactor causes the route
    to call either method despite ``available=False``, the fixture teardown
    assertion catches it because the call is recorded.

    Note: we cannot *raise* in ``chat()`` / ``chat_with_tools()`` because the
    production route wraps those calls in ``try/except Exception`` which would
    silently swallow the failure.
    """
    available = False

    def __init__(self):
        self.chat_calls = []
        self.tools_calls = []

    def chat(self, *args, **kwargs):
        self.chat_calls.append({"args": args, "kwargs": kwargs})
        return ""

    def chat_with_tools(self, *args, **kwargs):
        self.tools_calls.append({"args": args, "kwargs": kwargs})
        return None


# Using autouse=True on every test in this module guarantees isolation
# regardless of execution order or terminal environment variables.
@pytest.fixture(autouse=True)
def _offline_guard(monkeypatch):
    """Isolate every old AI test from real LLM / vector-store dependencies.

    Patches two Route-level imports:

    1. ``get_llm()`` → ``_UnavailableLLM`` instance (records calls)
    2. ``HabitVectorStore`` → simple stub (avoids sentence-transformers)

    On teardown, asserts that no LLM calls snuck through — this catches
    regressions even when the production route's ``except Exception``
    would otherwise swallow the evidence.

    Applied via ``autouse=True`` so *every* test in this module inherits the
    protection, regardless of test order or terminal env variables.
    """
    llm = _UnavailableLLM()

    # ── LLM guard ──────────────────────────────────────────────────
    monkeypatch.setattr(
        "app.blueprints.ai.routes.get_llm",
        lambda: llm,
    )

    # ── Vector-store guard ─────────────────────────────────────────
    FIXED = [
        {"name": "早起", "frequency": "Every day this week",
         "time_period": "After waking up", "icon": "fas fa-sun",
         "category": "health", "tags": ["morning"], "score": 0.85},
        {"name": "阅读", "frequency": "Every day this week",
         "time_period": "Evening", "icon": "fas fa-book",
         "category": "learning", "tags": ["read"], "score": 0.72},
    ]

    class _MockStore:
        def search(self, query, k=5):
            return FIXED[:k]

    monkeypatch.setattr(
        "app.blueprints.ai.routes.HabitVectorStore",
        lambda: _MockStore(),
    )

    yield

    # Teardown guard: routes must not call chat/chat_with_tools when available=False
    assert llm.chat_calls == [], (
        f"Offline fallback test unexpectedly called LLM chat() {llm.chat_calls}"
    )
    assert llm.tools_calls == [], (
        f"Offline fallback test unexpectedly called LLM chat_with_tools() "
        f"{llm.tools_calls}"
    )


class TestAIRecommend:
    def test_recommend_vector_fallback(self, client, auth_headers):
        """Without LLM key, should return vector search results."""
        r = client.post('/ai/recommend', json={'goal': 'get healthier'}, headers=auth_headers)
        assert r.status_code == 200
        data = r.get_json()
        assert data['success'] is True
        assert len(data['suggestions']) >= 1
        assert data['source'] == 'vector'

    def test_recommend_empty_goal(self, client, auth_headers):
        r = client.post('/ai/recommend', json={'goal': ''}, headers=auth_headers)
        assert r.status_code == 200
        assert r.get_json()['success'] is False

    def test_recommend_chinese_goal(self, client, auth_headers):
        r = client.post('/ai/recommend', json={'goal': '想减肥塑形'}, headers=auth_headers)
        assert r.status_code == 200
        data = r.get_json()
        assert data['success'] is True
        assert len(data['suggestions']) >= 1


class TestAIParseHabit:
    def test_parse_without_llm_key(self, client, auth_headers):
        """Without LLM key, should return a graceful message."""
        r = client.post('/ai/parse-habit', json={'text': '每天早上跑步'}, headers=auth_headers)
        assert r.status_code == 200
        data = r.get_json()
        assert data['success'] is False
        assert 'LLM not configured' in data['message']

    def test_parse_empty_text(self, client, auth_headers):
        r = client.post('/ai/parse-habit', json={'text': ''}, headers=auth_headers)
        assert r.status_code == 200
        assert r.get_json()['success'] is False


class TestAIReport:
    def test_weekly_report(self, client, auth_headers):
        r = client.get('/ai/report?type=weekly&tone=coach')
        assert r.status_code == 200

    def test_monthly_report(self, client, auth_headers):
        r = client.get('/ai/report?type=monthly&tone=friend')
        assert r.status_code == 200

    def test_analyst_tone(self, client, auth_headers):
        r = client.get('/ai/report?type=weekly&tone=analyst')
        assert r.status_code == 200

    def test_report_with_data(self, client, auth_headers):
        """Report page when user has habits and check-ins."""
        client.post('/habits/new', json={
            'habit_name': 'Run', 'icon': 'fas fa-running',
            'frequency': 'Every day', 'time_period': 'Morning',
        }, headers=auth_headers)
        r = client.get('/ai/report?type=weekly&tone=coach')
        assert r.status_code == 200


# Reuse the actual login/CSRF browser fixtures; no production security bypass.
from tests import test_http_method_csrf_security as csrf_fixtures  # noqa: E402

browser = csrf_fixtures.browser
csrf_header = csrf_fixtures.csrf_header
sign_in = csrf_fixtures.sign_in


@pytest.fixture
def rag_dependency_guards(monkeypatch):
    from unittest.mock import Mock
    store = Mock(side_effect=AssertionError("unexpected model initialization"))
    llm = Mock(side_effect=AssertionError("unexpected LLM client initialization"))
    monkeypatch.setattr("app.blueprints.ai.routes.HabitVectorStore", store)
    monkeypatch.setattr("app.blueprints.ai.routes.get_llm", llm)
    return store, llm


class TestRecommendRealRequestBoundary:
    @pytest.mark.parametrize("payload", [
        {}, {"goal": None}, {"goal": ""}, {"goal": " "}, {"goal": "\t\n"},
        {"goal": "\u3000\xa0"}, {"goal": 1}, {"goal": 1.5},
        {"goal": True}, {"goal": False}, {"goal": []}, {"goal": {}},
        [], ["goal"], "goal", 1, True, None,
    ])
    def test_bad_parameters_skip_dependencies(self, sign_in, rag_dependency_guards, payload):
        import json
        _, send, _, token = sign_in("rag-parameters")
        response = send("POST", "/ai/recommend", data=json.dumps(payload),
                        content_type="application/json", headers=csrf_header(token))
        assert response.status_code == 200
        assert response.json["success"] is False
        assert set(response.json) == {"success", "message"}
        for guard in rag_dependency_guards:
            guard.assert_not_called()

    @pytest.mark.parametrize(("body", "content_type"), [
        ('{"goal":', "application/json"), ("goal=run", "text/plain"),
    ])
    def test_existing_silent_parse_contract(self, sign_in, rag_dependency_guards, body, content_type):
        _, send, _, token = sign_in("rag-parsing")
        response = send("POST", "/ai/recommend", data=body, content_type=content_type,
                        headers=csrf_header(token))
        assert response.status_code == 200
        assert response.json == {"success": False, "message": "Please describe your goal."}
        for guard in rag_dependency_guards:
            guard.assert_not_called()

    @pytest.mark.parametrize("token_kind", ["missing", "wrong"])
    def test_real_csrf_rejects_before_dependencies(self, sign_in, rag_dependency_guards, token_kind):
        _, send, _, _ = sign_in("rag-csrf")
        headers = {} if token_kind == "missing" else csrf_header("incorrect")
        response = send("POST", "/ai/recommend", json={"goal": "跑步"}, headers=headers)
        assert response.status_code == 400
        for guard in rag_dependency_guards:
            guard.assert_not_called()

    def test_anonymous_with_valid_csrf_redirects_to_login(self, browser, rag_dependency_guards):
        from tests.test_http_method_csrf_security import csrf_token
        _, send = browser()
        token = csrf_token(send("GET", "/auth/login"))
        response = send("POST", "/ai/recommend", json={"goal": "跑步"}, headers=csrf_header(token))
        assert response.status_code == 302
        assert "/auth/login" in response.headers["Location"]
        for guard in rag_dependency_guards:
            guard.assert_not_called()

    @pytest.mark.parametrize("matched", [True, False])
    def test_valid_csrf_recommendation_contract(self, sign_in, monkeypatch, matched):
        from types import SimpleNamespace
        from unittest.mock import Mock
        _, send, _, token = sign_in("rag-valid")
        candidates = [{"name": "跑步", "frequency": "3 times a week", "time_period": "Morning",
                       "icon": "fas fa-running", "score": 0.8}] if matched else []
        search, chat = Mock(return_value=candidates), Mock()
        monkeypatch.setattr("app.blueprints.ai.routes.HabitVectorStore",
                            lambda: SimpleNamespace(search=search))
        monkeypatch.setattr("app.blueprints.ai.routes.get_llm",
                            lambda: SimpleNamespace(available=False, chat=chat))
        response = send("POST", "/ai/recommend", json={"goal": "  跑步  "}, headers=csrf_header(token))
        assert response.status_code == 200
        assert response.json["success"] is True
        assert response.json["source"] == "vector"
        assert len(response.json["suggestions"]) == int(matched)
        search.assert_called_once_with("跑步", k=5)
        chat.assert_not_called()

    @pytest.mark.parametrize("phase", ["initialization", "encode"])
    def test_model_errors_remain_errors(self, sign_in, monkeypatch, phase):
        from types import SimpleNamespace
        from unittest.mock import Mock
        _, send, _, token = sign_in("rag-failure")
        failure = RuntimeError("synthetic model failure")
        constructor = Mock(side_effect=failure) if phase == "initialization" else Mock(
            return_value=SimpleNamespace(search=Mock(side_effect=failure)))
        client = Mock(return_value=SimpleNamespace(available=True, chat=Mock()))
        monkeypatch.setattr("app.blueprints.ai.routes.HabitVectorStore", constructor)
        monkeypatch.setattr("app.blueprints.ai.routes.get_llm", client)
        # Existing testing configuration propagates errors instead of returning a false no-match.
        with pytest.raises(RuntimeError, match="synthetic model failure"):
            send("POST", "/ai/recommend", json={"goal": "跑步"}, headers=csrf_header(token))
        if phase == "initialization":
            client.assert_not_called()
        else:
            client.return_value.chat.assert_not_called()
