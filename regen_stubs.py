# -*- coding: utf-8 -*-
"""针对 testcases.md 中的占位用例做定向重生成：
   占位行 → 按 12 行/批重调 LLM → 行映射 → 替换占位 → 循环直到清零或满轮数。
   运行：.venv/Scripts/python.exe regen_stubs.py [输出目录]（默认 output/vgenesis）
"""
from __future__ import annotations

import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

QAGENT = Path(__file__).resolve().parent
sys.path.insert(0, str(QAGENT))

from qagent.config import resolve_config                     # noqa: E402
from qagent.parsing import (                                 # noqa: E402
    is_stub_case, parse_cases, parse_coverage_matrix,
    parse_requirement_items, render_testcases_md, render_coverage_table,
    merge_cases, normalize_case, owned_scenario_ids, fill_missing_cases,
)
from qagent.agent.prompts import build_testcases_prompt, extract_document  # noqa: E402
from qagent.agent.llm import OpenAILLM                       # noqa: E402
from qagent.agent.runner import keep_one_case_per_row        # noqa: E402

OUT = QAGENT / (sys.argv[1] if len(sys.argv) > 1 else "output/vgenesis")
BATCH = 12
ROUNDS = 6
CONC = 3

config = resolve_config()
llm = OpenAILLM(config.llm)
treq = (OUT / "test-requirements.md").read_text(encoding="utf-8")
plan = (OUT / "test-plan.md").read_text(encoding="utf-8")
risk = (OUT / "risk.md").read_text(encoding="utf-8")
all_rows = {r.scenario_id: r for r in parse_coverage_matrix(OUT / "coverage-matrix.md")}
req_items = parse_requirement_items(OUT / "test-plan.md")
req_ids = {rid for rid, _ in req_items}
sc_to_req = {r.scenario_id: r.requirement_id for r in all_rows.values()}


def gen_batch(chunk):
    matrix_slice = render_coverage_table(chunk)
    req_ids_batch = sorted({r.requirement_id for r in chunk})
    sys_p, user_p = build_testcases_prompt(
        treq, plan, risk, matrix_slice, config, requirement_ids=req_ids_batch)
    raw = extract_document(llm.complete(sys_p, user_p))
    from qagent.parsing import parse_cases_text
    incoming = parse_cases_text(raw)
    kept = keep_one_case_per_row(incoming, chunk)
    for c in kept:
        if not is_stub_case(c):
            normalize_case(c, req_ids, sc_to_req, req_items=req_items)
    return kept


def main() -> None:
    for round_no in range(1, ROUNDS + 1):
        cases = parse_cases(OUT / "testcases.md")
        stub_rows = [all_rows[sid] for c in cases if is_stub_case(c)
                     for sid in owned_scenario_ids(c) if sid in all_rows]
        # 兜底：通过 id 反查（TC-SC-012 → SC-012）
        if not stub_rows:
            for c in cases:
                if is_stub_case(c) and c["id"].startswith("TC-SC-"):
                    sid = "SC-" + c["id"].split("-", 2)[2]
                    if sid in all_rows:
                        stub_rows.append(all_rows[sid])
        stub_rows = list({r.scenario_id: r for r in stub_rows}.values())
        real = [c for c in cases if not is_stub_case(c)]
        print(f"第 {round_no} 轮：占位 {len(stub_rows)}，真实 {len(real)}")
        if not stub_rows:
            break
        chunks = [stub_rows[i:i + BATCH] for i in range(0, len(stub_rows), BATCH)]
        fresh: list[dict] = []
        with ThreadPoolExecutor(max_workers=CONC) as pool:
            futs = [pool.submit(gen_batch, ch) for ch in chunks]
            for f in as_completed(futs):
                try:
                    fresh.extend(f.result())
                except Exception as exc:  # noqa: BLE001
                    print("  批次异常:", str(exc)[:120])
        fresh_real = [c for c in fresh if not is_stub_case(c)]
        merged = merge_cases(real, fresh_real)
        # 仍缺的行补占位，保持 183 行完整
        have = {sid for c in merged for sid in owned_scenario_ids(c)}
        from qagent.parsing import fill_missing_cases
        merged = fill_missing_cases(merged, list(all_rows.values()))
        (OUT / "testcases.md").write_text(render_testcases_md(merged), encoding="utf-8")
        print(f"  本轮补回真实用例 {len(fresh_real)} 条")
        time.sleep(2)
    cases = parse_cases(OUT / "testcases.md")
    stubs = [c for c in cases if is_stub_case(c)]
    print(f"完成：真实 {len(cases) - len(stubs)}/{len(cases)}，占位 {len(stubs)}")


if __name__ == "__main__":
    main()
