"""质量护栏 / 上下文护栏 / 飞书去重 / SSE done 帧 / 任务清理 回归测试。"""

from __future__ import annotations

import http.client
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from qagent.agent.llm import MockLLM
from qagent.agent.prompts import _batch_context, _bounded
from qagent.agent.runner import QAgentRunner
from qagent.config import QAgentConfig, resolve_config
from qagent.parsing import (
    CoverageRow,
    case_from_matrix_row,
    is_stub_case,
    render_qa_review_md,
    stub_case_ratio,
)
from qagent.server.app import create_handler
from qagent.server.jobs import JobStore
from qagent.server.service import QAgentService
from qagent.validation import validate_cases
from qagent.schema import load_schema


# ── 质量护栏：stub 可见性与门禁 ──


def _row(i: int) -> CoverageRow:
    return CoverageRow(f"SC-{i:03d}", "R1", f"场景{i}", "功能", "P1", "预期")


def _real_case(i: int) -> dict:
    return {
        "id": f"TC-SC-{i:03d}", "title": f"SC-{i:03d} 真实用例", "priority": "P1",
        "type": "功能", "preconditions": [], "steps": ["打开页面", "执行操作"],
        "expected": "通过", "design_method": "场景法", "requirement_ref": "R1",
    }


def test_is_stub_case_and_ratio():
    stub = case_from_matrix_row(_row(1))
    assert is_stub_case(stub)
    assert not is_stub_case(_real_case(1))
    assert stub_case_ratio([stub, _real_case(2)]) == 0.5
    assert stub_case_ratio([]) == 0.0


def test_review_marks_stub_as_weak_with_summary():
    rows = [_row(1), _row(2)]
    cases = [_real_case(1), case_from_matrix_row(_row(2))]
    review = render_qa_review_md(rows, cases)
    assert "| SC-001 | TC-SC-001 | COVERED |" in review
    assert "| SC-002 | TC-SC-002 | WEAK |" in review
    assert "脚本兜底用例：1 条" in review and "50%" in review


def test_validate_reports_stub_ratio_as_warning_not_error(tmp_path):
    config = resolve_config(workspace=tmp_path)
    schema = load_schema(config.schema_path)
    cases = [_real_case(1)] + [case_from_matrix_row(_row(i)) for i in range(2, 6)]
    errors, warnings = validate_cases(cases, {"R1"}, schema, config)
    ratio_warnings = [w for w in warnings if "占位用例占比" in w]
    assert ratio_warnings, warnings
    assert not any("占位用例占比" in e for e in errors)


def test_stub_gate_only_applies_to_generated_cases(tmp_path):
    """生成路径超阈值 → 硬错误（含 SC 编号供定向重生成）；复用路径 → 放行。"""
    from types import SimpleNamespace

    config = resolve_config(workspace=tmp_path)
    runner = QAgentRunner(config, MockLLM({}))
    rows = [_row(i) for i in range(1, 6)]
    cases = [_real_case(1)] + [case_from_matrix_row(rows[i]) for i in range(1, 5)]

    gate = runner._stub_gate_errors(SimpleNamespace(
        cases_generated=True, cases=cases, matrix_rows=rows,
    ))
    assert gate and "SC-002" in gate[0] and "80%" in gate[0]

    # 用户自带产物复用：不出硬门禁
    assert runner._stub_gate_errors(SimpleNamespace(
        cases_generated=False, cases=cases, matrix_rows=rows,
    )) == []


def test_stub_gate_passes_below_threshold(tmp_path):
    from types import SimpleNamespace

    config = resolve_config(workspace=tmp_path)
    runner = QAgentRunner(config, MockLLM({}))
    cases = [_real_case(i) for i in range(1, 5)] + [case_from_matrix_row(_row(5))]

    assert runner._stub_gate_errors(SimpleNamespace(
        cases_generated=True, cases=cases,
    )) == []


# ── 上下文护栏 ──


def test_bounded_keeps_all_section_headers():
    text = (
        "# 标题\n引言\n\n"
        "## 第1章\n" + ("内容甲" * 100) + "\n\n"
        "## 第2章\n" + ("内容乙" * 100) + "\n\n"
        "## 第3章\n结尾要点\n"
    )
    out = _bounded(text, 400)
    assert len(out) <= 400 + 100  # 预算 + 标记余量
    assert "## 第1章" in out and "## 第2章" in out and "## 第3章" in out
    assert "已按预算截断" in out


def test_bounded_no_sections_falls_back_to_head():
    out = _bounded("纯文本" * 2000, 100)
    assert len(out) <= 100 + 60
    assert "已按预算截断" in out


