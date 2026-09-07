"""HIGH/CRITICAL 风险覆盖自愈回归：保底用例、无效关联、复合优先级、消息可行动。"""

from __future__ import annotations

from pathlib import Path

from qagent.parsing import CoverageRow, RiskItem, parse_risks
from qagent.schema import load_schema
from qagent.validation import ensure_risk_coverage, validate_risk_coverage

REPO = Path(__file__).resolve().parents[1]
SCHEMA = load_schema(REPO / "templates" / "testcase.schema.yaml")


def _risk(rid="RK2", zone="HIGH", refs=("R2",), case_priority="P1", desc="重复注册"):
    return RiskItem(
        risk_id=rid, description=desc, impact=4, probability=3, score=12,
        zone=zone, requirement_refs=list(refs), case_priority=case_priority,
    )


def _case(cid="TC-SC-001", ref="R1", priority="P1", title="SC-001 用例"):
    return {
        "id": cid, "title": title, "priority": priority, "type": "功能",
        "preconditions": [], "steps": ["执行"], "expected": "通过",
        "design_method": "场景法", "requirement_ref": ref,
    }


_ROWS = [
    CoverageRow("SC-001", "R1", "注册", "Happy", "P1", "成功"),
    CoverageRow("SC-002", "R2", "重复注册", "Negative", "P1", "被拒绝"),
]


def test_high_risk_missing_p1_case_gets_fallback_case():
    """关联用例只有 P2：自动补 TC-RK 保底用例（P1，挂关联需求）。"""
    cases = [_case("TC-SC-001", "R2", priority="P2", title="SC-002 重复注册提示")]
    cases, notes = ensure_risk_coverage(cases, [_risk()], SCHEMA, _ROWS)
    assert any(n.startswith("风险保底：RK2") for n in notes)
    added = [c for c in cases if c["id"].startswith("TC-RK-")]
    assert len(added) == 1
    assert added[0]["priority"] == "P1"
    assert added[0]["requirement_ref"] == "R2"
    assert "RK2" in added[0]["title"]
    # 再跑一次幂等：已有 P1 关联用例，不再补
    cases2, notes2 = ensure_risk_coverage(cases, [_risk()], SCHEMA, _ROWS)
    assert notes2 == [] and len(cases2) == len(cases)


def test_critical_risk_prefers_p0():
    risk = _risk(rid="RK1", zone="CRITICAL", refs=("R3",))
    rows = [CoverageRow("SC-003", "R3", "锁定", "Negative", "P1", "锁定提示")]
    cases, notes = ensure_risk_coverage([], [risk], SCHEMA, rows)
    assert cases[0]["priority"] == "P0"
    assert "已补" in notes[0]


def test_invalid_requirement_ref_reports_actionable_note():
    """关联需求不在矩阵中：不硬造用例，给可行动的缺口说明。"""
    cases, notes = ensure_risk_coverage([], [_risk(refs=("R99",))], SCHEMA, _ROWS)
    assert cases == []
    assert any("R99" in n and "无法自动补齐" in n for n in notes)


def test_composite_case_priority_fallback_matches():
    """「对应用例优先级」写 P0/P1 复合值时按拆分匹配，不再误报。"""
    risks = [_risk(refs=(), case_priority="P0/P1")]
    cases = [_case("TC-SC-001", "R1", priority="P1")]
    errors, _ = validate_risk_coverage(cases, risks, SCHEMA)
    assert errors == []


def test_error_message_names_refs_and_action():
    risks = [_risk()]
    errors, _ = validate_risk_coverage([_case("TC-SC-001", "R1", "P1")], risks, SCHEMA)
    assert errors, "应报出风险覆盖缺口"
    assert "R2" in errors[0] and "补 ['P0', 'P1']" in errors[0]


def test_parse_risks_real_fixture_shape():
    risks = parse_risks(Path("tests/fixtures/risk.md"))
    zones = {(r.risk_id, r.zone, tuple(r.requirement_refs)) for r in risks}
    assert ("RK1", "CRITICAL", ("R3",)) in zones
    assert ("RK2", "HIGH", ("R1",)) in zones
