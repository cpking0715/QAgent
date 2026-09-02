"""产品评审加固项回归测试。

覆盖：LLM 读体异常包装、批次 ID 冲突消除、解析宽容、摄入修复、
任务存储容错、start_run 互斥、飞书鉴权、HTTP 层 4xx 语义。
"""

from __future__ import annotations

import http.client
import io
import json
import os
import socket
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from qagent.agent.llm import OpenAILLM, MockLLM
from qagent.agent.runner import QAgentRunner
from qagent.config import LLMConfig, resolve_config
from qagent.ingest import read_document
from qagent.parsing import (
    SC_ID_RE,
    case_sort_key,
    parse_cases_text,
    rekey_cases_by_scenario,
)
from qagent.server.app import create_handler
from qagent.server.jobs import JobStore
from qagent.server.service import QAgentService


@pytest.fixture(autouse=True)
def _stub_api_key(monkeypatch):
    # 单元测试需要的 API Key 从环境注入（桩值，非真实凭据）
    monkeypatch.setenv("OPENAI_API_KEY", os.environ.get("OPENAI_API_KEY") or "qagent-test-stub")


# ── LLM 读体阶段异常包装（P0：瞬时网络抖动不应击穿重试与批次容错） ──


class _BodyErrorResponse:
    """建连成功、读体阶段抛 socket.timeout 的响应。"""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        raise socket.timeout("timed out")


class _StreamResponse:
    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        return iter(self._lines)


def _llm(**kwargs) -> OpenAILLM:
    params = {"retries": 2, "backoff_seconds": 0, "stream": False}
    params.update(kwargs)
    return OpenAILLM(LLMConfig(**params))


def test_body_read_timeout_wrapped_and_retried(monkeypatch):
    import urllib.request

    calls = []

    def fake_urlopen(request, timeout):
        calls.append(1)
        if len(calls) == 1:
            return _BodyErrorResponse()
        return io.BytesIO(
            json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert _llm().complete("s", "u") == "ok"
    assert len(calls) == 2  # 读体异常进入了重试而不是裸抛


def test_content_none_is_retryable(monkeypatch):
    import urllib.request

    calls = []

    def fake_urlopen(request, timeout):
        calls.append(1)
        if len(calls) == 1:
            body = {"choices": [{"message": {"content": None}, "finish_reason": "content_filter"}]}
        else:
            body = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
        return io.BytesIO(json.dumps(body).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert _llm().complete("s", "u") == "ok"
    assert len(calls) == 2


def test_stream_read_error_wrapped_as_retryable(monkeypatch):
    import urllib.request

    def gen():
        yield b'data: {"choices": [{"delta": {"content": "he"}}]}\n\n'
        raise socket.timeout("timed out")

    calls = []

    def fake_urlopen(request, timeout):
        calls.append(1)
        if len(calls) == 1:
            return _StreamResponse(gen())
        return _StreamResponse([
            b'data: {"choices": [{"delta": {"content": "ok"}}]}\n\n',
            b"data: [DONE]\n\n",
        ])

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    llm = _llm(stream=True)
    assert llm.complete("s", "u") == "ok"
    assert len(calls) == 2


def test_stream_empty_output_raises(monkeypatch):
    import urllib.request

    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda request, timeout: _StreamResponse([b"data: [DONE]\n\n"]),
    )
    with pytest.raises(RuntimeError, match="空内容"):
        _llm(retries=0, stream=True).complete("s", "u")


# ── 批次用例 ID 冲突消除（P0：真实用例不被占位 stub 静默覆盖） ──


def _two_yaml_cases() -> str:
    def block(case):
        return "```yaml\n" + yaml.safe_dump(case, allow_unicode=True, sort_keys=False) + "```\n"

    return (
        block({
            "id": "TC-REG-001", "title": "SC-001 首位场景", "priority": "P1",
            "type": "功能", "preconditions": [], "steps": ["执行"],
            "expected": "通过", "design_method": "场景法", "requirement_ref": "R1",
        })
        + block({
            "id": "TC-REG-001", "title": "SC-013 跨批同名场景", "priority": "P1",
            "type": "功能", "preconditions": [], "steps": ["执行"],
            "expected": "通过", "design_method": "场景法", "requirement_ref": "R2",
        })
    )


def test_case_batches_rekey_ids_eliminate_cross_batch_collision():
    """两个批次各自产出 TC-REG-001：按场景重写后 id 唯一，stub 不再覆盖真实用例。"""
    from qagent.parsing import CoverageRow

    rows = [
        CoverageRow(f"SC-{i:03d}", "R1" if i <= 12 else "R2", "场景", "功能", "P1", "预期")
        for i in range(1, 14)  # 13 行 → 2 批（12 + 1）
    ]

    class SameIdLLM:
        def complete(self, system, user):
            return _two_yaml_cases()

    runner = QAgentRunner(resolve_config(), SameIdLLM())
    cases = runner._generate_case_batches(rows, "treq", "plan", "risk")
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids)), f"仍存在跨批次 ID 冲突: {sorted(ids)}"
    assert len(cases) == 13
    # 排序确定性：按场景编号升序
    assert ids == sorted(ids, key=lambda i: int(i.split("-")[2]))
    # LLM 生成的两条真实用例保留（不是 stub 的"按场景执行"步骤）
    real = [c for c in cases if c["steps"] == ["执行"]]
    assert len(real) == 2


