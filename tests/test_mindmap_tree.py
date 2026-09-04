"""需求导图细化回归：分类分组、多级子节点、右向树结构。"""

from __future__ import annotations

import json
import zipfile

from qagent.exporters.mindmap import (
    _bullet_nodes,
    _table_nodes,
    write_requirements_xmind,
)


FUNC_TABLE = """| 编号 | 模块 | 测试要点 | 优先级 | 来源文档 |
|------|------|---------|--------|---------|
| F1 | 注册 | 正确手机号注册成功 | P0 | PRD |
| F2 | 注册 | 重复注册被拒 | P1 | 设计 |
| F3 | 验证码 | 验证码 5 分钟过期 | P1 | PRD |
"""

API_TABLE = """| 编号 | Method | Path | 场景摘要 | 必测场景 |
|------|--------|------|---------|---------|
| A1 | POST | /api/register | 创建注册成功 | 正常/参数缺失/越权 |
"""

MATRIX_TABLE = """| 模块 | 功能 | 接口 | 边界 | 异常 |
|------|-----|-----|-----|-----|
| 注册 | ✓ | ✓ | ✓ | ✓ |
"""


def test_table_grouped_by_category_with_detail_children():
    """分类列（模块）→ 中间层分组；编号并入条目；其余列降为子节点。"""
    nodes = _table_nodes(FUNC_TABLE)
    assert [n["text"] for n in nodes] == ["注册（2）", "验证码（1）"]
    f1 = nodes[0]["children"][0]
    assert f1["text"] == "F1 正确手机号注册成功"  # 分组后条目不再重复分类名
    assert {c["text"] for c in f1["children"]} == {"优先级：P0", "来源文档：PRD"}


def test_table_split_scene_column_into_siblings():
    """必测场景含 / 时拆成多个兄弟子节点（多子节点）。"""
    nodes = _table_nodes(API_TABLE)
    item = nodes[0]
    assert item["text"] == "A1 创建注册成功"
    texts = [c["text"] for c in item["children"]]
    assert texts == ["Method：POST", "Path：/api/register", "必测场景·正常", "必测场景·参数缺失", "必测场景·越权"]


def test_table_checkmark_matrix_collapses_to_coverage_child():
    nodes = _table_nodes(MATRIX_TABLE)
    assert nodes[0]["text"] == "注册"
    assert nodes[0]["children"][0]["text"] == "覆盖：功能、接口、边界、异常"


def test_table_unique_category_becomes_prefix_not_layer():
    nonfunc = """| 类型 | 是否必测 | 指标/要求 | 测试方法 |
|------|---------|----------|---------|
| 性能 | 是 | P95 < 500ms | 压测 |
"""
    nodes = _table_nodes(nonfunc)
    assert nodes[0]["text"] == "性能 P95 < 500ms"  # 唯一分类作前缀，不加空层
    assert {c["text"] for c in nodes[0]["children"]} == {"是否必测：是", "测试方法：压测"}


def test_bullet_nesting_becomes_hierarchy():
    body = "- 上传\n  - 文件大小 4MB 临界\n  - 空文件拒绝\n- 下载\n  - 断点续传"
    nodes = _bullet_nodes(body)
    assert [n["text"] for n in nodes] == ["上传", "下载"]
    assert [c["text"] for c in nodes[0]["children"]] == ["文件大小 4MB 临界", "空文件拒绝"]


def test_requirements_xmind_is_right_tree(tmp_path):
    """XMind sheet 声明右向逻辑树（logic-right），分组与深度保留。"""
    req = tmp_path / "test-requirements.md"
    req.write_text(
        "# 测试需求：演示\n\n"
        "## 3. 功能测试要点清单\n\n" + FUNC_TABLE + "\n"
        "## 5. 边界与异常测试清单\n\n"
        "| 编号 | 关联功能 | 边界/异常点 | 测试数据示例 |\n"
        "|------|---------|------------|-------------|\n"
        "| B1 | 注册 | 文件大小 4MB 临界 | 3.9MB / 4MB / 4.1MB |\n"
        "| B2 | 注册 | 空文件被拒绝 | 0 字节文件 |\n"
        "| B3 | 验证码 | 验证码过期后提交 | 过期 +1s |\n",
        encoding="utf-8",
    )
    out = tmp_path / "test-requirements.xmind"
    write_requirements_xmind(req, out)
    with zipfile.ZipFile(out) as zf:
        content = json.loads(zf.read("content.json"))
    sheet = content[0]
    assert sheet["structure"] == "logic-right"
    root = sheet["rootTopic"]

    def depth(node):
        ch = node.get("children", {}).get("attached", [])
        return 1 + max((depth(c) for c in ch), default=0)

    def find(node, text):
        if node["title"] == text:
            return node
        for c in node.get("children", {}).get("attached", []):
            found = find(c, text)
            if found:
                return found
        return None

    assert depth(root) >= 4  # 根→清单→分组→条目→数据子节点
    group = find(root, "注册（2）")   # 同模块多行 → 分组层出现
    assert group and group["children"]["attached"]
    item = find(root, "B1 文件大小 4MB 临界")
    assert item
    assert {c["title"] for c in item["children"]["attached"]} == {
        "测试数据示例·3.9MB", "测试数据示例·4MB", "测试数据示例·4.1MB",
    }
