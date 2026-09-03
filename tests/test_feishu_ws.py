"""飞书长连接模式回归：token 旁路语义、桥接处理器、启动降级与接线。"""

from __future__ import annotations

import json
import threading
import time

import pytest

from qagent.agent.llm import MockLLM
from qagent.server import feishu, feishu_ws
from qagent.server.jobs import JobStore
from qagent.server.service import QAgentService


def _verification_payload() -> dict:
    return {"type": "url_verification", "challenge": "ch-1"}


def test_verify_token_false_bypasses_check(monkeypatch, tmp_path):
    """长连接模式：通道已由 App 凭证认证，事件体不带明文 token 也能处理。"""
    monkeypatch.setenv("FEISHU_VERIFICATION_TOKEN", "secret")
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}))

    # HTTP 语义（verify_token=True 默认）：缺 token 拒绝
    rejected = feishu.handle_feishu_event(service, _verification_payload(), {})
    assert "error" in rejected

    # ws 语义（verify_token=False）：处理
    ok = feishu.handle_feishu_event(
        service, _verification_payload(), {}, verify_token=False,
    )
    assert ok.get("challenge") == "ch-1"


def test_bridge_forwards_payload_and_returns_200(monkeypatch, tmp_path):
    captured: list[dict] = []
    monkeypatch.setattr(feishu_ws, "handle_event", lambda service, payload: captured.append(payload))
    bridge = feishu_ws.WsEventBridge(object())

    class FakeRequest:
        body = json.dumps({"header": {"event_type": "im.message.receive_v1"}}).encode("utf-8")

    resp = bridge._do_without_validation(FakeRequest())
    assert resp.status_code == 200
    done = _wait_executor(bridge)
    assert done and captured and captured[0]["header"]["event_type"] == "im.message.receive_v1"


def test_bridge_survives_malformed_body(monkeypatch):
    monkeypatch.setattr(
        feishu_ws, "handle_event",
        lambda service, payload: pytest.fail("坏事件体不应进入处理"),
    )
    bridge = feishu_ws.WsEventBridge(object())

    class FakeRequest:
        body = b"{not json"

    resp = bridge._do_without_validation(FakeRequest())
    assert resp.status_code == 200
    assert _wait_executor(bridge)


def test_bridge_processing_error_does_not_raise(monkeypatch):
    def _boom(service, payload):
        raise RuntimeError("boom")

    monkeypatch.setattr(feishu_ws, "handle_event", _boom)
    bridge = feishu_ws.WsEventBridge(object())

    class FakeRequest:
        body = b"{}"

    resp = bridge._do_without_validation(FakeRequest())
    assert resp.status_code == 200
    assert _wait_executor(bridge)


def test_start_ws_client_missing_env(monkeypatch, tmp_path):
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}))
    assert feishu_ws.start_ws_client(service) is False


def test_start_ws_client_missing_sdk(monkeypatch, tmp_path):
    monkeypatch.setenv("FEISHU_APP_ID", "cli_x")
    monkeypatch.setenv("FEISHU_APP_SECRET", "s")
    monkeypatch.setattr(
        feishu_ws, "_import_ws_client",
        lambda: (_ for _ in ()).throw(ImportError("No module named lark_oapi")),
    )
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}))
    assert feishu_ws.start_ws_client(service) is False  # 降级：Web 服务不受影响


def test_start_ws_client_starts_daemon_thread(monkeypatch, tmp_path):
    monkeypatch.setenv("FEISHU_APP_ID", "cli_x")
    monkeypatch.setenv("FEISHU_APP_SECRET", "s")
    started = threading.Event()

    class FakeClient:
        def __init__(self, app_id, app_secret, event_handler):
            assert app_id == "cli_x"
            assert isinstance(event_handler, feishu_ws.WsEventBridge)

        def start(self):
            started.set()
            time.sleep(0.3)  # 模拟 ws 循环

    monkeypatch.setattr(feishu_ws, "_import_ws_client", lambda: FakeClient)
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}))
    assert feishu_ws.start_ws_client(service) is True
    assert started.wait(timeout=2)
    assert any(t.name == "feishu-ws" for t in threading.enumerate())


def _wait_executor(bridge, timeout=2.0) -> bool:
    """等待桥接线程池排空（提交哨兵任务确认顺序）。"""
    done = threading.Event()
    bridge._executor.submit(done.set)
    return done.wait(timeout=timeout)
