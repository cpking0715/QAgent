"""第三迭代回归：分页/搜索、chat 增量读取、运行指标落盘、只读分享、CI 矩阵。"""

from __future__ import annotations

import http.client
import io
import json
import os
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from qagent.agent.llm import MockLLM, OpenAILLM
from qagent.config import LLMConfig, resolve_config
from qagent.server.app import create_handler
from qagent.server.jobs import JobStore
from qagent.server.service import QAgentService
from fixtures_loader import mock_responses


# ── 分页 / 搜索 ──


def _mk_jobs(service, store, n, owner="u1"):
    ids = []
    for i in range(n):
        job = service.create_job(owner, [(f"需求文档{i}.md", f"# 文档{i}\n".encode("utf-8"))], title=f"任务{i}")
        ids.append(job["id"])
    return ids


def test_list_jobs_pagination_and_search(tmp_path):
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}), max_pipeline=1)
    _mk_jobs(service, store, 5)

    full = service.list_jobs(limit=None)
    assert full["total"] == 5 and len(full["jobs"]) == 5

    page = service.list_jobs(limit=2, offset=0)
    assert page["total"] == 5 and len(page["jobs"]) == 2
    page2 = service.list_jobs(limit=2, offset=2)
    assert len(page2["jobs"]) == 2
    # 分页拼接不重不漏
    ids = [j["id"] for j in page["jobs"]] + [j["id"] for j in page2["jobs"]]
    assert len(set(ids)) == 4

    hits = service.list_jobs(q="任务3")
    assert hits["total"] == 1 and hits["jobs"][0]["title"] == "任务3"

    by_id = service.list_jobs(q=full["jobs"][0]["id"])
    assert by_id["total"] == 1

    assert service.list_jobs(q="不存在关键词xx")["total"] == 0
    service.shutdown()


def test_jobs_api_pagination_params(tmp_path):
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}), max_pipeline=1)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), create_handler(service))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)

        def get(path):
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.read()

        status, body = get("/api/jobs?limit=1&offset=0&q=")
        assert status == 200
        data = json.loads(body)
        assert "jobs" in data and "total" in data

        status, _ = get("/api/jobs?limit=abc")
        assert status == 400
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        service.shutdown()


# ── chat.jsonl 增量读取 ──


