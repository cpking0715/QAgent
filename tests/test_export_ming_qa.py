"""ming-qa 导出器契约测试：固定输入 → 固定 JSON 结构。

锁的是两个工具之间的管道契约：字段映射规则变了（改名/漏字段/硬造执行侧事实）
这里必须红，避免静默破坏 ming-qa 侧的用例消费。
"""

import json
from pathlib import Path

import pytest

from qagent.cli import build_parser, cmd_export
from qagent.config import resolve_config
from qagent.exporters import ExportContext, get_exporter
from qagent.exporters.ming_qa import MingQaExporter
from qagent.parsing import parse_cases
from qagent.schema import load_schema

FIXTURES = Path(__file__).parent / "fixtures"
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def valid_cases():
    return parse_cases(FIXTURES / "testcases-valid.md")


def _export(cases, tmp_path, status="draft"):
    config = resolve_config()
    schema = load_schema(config.schema_path)
    out = tmp_path / "registration.json"
    exporter = MingQaExporter(status=status)
    exporter.export(ExportContext(output_path=out, schema=schema, cases=cases))
    return json.loads(out.read_text(encoding="utf-8"))


def test_顶层结构与元信息(valid_cases, tmp_path):
    payload = _export(valid_cases, tmp_path)
    assert payload["module"] == "registration"
    assert payload["status"] == "draft"
    assert payload["generatedAt"]  # ISO 时间戳存在即可，不锁具体值
    assert payload["scope"]["oracles"]  # expected 汇总进 oracle
    assert "QAgent" in payload["scope"]["description"]


def test_单条用例字段映射(valid_cases, tmp_path):
    payload = _export(valid_cases, tmp_path)
    first = payload["cases"][0]
    # 同名字段原样
    assert first["id"] == "TC-REG-001"
    assert first["priority"] == "P0"
    assert first["title"] == first["operationPath"]
    # 整体预期 → 断言；逐步 expected 是执行侧事实，必须留空不硬造
    assert first["businessAssertions"] == ["注册成功"]
    assert first["expected"] == ["注册成功"]
    assert first["businessStateAfter"] == "注册成功"
    assert all(step["expected"] is None for step in first["steps"])
    assert first["steps"][0] == {"step": 1, "action": "输入未注册手机号", "expected": None}
    # 执行结果必须初始为空
    assert first["result"] == {"executedAt": None, "outcome": None}


def test_ming_qa校验器必填集齐(valid_cases, tmp_path):
    """单条用例必须带齐 ming-qa validate-cases 的必填字段与合法枚举值。"""
    payload = _export(valid_cases, tmp_path)
    for case in payload["cases"]:
        assert case["module"] == payload["module"]
        assert case["layer"] == "unknown"
        assert case["automation"] == "candidate"
        assert case["source"] == ["qagent export"]
        assert case["status"] in {"draft", "confirmed"}


def test_QAgent独有字段透传不丢失(valid_cases, tmp_path):
    payload = _export(valid_cases, tmp_path)
    first = payload["cases"][0]
    assert first["requirementRefs"] == ["R1"]
    assert first["designMethod"] == "等价类"
    assert first["type"] == "功能"


def test_需求追溯汇总进scope(valid_cases, tmp_path):
    payload = _export(valid_cases, tmp_path)
    assert "R1" in payload["scope"]["description"]


def test_status透传与非法值(valid_cases, tmp_path):
    assert _export(valid_cases, tmp_path, status="confirmed")["status"] == "confirmed"
    with pytest.raises(ValueError, match="draft/confirmed"):
        MingQaExporter(status="bogus")


def test_注册进导出器工厂():
    exporter = get_exporter("ming-qa")
    assert isinstance(exporter, MingQaExporter)
    with pytest.raises(ValueError, match="ming-qa"):
        get_exporter("nope")


def test_CLI导出冒烟(tmp_path):
    """CLI 全链路：parse → export --format ming-qa → 文件可解析。"""
    out = tmp_path / "cases" / "smoke.json"
    parser = build_parser()
    args = parser.parse_args([
        "export", str(FIXTURES / "testcases-valid.md"),
        "--out", str(out),
        "--format", "ming-qa",
        "--force",
        "--out-dir", str(tmp_path),
    ])
    assert cmd_export(args) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["module"] == "smoke"
    assert payload["cases"]
