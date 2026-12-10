import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.audit import OperationLog
from app.models.c3 import MessageBatch
from app.models.knowledge_management import KnowledgeRelease
from app.models.task import Task
from app.api.routes import welcome_settings as routes
from app.errors import AppError
from test_hook_account_http import client
from test_hook_business_http import clean

URL = "/api/welcome-settings"


def update(mode, body, version):
    return client.put(URL, json={"mode": mode, "body": body, "expected_version": version})


def test_operator_apply_isolated_persisted_and_versioned(monkeypatch):
    for tenant in ("self", "customer-a", "customer-b", "customer-c"):
        monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", tenant)
        assert client.get(URL).json()["data"] == {"mode": "ai", "body": "", "version": 0}
        body = "  您好！  " + tenant + "\n欢迎。"
        assert update("custom", body, 0).json()["data"]["body"] == body
        assert update("custom", "stale", 0).status_code == 409
    for tenant in ("self", "customer-a", "customer-b", "customer-c"):
        monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", tenant)
        before = client.get(URL).json()["data"]
        assert tenant in before["body"]
        assert update("custom", " \t\n", 1).status_code == 400
        assert client.get(URL).json()["data"] == before
        assert update("ai", "", 1).json()["data"] == {"mode": "ai", "body": "", "version": 2}
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(OperationLog).where(OperationLog.event_type == "welcome_applied")) == 8
        for model in (MessageBatch, Task, KnowledgeRelease):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_draft_and_provider_failure_leave_current_untouched(monkeypatch):
    assert update("custom", "现用原文", 0).status_code == 200
    monkeypatch.setattr(routes, "generate_welcome_candidate", lambda: "模型候选")
    assert client.post(URL + "/candidate").json()["data"]["body"] == "模型候选"
    def unavailable():
        raise AppError("WELCOME_CANDIDATE_FAILED", "生成失败", 503)
    monkeypatch.setattr(routes, "generate_welcome_candidate", unavailable)
    assert client.post(URL + "/candidate").status_code == 503
    assert client.get(URL).json()["data"]["body"] == "现用原文"


@pytest.mark.real_auth
def test_anonymous_or_worker_cannot_read_apply_or_generate():
    for headers in ({}, {"X-Worker-Token": "worker-credential"}):
        for method, path in (("GET", URL), ("PUT", URL), ("POST", URL + "/candidate")):
            assert client.request(method, path, headers=headers).status_code in (401, 403)


@pytest.fixture
def draft_model(monkeypatch):
    import json
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from app.services.ai_adapter import RealOmniAutoAIEngineAdapter

    calls = []
    state = {"body": "您好，想先聊哪款车？", "finish": "stop"}

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            response = json.dumps({"choices": [{"message": {"content": state["body"]}, "finish_reason": state["finish"]}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as provider:
        thread = threading.Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        try:
            RealOmniAutoAIEngineAdapter._load_brain()
            from apps.wechat_ai_customer_service import llm_config

            brain = {"provider": "deepseek", "base_url": "https://api.deepseek.com/v1",
                     "model": "deepseek-chat", "api_key_env": "WELCOME_TEST_KEY"}
            monkeypatch.setenv("WELCOME_TEST_KEY", "local-test-only")

            def local_transport(request, **kwargs):
                assert request.full_url == brain["base_url"] + "/chat/completions"
                local = urllib.request.Request(f"http://127.0.0.1:{provider.server_port}/v1/chat/completions",
                                               data=request.data, headers={"Content-Type": "application/json"})
                return urllib.request.urlopen(local, timeout=5)

            monkeypatch.setattr(llm_config, "llm_urlopen", local_transport)
            monkeypatch.setattr(RealOmniAutoAIEngineAdapter, "_load_config", staticmethod(lambda: {"customer_service_brain": brain}))
            yield state, calls, brain
        finally:
            provider.shutdown()
            thread.join()


@pytest.mark.parametrize("finish", ["length", "max_tokens", "model_context_window_exceeded", "content_filter"])
def test_interrupted_draft_does_not_return_partial_text(draft_model, finish):
    state, calls, _ = draft_model
    state.update(finish=finish, body="您好，想先")
    response = client.post(URL + "/candidate")
    assert response.status_code == 503
    assert response.json()["code"] == "WELCOME_CANDIDATE_INCOMPLETE"
    assert state["body"] not in response.text
    assert len(calls) == 1
    assert client.get(URL).json()["data"]["version"] == 0


@pytest.mark.parametrize("reply,send_temperature,thinking,temperature", [
    ({"thinking": "disabled", "temperature": 0.4}, True, "disabled", 0.4),
    ({"thinking": "enabled", "reasoning_effort": "high"}, True, "enabled", None),
    ({"thinking": "inherit"}, True, None, 0.25),
    (None, False, None, None),
])
def test_candidate_uses_deployment_model_over_http(draft_model, reply, send_temperature, thinking, temperature):
    state, calls, brain = draft_model
    brain.update(temperature=0.25, send_temperature=send_temperature)
    if reply:
        brain["stage_sampling"] = {"enabled": True, "reply": reply}
    response = client.post(URL + "/candidate")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["body"] == state["body"]
    assert len(calls) == 1
    path, wire = calls[0]
    assert path == "/v1/chat/completions" and wire["model"] == brain["model"]
    assert wire.get("thinking") == ({"type": thinking} if thinking else None)
    assert wire.get("temperature") == temperature
    if thinking == "enabled":
        assert wire["reasoning_effort"] == "high"
    assert client.get(URL).json()["data"]["version"] == 0