def test_load_chat_incremental_append(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = store.create()
    store.append_chat(job.id, "user", "一")
    first = store.load_chat(job.id)
    assert [r["content"] for r in first] == ["一"]

    store.append_chat(job.id, "assistant", "二")
    second = store.load_chat(job.id)
    assert [r["content"] for r in second] == ["一", "二"]

    store.append_chat(job.id, "user", "三")
    third = store.load_chat(job.id)
    assert [r["content"] for r in third] == ["一", "二", "三"]


def test_load_chat_incremental_skips_partial_line(tmp_path):
    """写一半的行不进缓存也不破坏游标：写完整后能正确补上。"""
    store = JobStore(tmp_path / "jobs")
    job = store.create()
    store.append_chat(job.id, "user", "完整")
    assert len(store.load_chat(job.id)) == 1
    with store.chat_path(job.id).open("a", encoding="utf-8") as handle:
        handle.write('{"ts": "x", "role": "user"')  # 半截行（无换行）
    partial = store.load_chat(job.id)
    assert [r["content"] for r in partial] == ["完整"]
    store.append_chat(job.id, "assistant", "补上")  # 触发 mtime 变化
    final = store.load_chat(job.id)
    assert [r["content"] for r in final] == ["完整", "补上"]


def test_load_chat_full_reparse_after_truncation(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = store.create()
    store.append_chat(job.id, "user", "旧")
    store.load_chat(job.id)
    store.chat_path(job.id).write_text(
        json.dumps({"ts": "t", "role": "user", "content": "新"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    rows = store.load_chat(job.id)
    assert [r["content"] for r in rows] == ["新"]


# ── 运行指标落盘 ──


def _wait_terminal(service, job_id, timeout=10):
    for _ in range(int(timeout / 0.05)):
        got = service.get_job(job_id)
        if got["status"] in {"ready", "failed", "cancelled"}:
            return got
        time.sleep(0.05)
    return service.get_job(job_id)


def test_run_metrics_written_after_pipeline(tmp_path, mock_responses):
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM(mock_responses), max_pipeline=1)
    job = service.create_job("t", [("需求文档.md", "# 登录\n- 账号密码登录\n".encode("utf-8"))])
    service.start_run(job["id"], "requirements")
    got = _wait_terminal(service, job["id"])
    assert got["status"] == "ready", got.get("error")

    metrics = json.loads((store.job_dir(job["id"]) / "run-metrics.json").read_text(encoding="utf-8"))
    assert metrics["status"] == "ready"
    assert metrics["steps"], "缺少步骤耗时"
    assert metrics["steps"]["test_requirements"] >= 0
    assert metrics["case_count"] > 0
    assert "stub_cases" in metrics
    assert metrics["llm"]["calls"] > 0
    assert metrics["llm"]["completion_chars"] > 0
    assert metrics["duration_seconds"] >= 0
    assert metrics["from_step"] == "requirements"
    service.shutdown()


def test_llm_usage_captured_from_non_stream_body(monkeypatch):
    def fake_urlopen(request, timeout):
        return io.BytesIO(json.dumps({
            "choices": [{"message": {"content": "ok结果"}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 7},
        }).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("OPENAI_API_KEY", os.environ.get("OPENAI_API_KEY") or "qagent-test-stub")
    llm = OpenAILLM(LLMConfig(retries=0, stream=False))
    assert llm.complete("sys", "user") == "ok结果"
    assert llm.stats["calls"] == 1
    assert llm.stats["prompt_tokens"] == 120
    assert llm.stats["completion_tokens"] == 7
    assert llm.stats["completion_chars"] == len("ok结果")
    assert llm.stats["prompt_chars"] == len("sysuser")


def test_llm_stats_failures_counted(monkeypatch):
    def fake_urlopen(request, timeout):
        raise urllib.error.URLError("conn refused")

    import urllib.error
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("OPENAI_API_KEY", os.environ.get("OPENAI_API_KEY") or "qagent-test-stub")
    llm = OpenAILLM(LLMConfig(retries=1, backoff_seconds=0, stream=False))
    with pytest.raises(RuntimeError):
        llm.complete("sys", "user")
    assert llm.stats["calls"] == 2  # 1 次原始 + 1 次重试
    assert llm.stats["failures"] == 2


# ── 只读分享 ──


@pytest.fixture
def shared_server(tmp_path, monkeypatch):
    """配置口令的隔离服务：用于验证分享凭证的鉴权语义。"""
    monkeypatch.setenv("QAGENT_TOKEN", "main-secret")
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}), max_pipeline=1)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), create_handler(service))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    class C:
        def __init__(self, token=None, share=None):
            self.token, self.share = token, share

        def request(self, method, path, body=None):
            headers = {"Content-Type": "application/json"}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            if self.share:
                headers["X-QAgent-Share"] = self.share
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

    yield C, store, service
    httpd.shutdown()
    httpd.server_close()
    service.shutdown()


def test_share_flow_read_only(shared_server, tmp_path):
    Client, store, service = shared_server
    owner = Client(token="main-secret")
    job = service.create_job("u1", [("需求文档.md", "# 登录\n".encode("utf-8"))])
    store.append_chat(job["id"], "assistant", "范围确认中")
    job_id = job["id"]

    # 无凭证访问 → 401
    anon = Client()
    status, _ = anon.request("GET", f"/api/jobs/{job_id}")
    assert status == 401

    # 创建分享 → token
    status, body = owner.request("POST", f"/api/jobs/{job_id}/share", b"{}")
    assert status == 200
    share_token = json.loads(body)["share_token"]

    # 分享视图：200 + 脱敏（无 owner/日志/分享凭证本身）
    viewer = Client(share=share_token)
    status, body = viewer.request("GET", f"/api/jobs/{job_id}")
    assert status == 200
    data = json.loads(body)
    assert data["shared_view"] is True
    for key in ("owner", "feishu_user_id", "share_token", "logs"):
        assert key not in data
    assert any(c["content"] == "范围确认中" for c in data["chat"])

    # 分享凭证可下载产物（存在的前提是产物在；用 inputs 列表里的文件走 artifacts 校验失败属预期）
    status, body = viewer.request("GET", f"/api/jobs/{job_id}/artifacts/test-plan.md")
    assert status in {200, 404}  # 产物未生成时 404，凭证有效时不 401/403

    # 分享凭证不能做任何写操作与列表访问
    status, _ = viewer.request("POST", f"/api/jobs/{job_id}/run", json.dumps({"from": "requirements"}).encode())
    assert status == 401
    status, _ = viewer.request("DELETE", f"/api/jobs/{job_id}")
    assert status == 401
    status, _ = viewer.request("GET", "/api/jobs")
    assert status == 401

    # 撤销后立即失效
    status, _ = owner.request("DELETE", f"/api/jobs/{job_id}/share")
    assert status == 200
    status, _ = viewer.request("GET", f"/api/jobs/{job_id}")
    assert status == 401


def test_share_wrong_token_rejected(shared_server):
    Client, store, service = shared_server
    owner = Client(token="main-secret")
    job = service.create_job("u1", [("需求文档.md", "# 登录\n".encode("utf-8"))])
    owner.request("POST", f"/api/jobs/{job['id']}/share", b"{}")
    viewer = Client(share="wrong-token")
    status, _ = viewer.request("GET", f"/api/jobs/{job['id']}")
    assert status == 401  # 兜底校验不过 → 维持主鉴权 401


def test_share_requires_main_auth(shared_server):
    Client, store, service = shared_server
    anon = Client()
    job = service.create_job("u1", [("需求文档.md", "# 登录\n".encode("utf-8"))])
    status, _ = anon.request("POST", f"/api/jobs/{job['id']}/share", b"{}")
    assert status == 401  # 创建分享本身必须持主口令
