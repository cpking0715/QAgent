"""生成质量回归评测集（结构基线）。

用 MockLLM 的批次合成能力（__matrix_batch__ / __cases_batch__）驱动
完整流水线跑出"多批次真实形状"（20 需求 → 矩阵 2 批 → 用例 2 批），
对产物做结构性度量并与 tests/fixtures/quality-baseline.json 基线对比。

边界声明：本评测守的是**管线机制**（分批、合并、覆盖契约、finalize、
校验、导出），不是 LLM 语义质量——Mock 内容是合成的。语义质量评分
依赖真实 LLM 运行数据（run-metrics.json 积累），属远期目标。

基线漂移是显式动作：调整 CASE_BATCH_SIZE / MATRIX_REQ_BATCH / 批次
prompt 等导致结构性指标变化时，需有意识地更新基线 JSON 并在 PR 说明。
"""

from __future__ import annotations

import json
from pathlib import Path

from qagent.agent.llm import MockLLM
from qagent.agent.runner import QAgentRunner
from qagent.config import LLMConfig, QAgentConfig
from qagent.parsing import (
    is_stub_case,
    parse_cases,
    parse_cases_text,
    parse_coverage_matrix,
    parse_coverage_matrix_text,
    parse_review_trace,
)
from qagent.validation import full_validate

FIXTURES = Path(__file__).parent / "fixtures"
REPO = Path(__file__).resolve().parents[1]
BASELINE_PATH = FIXTURES / "quality-baseline.json"

PLAN_R_COUNT = 20  # 20 需求：矩阵 2 批（16+4）、用例 2 批（12+8），必然多批


def _config(tmp_path: Path) -> QAgentConfig:
    return QAgentConfig(
        workspace=REPO,
        input_dir=REPO / "input",
        output_dir=tmp_path / "output",
        schema_path=REPO / "templates" / "testcase.schema.yaml",
        templates_dir=REPO / "templates",
        retry_limit=2,
        llm=LLMConfig(),
    )


def _plan_text(r_count: int) -> str:
    reqs = "\n".join(f"R{i}: 评测需求条目 {i} 的可验证行为" for i in range(1, r_count + 1))
    return f"""# 测试方案（评测）

```requirements
{reqs}
```

## 1. 需求来源

- 来源文件：评测合成输入

## 2. 需求条目清单

## 3. 测试目标

验证各需求条目主流程。

## 4. 测试范围

**包含：** R1~R{r_count} 主流程。

**不包含：** 第三方内部实现。

## 5. 测试类型与策略

功能为主，接口与边界按条目性质覆盖。

## 6. 测试设计技术选择

等价类、边界值、场景法。

## 7. 入口/出口准则

需求评审通过；用例全部执行通过。

## 8. 风险概述

详见 risk.md。
"""


def _risk_text_low() -> str:
    return """# 风险分析（评测）

## 1. 风险清单

| 编号 | 风险描述 | 影响度 | 可能性 | 风险分 | 分区 | 关联需求 | 对应用例优先级 |
|------|---------|--------|--------|--------|------|---------|---------------|
| RK1 | 评测低风险一 | 2 | 2 | 4 | LOW | R1 | P2 |
| RK2 | 评测低风险二 | 2 | 1 | 2 | LOW | R2 | P2 |
"""


def _requirement_text() -> str:
    return "# 评测需求文档\n\n包含 {} 条可验证需求条目，用于多批次评测。\n".format(PLAN_R_COUNT)


def _load_baseline() -> dict:
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def test_mock_batch_synthesis_from_markers():
    """合成器独立可测：从批次标记提取 R/SC 并产出可解析内容。"""
    matrix_prompt_user = (
        "请生成完整的 coverage-matrix.md。\n"
        "本批只覆盖这些需求（每个至少 1 行）：R17, R18\n"
        "--- 其余上下文 ---\n"
    )
    mock = MockLLM({"__matrix_batch__": "1"})
    matrix_md = mock.complete("sys", matrix_prompt_user)
    rows = parse_coverage_matrix_text(matrix_md)
    assert [r.requirement_id for r in rows] == ["R17", "R18"]

    cases_prompt_user = (
        "请生成 testcases.md（本批）。\n"
        "【本批场景】SC-017、SC-018\n"
        "| 场景ID | 需求 | 场景 | 类别 | 优先级 | 判定方式 |\n"
        "|--------|------|------|------|--------|----------|\n"
        "| SC-017 | R17 | 场景 | Happy | P1 | 判定 |\n"
        "| SC-018 | R18 | 场景 | Happy | P1 | 判定 |\n"
    )
    mock2 = MockLLM({"__cases_batch__": "1"})
    cases_md = mock2.complete("sys", cases_prompt_user)
    cases = parse_cases_text(cases_md)
    assert [c["id"] for c in cases] == ["TC-SC-017", "TC-SC-018"]
    assert cases[0]["title"].startswith("SC-017")
    assert cases[0]["requirement_ref"] == "R17"


