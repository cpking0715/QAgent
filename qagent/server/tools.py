"""对话修订工具：只改当前 Job 产物，再校验导出。"""

from __future__ import annotations

import re
import shutil
from dataclasses import replace
from pathlib import Path

from qagent.config import QAgentConfig, resolve_config
from qagent.exporters import export_cases_xlsx
from qagent.parsing import (
    fill_missing_cases,
    merge_cases,
    normalize_case,
    parse_cases,
    parse_coverage_matrix,
    parse_requirement_ids,
    parse_requirement_items,
    render_qa_review_md,
    render_testcases_md,
)
from qagent.schema import load_schema
from qagent.server.jobs import JobStore
from qagent.server.scope import line_matches_query
from qagent.validation import full_validate


def _write_cases_and_xlsx(config: QAgentConfig, cases: list[dict]) -> None:
    config.testcases_path.write_text(render_testcases_md(cases), encoding="utf-8")
    export_cases_xlsx(
        config.testcases_xlsx_path,
        load_schema(config.schema_path),
        cases,
    )


def job_config(store: JobStore, job_id: str) -> QAgentConfig:
    base = resolve_config()
    # replace 透传 base 的全部字段（含 prompt/llm 新配置），只重定向 job 目录
    return replace(
        base,
        workspace=store.job_dir(job_id),
        input_dir=store.input_dir(job_id),
        output_dir=store.output_dir(job_id),
    )


def read_artifact(store: JobStore, job_id: str, name: str, query: str = "") -> str:
    aliases = {
        "plan": "test-plan.md",
        "test-plan": "test-plan.md",
        "cases": "testcases.md",
        "testcases": "testcases.md",
        "matrix": "coverage-matrix.md",
        "risk": "risk.md",
        "review": "qa-review.md",
        "requirements": "test-requirements.md",
    }
    filename = aliases.get(name, name)
    path = store.output_dir(job_id) / Path(filename).name
    if not path.is_file():
        return f"产物不存在: {filename}"
    text = path.read_text(encoding="utf-8")
    if query:
        hits = [
            line for line in text.splitlines()
            if line_matches_query(line, query)
        ]
        if not hits:
            return f"{filename} 中未找到 {query!r}"
        return "\n".join(hits[:40])
    if len(text) > 6000:
        return text[:6000] + "\n…(已截断)"
    return text


def patch_plan(
    store: JobStore,
    job_id: str,
    add: list[dict[str, str]] | None = None,
    edit: dict[str, str] | None = None,
) -> str:
    path = store.output_dir(job_id) / "test-plan.md"
    if not path.is_file():
        raise FileNotFoundError("还没有 test-plan.md")
    text = path.read_text(encoding="utf-8")
    match = re.search(r"```requirements\s*\n(.*)\n```", text, re.DOTALL)
    if not match:
        raise ValueError("test-plan.md 缺少 requirements 块")
    lines = match.group(1).splitlines()
    by_id: dict[str, str] = {}
    order: list[str] = []
    for line in lines:
        if ":" not in line or line.strip().startswith("#"):
            continue
        rid, desc = line.split(":", 1)
        rid = rid.strip()
        if rid:
            order.append(rid)
            by_id[rid] = desc.strip()
    for item in add or []:
        rid = str(item.get("id") or "").strip()
        desc = str(item.get("text") or item.get("desc") or "").strip()
        if not rid or not desc:
            continue
        if rid not in by_id:
            order.append(rid)
        by_id[rid] = desc
    for rid, desc in (edit or {}).items():
        if rid in by_id and desc:
            by_id[rid] = desc
    block = "\n".join(f"{rid}: {by_id[rid]}" for rid in order if rid in by_id)
    new_text = text[: match.start(1)] + block + text[match.end(1) :]
    path.write_text(new_text, encoding="utf-8")
    return f"已更新需求条目 {len(order)} 条"


def upsert_cases(store: JobStore, job_id: str, incoming: list[dict]) -> str:
    config = job_config(store, job_id)
    # 新增用例依赖方案（requirement_ref 归一）与矩阵（场景→需求映射），缺一拒绝写入，
    # 防止在空任务上凭空造出无追溯的孤儿用例文件（中间产物可能在 .qagent/ 下）
    plan_path = config.resolve_artifact(config.test_plan_path)
    matrix_path = config.resolve_artifact(config.coverage_matrix_path)
    if not plan_path.is_file():
        raise FileNotFoundError("还没有 test-plan.md，无法新增用例（请先完成方案阶段）")
    if not matrix_path.is_file():
        raise FileNotFoundError("还没有 coverage-matrix.md，无法校验用例追溯")
    existing: list[dict] = []
    if config.testcases_path.is_file():
        existing = parse_cases(config.testcases_path)
    req_items = parse_requirement_items(plan_path)
    req_ids = {rid for rid, _ in req_items} or parse_requirement_ids(plan_path)
    sc_to_req = {
        row.scenario_id: row.requirement_id
        for row in parse_coverage_matrix(matrix_path)
    }
    cleaned = [
        normalize_case(dict(case), req_ids, sc_to_req, req_items=req_items)
        for case in incoming
    ]
    merged = merge_cases(existing, cleaned)
    _write_cases_and_xlsx(config, merged)
    return f"用例已合并，当前 {len(merged)} 条"


