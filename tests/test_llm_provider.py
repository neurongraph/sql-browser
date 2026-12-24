"""The OpenAI-compatible provider: requests go through the openai client with no
temperature or response_format, replies come back in Ollama's shape, and the
Ollama check is skipped."""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from sql_browser import llm
from sql_browser.config import settings


@pytest.fixture
def openai_provider(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_base_url", "https://gateway.example/v1")
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    calls = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            msg = SimpleNamespace(content='{"sql": "SELECT 1", "explanation": "one"}')
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    fake = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    monkeypatch.setattr(llm, "_openai_client", fake)
    return calls


def test_chat_uses_openai_shape_and_no_extra_params(openai_provider):
    out = llm._chat("some-model", [{"role": "user", "content": "q"}])
    assert out["message"]["content"].startswith("{")
    assert openai_provider == [{"model": "some-model", "messages": [{"role": "user", "content": "q"}]}]


def test_translator_skips_ollama_check_and_translates(openai_provider, monkeypatch):
    def boom():
        raise AssertionError("ollama must not be contacted")
    monkeypatch.setattr(llm.ollama, "list", boom)
    t = llm.LLMQueryTranslator(model="some-model")
    result = t.translate_to_sql("how many rows", "TABLE t (a INTEGER)")
    assert result["sql"].strip().upper().startswith("SELECT")


def test_openai_without_settings_raises(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(llm, "_openai_client", None)
    with pytest.raises(RuntimeError, match="SQL_BROWSER_LLM_BASE_URL"):
        llm._chat("m", [{"role": "user", "content": "q"}])


@pytest.mark.parametrize("ipv4", [True, False])
def test_with_prefer_ipv4_the_first_connection_is_ipv4(monkeypatch, ipv4):
    """A real client against a real local server whose name has an IPv6 address first."""
    class Answer(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port, tried, connect = server.server_port, [], socket.socket.connect
    both = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0)), (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: both)
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: (tried.append(self.family), connect(self, address))[1])
    for name, value in {"llm_provider": "openai", "llm_base_url": f"http://both.example:{port}/v1", "llm_api_key": "k", "llm_prefer_ipv4": ipv4}.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(llm, "_openai_client", None)
    try:
        assert llm._chat("m", [{"role": "user", "content": "q"}]) == {"message": {"content": "{}"}}
    finally:
        server.shutdown()
        llm._openai_client.close()
    assert tried[0] == (socket.AF_INET if ipv4 else socket.AF_INET6)