def test_batch_context_full_mode_auto_downgrades(tmp_path):
    config = resolve_config(workspace=tmp_path)
    config.prompt_context_mode = "full"
    config.prompt_full_max_chars = 500
    config.prompt_treq_budget = 200
    config.prompt_plan_budget = 150
    config.prompt_risk_budget = 150
    treq = "# 需求\n" + "很长的测试需求 " * 100
    plan = "```requirements\nR1: x\n```\n" + "很长的方案 " * 100
    risk = "# 风险\n" + "很长的风险 " * 100
    t, p, r = _batch_context(config, treq, plan, risk, ["R1"])
    total = len(t) + len(p) + len(r)
    assert total < len(treq) + len(plan) + len(risk)  # 已降级裁剪
    assert "R1: x" in p  # requirements 块按批过滤后仍在
    assert total <= 200 + 150 + 150 + 300  # 各预算 + 截断标记余量


def test_batch_context_full_mode_within_limit_untouched(tmp_path):
    config = resolve_config(workspace=tmp_path)
    config.prompt_context_mode = "full"
    config.prompt_full_max_chars = 100000
    treq, plan, risk = "# 需求", "```requirements\nR1: x\n```", "# 风险"
    t, p, r = _batch_context(config, treq, plan, risk, ["R1"])
    assert (t, p, r) == (treq, plan, risk)


# ── 飞书消息去重 ──


def _feishu_msg(message_id: str, text: str = "你好") -> dict:
    return {
        "header": {"event_type": "im.message.receive_v1"},
        "event": {"message": {
            "chat_id": "oc-dedup", "message_id": message_id,
            "message_type": "text",
            "content": json.dumps({"text": text}),
        }, "sender": {}},
    }


def test_feishu_duplicate_message_ignored(tmp_path, monkeypatch):
    from qagent.server import feishu

    monkeypatch.delenv("FEISHU_VERIFICATION_TOKEN", raising=False)
    monkeypatch.setattr(feishu, "reply_text", lambda *a, **k: None)
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}))
    payload = _feishu_msg("msg-001")

    first = feishu.handle_feishu_event(service, payload, {})
    assert first.get("ok") is True and not first.get("deduped")

    second = feishu.handle_feishu_event(service, payload, {})
    assert second.get("deduped") is True

    other = feishu.handle_feishu_event(service, _feishu_msg("msg-002"), {})
    assert other.get("ok") is True and not other.get("deduped")


# ── SSE 终态 done 帧 ──


def test_sse_emits_explicit_done_event(tmp_path):
    store = JobStore(tmp_path / "jobs")
    service = QAgentService(store, llm_factory=lambda: MockLLM({}), max_pipeline=1)
    job = store.create()
    store.save_upload(job.id, "req.md", b"# hi\n")  # uploaded 即终态
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), create_handler(service))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        conn.request("GET", f"/api/jobs/{job.id}/events")
        resp = conn.getresponse()
        assert resp.status == 200
        body = resp.read().decode("utf-8")
        conn.close()
        assert "data: " in body
        assert "event: done" in body
    finally:
        httpd.shutdown()
        httpd.server_close()
        service.shutdown()


# ── 任务清理 prune ──


def test_jobs_prune_respects_age_status_and_dry_run(tmp_path):
    store = JobStore(tmp_path / "jobs")
    old_ready = store.create(title="old")
    old_failed = store.create(title="old-failed")
    fresh = store.create(title="fresh")
    running = store.create(title="running")
    store.save_upload(old_ready.id, "req.md", b"x" * 1024)
    store.save_upload(old_failed.id, "req.md", b"y" * 2048)
    day_ago = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    for job_id in (old_ready.id, old_failed.id):
        store.update(job_id, lambda m, v=day_ago: setattr(m, "created_at", v))
    store.update(old_failed.id, lambda m: setattr(m, "status", "failed"))
    store.update(running.id, lambda m: setattr(m, "status", "running"))

    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    removed, freed = store.prune(cutoff, dry_run=True)
    assert sorted(removed) == sorted([old_ready.id, old_failed.id])
    assert freed > 1024
    # dry-run 不动盘
    assert store.load(old_ready.id).id == old_ready.id

    removed2, _ = store.prune(cutoff, dry_run=False)
    assert sorted(removed2) == sorted([old_ready.id, old_failed.id])
    with pytest.raises(FileNotFoundError):
        store.load(old_ready.id)
    # 新任务与运行中任务保留
    assert store.load(fresh.id).id == fresh.id
    assert store.load(running.id).status == "running"


def test_cli_jobs_prune_dry_run_default(tmp_path, capsys):
    from qagent.cli import build_parser

    store = JobStore(tmp_path / "jobs")
    job = store.create(title="x")
    store.update(job.id, lambda m: setattr(
        m, "created_at", (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()))
    parser = build_parser()
    args = parser.parse_args([
        "jobs", "--jobs-dir", str(tmp_path / "jobs"), "prune", "--before", "30d",
    ])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and "1 个任务" in out
    assert store.load(job.id).id == job.id  # 未真正删除