def delete_cases(store: JobStore, job_id: str, ids: list[str]) -> str:
    config = job_config(store, job_id)
    if not config.testcases_path.is_file():
        raise FileNotFoundError("还没有 testcases.md")
    drop = {str(i) for i in ids}
    cases = [c for c in parse_cases(config.testcases_path) if str(c.get("id")) not in drop]
    _write_cases_and_xlsx(config, cases)
    return f"已删除 {sorted(drop)}，剩余 {len(cases)} 条"


def validate_and_export(store: JobStore, job_id: str, fill_gaps: bool = True) -> dict:
    config = job_config(store, job_id)
    warnings: list[str] = []
    cases: list[dict] | None = None
    rows = None
    # 产物不完整时必须如实报告缺失，不能静默跳过校验后兜底返回成功
    matrix_path = config.resolve_artifact(config.coverage_matrix_path)
    missing = [
        name for name, path in (
            ("testcases.md", config.testcases_path),
            ("coverage-matrix.md", matrix_path),
        ) if not path.is_file()
    ]
    # 只解析一次，供补齐/渲染/导出共用（校验仍独立读盘验证真实产物）
    if not missing:
        cases = parse_cases(config.testcases_path)
        rows = parse_coverage_matrix(matrix_path)
        plan_path = config.resolve_artifact(config.test_plan_path)
        if fill_gaps and plan_path.is_file():
            req_items = parse_requirement_items(plan_path)
            req_ids = {rid for rid, _ in req_items}
            sc_to_req = {row.scenario_id: row.requirement_id for row in rows}
            for case in cases:
                normalize_case(case, req_ids, sc_to_req, req_items=req_items)
            cases = fill_missing_cases(cases, rows)
            for case in cases:
                normalize_case(case, req_ids, sc_to_req, req_items=req_items)
            _write_cases_and_xlsx(config, cases)
    treq_path = config.resolve_artifact(config.test_requirements_path)
    if treq_path.is_file():
        from qagent.exporters.mindmap import write_requirements_xmind

        write_requirements_xmind(
            treq_path,
            config.test_requirements_xmind_path,
        )
    if cases is not None and rows is not None:
        config.qa_review_path.write_text(
            render_qa_review_md(rows, cases), encoding="utf-8",
        )
        outcome = full_validate(config)
        errors, warnings = outcome.errors, outcome.warnings
        export_cases_xlsx(
            config.testcases_xlsx_path,
            load_schema(config.schema_path),
            cases,
        )
        if errors:
            store.refresh_artifacts(job_id)
            return {"ok": False, "errors": errors, "warnings": warnings}
        store.refresh_artifacts(job_id)
        return {"ok": True, "errors": [], "warnings": warnings}
    store.refresh_artifacts(job_id)
    return {
        "ok": False,
        # incomplete：缺产物类失败。已写入的内容有效（如 patch_plan 只依赖方案），
        # 调用方不应据此回滚，只如实提示缺什么
        "incomplete": True,
        "errors": [f"缺少 {name}，无法校验导出" for name in missing],
        "warnings": warnings,
    }


def snapshot_output(store: JobStore, job_id: str) -> Path:
    src = store.output_dir(job_id)
    snap = src / ".snapshot"
    if snap.exists():
        shutil.rmtree(snap)
    snap.mkdir(parents=True)
    for item in src.iterdir():
        if item.name.startswith("."):
            continue
        dest = snap / item.name
        if item.is_file():
            shutil.copy2(item, dest)
        elif item.is_dir():
            shutil.copytree(item, dest)
    return snap


def restore_snapshot(store: JobStore, job_id: str) -> None:
    src = store.output_dir(job_id)
    snap = src / ".snapshot"
    if not snap.is_dir():
        return
    for item in src.iterdir():
        if item.name.startswith("."):
            continue
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    for item in snap.iterdir():
        dest = src / item.name
        if item.is_file():
            shutil.copy2(item, dest)
        else:
            shutil.copytree(item, dest)