def test_rekey_cases_by_scenario():
    cases = [
        {"id": "TC-REG-001", "title": "SC-013 x"},
        {"id": "TC-REG-002", "title": "SC-002 y"},
        {"id": "no-sc", "title": "无场景"},
    ]
    rekey_cases_by_scenario(cases)
    assert cases[0]["id"] == "TC-SC-013"
    assert cases[1]["id"] == "TC-SC-002"
    assert cases[2]["id"] == "no-sc"  # 无场景引用的保持原样
    assert case_sort_key(cases[0]) == (0, 13, "TC-SC-013")


# ── 解析宽容（yaml 围栏变体 / SC-1000） ──


def test_yaml_fence_variants_parsed():
    base = {
        "id": "TC-SC-001", "title": "SC-001 t", "priority": "P1",
        "type": "功能", "preconditions": [], "steps": ["s"],
        "expected": "e", "design_method": "场景法", "requirement_ref": "R1",
    }
    body = yaml.safe_dump(base, allow_unicode=True, sort_keys=False)
    for fence in ("``` yaml\n", "```YAML\n", "```yml\n", "```  yaml \n"):
        text = "# testcases\n" + fence + body + "```\n"
        cases = parse_cases_text(text)
        assert len(cases) == 1 and cases[0]["id"] == "TC-SC-001", fence


def test_sc_id_regex_supports_four_digits():
    assert SC_ID_RE.findall("SC-1000 与 SC-999") == ["SC-1000", "SC-999"]
    assert SC_ID_RE.fullmatch("SC-1000")


# ── 摄入修复（BOM / docx 表格 / .doc 明确拒绝） ──


def test_bom_text_file_reads_without_feff(tmp_path):
    path = tmp_path / "req.md"
    path.write_bytes("# 标题\nR1".encode("utf-8-sig"))
    text = read_document(path)
    assert not text.startswith("﻿")
    assert text.startswith("# 标题")


def test_doc_rejected_with_clear_message(tmp_path):
    path = tmp_path / "legacy.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0binary")
    with pytest.raises(ValueError, match="docx"):
        read_document(path)


def test_docx_tables_extracted(tmp_path):
    docx = pytest.importorskip("docx")
    doc = docx.Document()
    doc.add_paragraph("概述")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "接口"
    table.cell(0, 1).text = "说明"
    table.cell(1, 0).text = "/login"
    table.cell(1, 1).text = "登录"
    path = tmp_path / "prd.docx"
    doc.save(str(path))
    text = read_document(path)
    assert "概述" in text
    assert "/login" in text and "登录" in text  # 表格内容不再丢失


# ── 任务存储容错（chat.jsonl 坏行） ──


def test_corrupt_chat_line_skipped(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = store.create()
    store.append_chat(job.id, "user", "你好")
    with store.chat_path(job.id).open("a", encoding="utf-8") as handle:
        handle.write('{"ts": "x", "role": "user", "content": "半截")\n')  # 坏行
    store.append_chat(job.id, "assistant", "回复")
    rows = store.load_chat(job.id)
    contents = [r["content"] for r in rows]
    assert contents == ["你好", "回复"]


# ── start_run 互斥（P0：并发双启动不再双跑） ──


def test_concurrent_start_run_only_one_wins(tmp_path):
    started = threading.Event()
    release = threading.Event()

    class GatedLLM:
        def complete(self, system, user):
            started.set()
            assert release.wait(timeout=5)
            raise RuntimeError("LLM API 错误 (500): gated")

    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=GatedLLM, max_pipeline=2)
    job = store.create()
    store.save_upload(job.id, "req.md", b"# hello\n")

    results: list[str] = []
    barrier = threading.Barrier(2)

    def starter():
        barrier.wait()
        try:
            service.start_run(job.id, "requirements")
            results.append("ok")
        except RuntimeError:
            results.append("rejected")

    threads = [threading.Thread(target=starter) for _ in range(2)]
    for t in threads:
        t.start()
    # 等流水线真正跑起来再放行，保证第二个请求一定面对 running 状态
    started.wait(timeout=5)
    release.set()
    for t in threads:
        t.join(timeout=10)
    assert sorted(results) == ["ok", "rejected"]
    service.shutdown()


