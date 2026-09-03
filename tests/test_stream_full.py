"""实时过程不截断回归：完整累积、步骤归档、结束后落盘 stream-log.md。"""

from __future__ import annotations

import time

from qagent.agent.llm import MockLLM
from qagent.server.jobs import JobStore
from qagent.server.service import QAgentService
from fixtures_loader import mock_responses


def _service(tmp_path):
    store = JobStore(tmp_path / "jobs")
    return store, QAgentService(store, llm_factory=lambda: MockLLM({}), max_pipeline=1)


def test_live_accumulates_without_truncation(tmp_path):
    store, service = _service(tmp_path)
    holder = {"step": "6/9 testcases"}
    cb = service._make_live_cb("job-x", holder, "tail")
    for _ in range(5):
        cb("字" * 1000)
    snap = service._live_snapshot("job-x")
    assert len(snap["tail"]) == 5000  # 不再是 400 字尾巴
    assert snap["since"] > 0 and snap["since"] <= time.time()
    service.shutdown()


def test_live_step_archives_previous_step(tmp_path):
    store, service = _service(tmp_path)
    cb = service._make_live_cb("job-x", {"step": "2/9 test_plan"}, "tail")
    cb("方案内容")
    service._make_live_cb("job-x", {"step": "2/9 test_plan"}, "thinking")("思考内容")
    service._live_step("job-x", "3/9 risk")
    snap = service._live_snapshot("job-x")
    assert len(snap["history"]) == 1
    assert snap["history"][0]["step"] == "2/9 test_plan"
    assert snap["history"][0]["tail"] == "方案内容"
    assert snap["history"][0]["thinking"] == "思考内容"
    assert snap["tail"] == "" and snap["thinking"] == ""
    assert snap["step"] == "3/9 risk"
    service.shutdown()


def test_empty_step_not_archived(tmp_path):
    store, service = _service(tmp_path)
    service._live_step("job-x", "8/9 validate")  # 无任何流式内容
    service._live_step("job-x", "9/9 export")
    assert service._live_snapshot("job-x")["history"] == []
    service.shutdown()


def test_stream_log_written_and_exposed(tmp_path, mock_responses):
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(
        store, llm_factory=lambda: MockLLM(mock_responses), max_pipeline=1,
    )
    job = service.create_job("t", [("需求文档.md", "# 需求\n- 账号密码登录\n".encode("utf-8"))])
    service.start_run(job["id"], "requirements")
    for _ in range(200):
        got = service.get_job(job["id"])
        if got["status"] in {"ready", "failed", "cancelled"}:
            break
        time.sleep(0.05)
    assert got["status"] == "ready", got.get("error")

    log_path = store.output_dir(job["id"]) / "stream-log.md"
    assert log_path.is_file()
    text = log_path.read_text(encoding="utf-8")
    assert "生成过程记录" in text
    assert "## " in text and "### 输出" in text  # 各步骤归档 + 输出全文
    got = service.get_job(job["id"])
    assert got["stream_log"] == "stream-log.md"
    assert got.get("live") is None  # 终态后 live 清空，过程已落盘
    service.shutdown()