def test_quality_baseline_multibatch_pipeline(tmp_path):
    """评测主用例：20 需求全流程 → 结构指标不低于基线。"""
    config = _config(tmp_path)
    config.output_dir.mkdir(parents=True, exist_ok=True)
    requirement_md = tmp_path / "requirement.md"
    requirement_md.write_text(_requirement_text(), encoding="utf-8")

    treq_fixture = (FIXTURES / "test-requirements-generated.md").read_text(encoding="utf-8")
    mock = MockLLM({
        "test-requirements": treq_fixture,
        "test-plan": _plan_text(PLAN_R_COUNT),
        "risk.md": _risk_text_low(),
        "__matrix_batch__": "1",
        "__cases_batch__": "1",
    })
    runner = QAgentRunner(config, mock)
    result = runner.run(requirement_md, start_from="requirements")
    assert result.success, result.errors

    # ── 结构度量 ──
    rows = parse_coverage_matrix(config.coverage_matrix_path)
    cases = parse_cases(config.testcases_path)
    outcome = full_validate(config)
    review_rows = parse_review_trace(config.qa_review_path)
    review_text = config.qa_review_path.read_text(encoding="utf-8")
    stubs = sum(1 for c in cases if is_stub_case(c))

    current = {
        "plan_r_items": PLAN_R_COUNT,
        "matrix_rows": len(rows),
        "case_count": len(cases),
        "stub_cases": stubs,
        "validation_errors": len(outcome.errors),
        "review_gaps": sum(1 for r in review_rows if r.verdict == "GAP"),
        "review_weak": sum(1 for r in review_rows if r.verdict == "WEAK"),
        "matrix_batches": result.metrics["batches"]["matrix"]["total"],
        "matrix_batches_failed": result.metrics["batches"]["matrix"]["failed"],
        "case_batches": result.metrics["batches"]["cases"]["total"],
        "case_batches_failed": result.metrics["batches"]["cases"]["failed"],
        "steps_missing": [
            step for step in (
                "test_requirements", "test_plan", "risk", "coverage_matrix",
                "testcases", "qa_review", "validate", "export",
            ) if step not in result.metrics["steps"]
        ],
        "id_unique": len({c["id"] for c in cases}) == len(cases),
        "xlsx_exists": config.testcases_xlsx_path.is_file(),
    }

    # ── 与基线对比（配置型指标相等，缺陷型不高于，覆盖型不少于） ──
    baseline = _load_baseline()
    diffs = []
    for key, kind, label in [
        ("matrix_rows", "==", "矩阵行数"),
        ("case_count", "==", "用例数"),
        ("matrix_batches", "==", "矩阵批次数"),
        ("case_batches", "==", "用例批次数"),
        ("stub_cases", "<=", "占位用例"),
        ("review_gaps", "<=", "Review GAP"),
        ("review_weak", "<=", "Review WEAK"),
        ("validation_errors", "<=", "校验错误"),
        ("matrix_batches_failed", "==", "矩阵失败批次"),
        ("case_batches_failed", "==", "用例失败批次"),
    ]:
        actual, expected = current[key], baseline[key]
        ok = {
            "==": lambda: actual == expected,
            "<=": lambda: actual <= expected,
        }[kind]()
        if not ok:
            diffs.append(f"{label}: 当前 {actual} {'!=' if kind == '==' else '>'} 基线 {expected}")
    assert not diffs, (
        "结构基线回退（调整批次大小/prompt 属预期时，更新 tests/fixtures/quality-baseline.json）：\n"
        + "\n".join(diffs)
    )
    assert current["steps_missing"] == []
    assert current["id_unique"]
    assert current["xlsx_exists"]
    # 每行恰好 1 条：切片合成保证 1:1
    assert len(cases) == len(rows)
