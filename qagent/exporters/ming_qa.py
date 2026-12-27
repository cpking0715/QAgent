"""ming-qa 导出器：把 QAgent 用例导出成 ming-qa 的 .qa-agent/cases/<module>.json。

定位：QAgent 负责「需求 → 用例设计」，ming-qa 负责「用例 → 脚本 → 执行 → 报告」，
本导出器是两个工具之间的管道适配层。字段映射原则：同名原样保留，QAgent 独有
字段（type/design_method/requirement_ref）以扩展字段透传不丢失，ming-qa 侧执行
才有的事实（每步 expected、风险编号、执行结果）留空由下游补齐，不硬造。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from qagent.exporters import ExportContext


class MingQaExporter:
    """导出为 ming-qa cases JSON；status 默认 draft，确认后导出传 confirmed。"""

    def __init__(self, status: str = "draft") -> None:
        if status not in ("draft", "confirmed"):
            raise ValueError(f"status 只能是 draft/confirmed，收到: {status}")
        self._status = status

    def export(self, ctx: ExportContext) -> Path:
        cases = [
            _to_ming_qa_case(case, module=ctx.output_path.stem, status=self._status)
            for case in ctx.cases
        ]
        # oracle 汇总：每条用例的 expected 即其验证基准，去重保序
        oracles = list(dict.fromkeys(
            str(case.get("expected") or "") for case in ctx.cases if case.get("expected")
        ))
        requirement_refs = sorted({
            ref.strip()
            for case in ctx.cases
            for ref in str(case.get("requirement_ref") or "").split(",")
            if ref.strip()
        })
        payload = {
            "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "status": self._status,
            "module": ctx.output_path.stem,
            "scope": {
                "description": (
                    "由 QAgent 从需求文档生成的业务用例"
                    + (f"（需求追溯: {', '.join(requirement_refs)}）" if requirement_refs else "")
                ),
                "businessMainPath": "",
                "blockers": [],
                "oracles": oracles,
            },
            "cases": cases,
            "openQuestions": [],
        }
        ctx.output_path.parent.mkdir(parents=True, exist_ok=True)
        ctx.output_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return ctx.output_path


def _as_list(value: object) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _to_ming_qa_case(case: dict, module: str, status: str) -> dict:
    """QAgent 用例（dict）→ ming-qa 单条用例结构。

    单条字段满足 ming-qa validate-cases 的必填集：title/module/type/priority/
    layer/automation/status/source；automation=candidate 时 expected 必须是
    断言数组（与 businessAssertions 同源）。
    """
    expected = str(case.get("expected") or "")
    preconditions = [str(item) for item in _as_list(case.get("preconditions"))]
    steps_text = [str(item) for item in _as_list(case.get("steps"))]
    requirement_refs = [
        ref.strip()
        for ref in str(case.get("requirement_ref") or "").split(",")
        if ref.strip()
    ]
    return {
        "id": str(case.get("id") or ""),
        "priority": str(case.get("priority") or ""),
        "status": status,
        "title": str(case.get("title") or ""),
        "module": module,
        # QAgent 用例是业务级、不预设实现层；分层由 ming-qa spec-task 阶段决定
        "layer": "unknown",
        "automation": "candidate",
        "source": ["qagent export"],
        # QAgent 用例无角色维度，留空由下游结合产品语境补
        "businessActor": "",
        "operationPath": str(case.get("title") or ""),
        "preconditions": preconditions,
        "businessStateBefore": "；".join(preconditions),
        "businessAction": "；".join(steps_text),
        "businessStateAfter": expected,
        # steps 逐步 expected 是执行侧事实（QAgent 只定整体预期），留给
        # ming-qa 的 generate-spec-tasks 阶段补齐
        "steps": [
            {"step": index, "action": action, "expected": None}
            for index, action in enumerate(steps_text, start=1)
        ],
        "businessAssertions": [expected] if expected else [],
        # ming-qa 校验器要求 automation∈{automated,candidate} 的用例带断言数组
        "expected": [expected] if expected else [],
        "risk": None,
        "coveredRisks": [],
        "openQuestions": [],
        # QAgent 独有字段透传，保住 设计方法/用例类型/需求追溯 三条信息链
        "requirementRefs": requirement_refs,
        "type": str(case.get("type") or ""),
        "designMethod": str(case.get("design_method") or ""),
        "result": {"executedAt": None, "outcome": None},
    }