# ── 对话不再把 failed 洗白成 ready ──


def test_chat_on_failed_job_keeps_failed(tmp_path):
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}))
    job = store.create()
    store.save_upload(job.id, "req.md", b"# hello\n")
    store.update(job.id, lambda m: setattr(m, "status", "failed"))
    result = service.chat(job.id, "补充用例")
    assert result["job"]["status"] == "failed"


# ── 飞书鉴权（P0：缺 token 不再放行）与文件类型过滤 ──


def _feishu_event(monkeypatch, token_env, payload):
    from qagent.server import feishu

    monkeypatch.setenv("FEISHU_VERIFICATION_TOKEN", token_env)
    store = JobStore(Path("/tmp/qagent-test-nonexistent-jobs"))
    service = QAgentService(store, llm_factory=lambda: MockLLM({}))
    return feishu.handle_feishu_event(service, payload, {})


def test_feishu_missing_token_rejected(monkeypatch):
    payload = {"type": "url_verification", "challenge": "c1"}
    assert "error" in _feishu_event(monkeypatch, "secret", payload)


def test_feishu_wrong_token_rejected(monkeypatch):
    payload = {"token": "wrong", "type": "url_verification", "challenge": "c1"}
    assert "error" in _feishu_event(monkeypatch, "secret", payload)


def test_feishu_correct_token_passes(monkeypatch):
    payload = {"token": "secret", "type": "url_verification", "challenge": "c1"}
    assert _feishu_event(monkeypatch, "secret", payload).get("challenge") == "c1"


def test_feishu_unsupported_file_type_rejected_before_download(monkeypatch, tmp_path):
    from qagent.server import feishu

    monkeypatch.setenv("FEISHU_VERIFICATION_TOKEN", "secret")

    def _boom(*args, **kwargs):
        raise AssertionError("不应下载不支持的文件类型")

    monkeypatch.setattr(feishu, "download_message_file", _boom)
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}))
    payload = {
        "token": "secret",
        "header": {"event_type": "im.message.receive_v1"},
        "event": {"message": {
            "chat_id": "oc1", "message_type": "file", "message_id": "m1",
            "content": json.dumps({"file_key": "fk", "file_name": "virus.exe"}),
        }, "sender": {}},
    }
    result = feishu.handle_feishu_event(service, payload, {})
    assert result.get("ignored") == "unsupported_file_type"
    assert store.list_jobs() == []


# ── HTTP 层 4xx 语义（坏 ID / 坏 JSON / 处理器异常兜底） ──


class _Client:
    def __init__(self, port):
        self._port = port

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()


@pytest.fixture
def http_server(tmp_path):
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}), max_pipeline=1)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), create_handler(service))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield _Client(httpd.server_address[1])
    httpd.shutdown()
    httpd.server_close()
    service.shutdown()


def test_get_job_with_invalid_id_returns_400(http_server):
    status, body = http_server.request("GET", "/api/jobs/short1")  # 长度不足 _SAFE_ID
    assert status == 400
    assert "error" in json.loads(body)


def test_delete_job_with_invalid_id_returns_400(http_server):
    status, _ = http_server.request("DELETE", "/api/jobs/short1")
    assert status == 400


def test_settings_invalid_json_returns_400(http_server):
    status, body = http_server.request(
        "POST", "/api/settings", body=b"{not json",
        headers={"Content-Type": "application/json"},
    )
    assert status == 400


def test_feishu_handler_exception_returns_200(http_server, monkeypatch):
    from qagent.server import app as app_mod

    def _boom(service, payload, headers):
        raise RuntimeError("内部错误")

    monkeypatch.setattr(app_mod, "handle_feishu_event", _boom)
    status, body = http_server.request(
        "POST", "/api/feishu/event", body=b"{}",
        headers={"Content-Type": "application/json"},
    )
    assert status == 200  # 飞书重试风暴防线：处理器异常也回 200
    assert json.loads(body).get("ok") is False


def test_stop_after_validated_at_entry(http_server, tmp_path):
    store = JobStore(tmp_path / "jobs2")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}))
    job = store.create()
    with pytest.raises(ValueError, match="无效停止点"):
        service.start_run(job.id, "requirements", stop_after="nope")
    service.shutdown()


def test_upload_ignores_unsupported_and_reports(tmp_path):
    from qagent.server.app import _uploads_from_multipart

    boundary = "----B"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="files"; filename="a.md"\r\n'
        "Content-Type: text/markdown\r\n\r\n# a\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="files"; filename="b.exe"\r\n'
        "Content-Type: application/octet-stream\r\n\r\nMZ\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    uploads, skipped = _uploads_from_multipart(body, f"multipart/form-data; boundary={boundary}")
    assert [name for name, _ in uploads] == ["a.md"]
    assert skipped == ["b.exe"]
