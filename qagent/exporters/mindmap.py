"""从测试需求生成 Draw.io / OPML / XMind 思维导图。"""

from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path
from uuid import uuid4
from xml.sax.saxutils import escape

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_LIST = re.compile(r"^(\s*)([-*+]|\d+\.)\s+(.*)$")
_SKIP_SECTIONS = ("文档来源", "覆盖矩阵")


def write_requirements_drawio(req_path: Path, drawio_path: Path) -> Path:
    """根据 test-requirements.md 写出 Draw.io。"""
    text = req_path.read_text(encoding="utf-8")
    tree = _build_requirements_tree(text)
    drawio_path.parent.mkdir(parents=True, exist_ok=True)
    drawio_path.write_text(_render_drawio(tree), encoding="utf-8")
    return drawio_path


def _first_heading(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def _h2_sections(text: str) -> list[tuple[str, str]]:
    sections: list[tuple[str, str]] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("## "):
            title = line[3:].strip()
            title = re.sub(r"^\d+\.\s*", "", title)
            body_lines: list[str] = []
            for nxt in lines[i + 1:]:
                if nxt.startswith("## "):
                    break
                body_lines.append(nxt)
            sections.append((title, "\n".join(body_lines).strip()))
    return sections


def _is_sep_row(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "") or "-") for c in cells)


_EMPTY_CELLS = {"", "-", "无", "/", "—"}
_GROUP_HEADERS = ("模块", "分类", "关联功能", "类型")
_ID_COL_MARKS = ("编号", "ID", "预备")
_DESC_HEADERS = ("测试要点", "场景摘要", "边界/异常点", "边界/异常", "描述摘要", "功能点", "要点", "指标/要求", "说明")
_SPLIT_CHILD_HEADERS = ("必测场景", "测试数据示例")


def _is_empty(value: str) -> bool:
    return not value or value.strip() in _EMPTY_CELLS


def _table_rows(body: str) -> tuple[list[str], list[list[str]]]:
    header: list[str] | None = None
    rows: list[list[str]] = []
    for line in body.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip().replace("**", "") for c in line.strip().strip("|").split("|")]
        if _is_sep_row(cells):
            continue
        if header is None:
            header = cells
            continue
        if any(cells):
            rows.append(cells)
    return (header or []), rows


def _id_cols(header: list[str], rows: list[list[str]]) -> set[int]:
    out: set[int] = set()
    for i, h in enumerate(header):
        # 优先级（P0/P1）形似编号，但语义是子节点信息，永不当作编号列
        if any(k in h for k in ("优先", "级别", "等级")):
            continue
        if any(m.lower() in h.lower() for m in _ID_COL_MARKS):
            out.add(i)
            continue
        vals = [v for v in (r[i] if i < len(r) else "" for r in rows) if not _is_empty(v)]
        if vals and all(re.fullmatch(r"[A-Za-z]{1,4}-?\d+", v) for v in vals):
            out.add(i)
    return out


def _group_col(header: list[str], rows: list[list[str]], id_cols: set[int]) -> int | None:
    for i, h in enumerate(header):
        if i in id_cols:
            continue
        if any(g in h for g in _GROUP_HEADERS):
            if any(not _is_empty(v) for v in (r[i] if i < len(r) else "" for r in rows)):
                return i
    return None


def _desc_col(
    header: list[str], rows: list[list[str]], id_cols: set[int], group_col: int | None,
) -> int | None:
    candidates = [
        i for i, h in enumerate(header)
        if i not in id_cols and i != group_col
        and any(not _is_empty(v) for v in (r[i] if i < len(r) else "" for r in rows))
    ]
    for i in candidates:
        if any(d in header[i] for d in _DESC_HEADERS):
            return i
    # 跳过 ✓/- 覆盖矩阵列（全列都是勾选记号，不适合当条目描述）
    candidates = [
        i for i in candidates
        if any(v not in {"✓", "✔", "-"} for v in (r[i] if i < len(r) else "" for r in rows))
    ]
    return candidates[0] if candidates else None


def _table_nodes(body: str) -> list[dict]:
    """表格 → 分类分组的层级节点（导图从"节→行"两层变为最多四层）。

    - 分类列（模块/分类/关联功能/类型）作为中间层；每行唯一时降级为条目前缀
    - 编号列（F1/A1/B1/PRE-1…）并入条目文本
    - 其余非空列降为条目的子节点；「必测场景/测试数据示例」等含 / 的
      取值再拆成多个兄弟子节点
    - ✓/- 覆盖矩阵归并为单个「覆盖：功能、接口…」子节点
    """
    header, rows = _table_rows(body)
    if not header or not rows:
        return []
    id_cols = _id_cols(header, rows)
    group_col = _group_col(header, rows, id_cols)
    desc_col = _desc_col(header, rows, id_cols, group_col)

    def row_node(cells: list[str], prefix: str = "") -> dict:
        cid = next(
            (cells[i] for i in sorted(id_cols) if i < len(cells) and not _is_empty(cells[i])),
            "",
        )
        desc = ""
        if desc_col is not None and desc_col < len(cells) and not _is_empty(cells[desc_col]):
            desc = cells[desc_col]
        text = " ".join(part for part in (prefix, cid, desc) if part)
        children: list[dict] = []
        covered: list[str] = []
        for i, h in enumerate(header):
            if i in id_cols or i == desc_col or i == group_col or i >= len(cells):
                continue
            v = cells[i]
            if _is_empty(v):
                continue
            if v in {"✓", "✔", "Y", "y"}:
                covered.append(h)
                continue
            if any(s in h for s in _SPLIT_CHILD_HEADERS) and "/" in v:
                children.extend(
                    {"text": f"{h}·{part.strip()}"[:80], "children": []}
                    for part in v.split("/")
                    if part.strip() and not _is_empty(part.strip())
                )
            else:
                children.append({"text": f"{h}：{v}"[:80], "children": []})
        if covered:
            children.insert(0, {"text": "覆盖：" + "、".join(covered), "children": []})
        if not text:
            text = " / ".join(v for v in cells if not _is_empty(v))
        return {"text": text[:80], "children": children}

    if group_col is None:
        return [row_node(r) for r in rows]
    groups: dict[str, list[list[str]]] = {}
    for r in rows:
        key = r[group_col] if group_col < len(r) and not _is_empty(r[group_col]) else "其它"
        groups.setdefault(key, []).append(r)
    if len(groups) == len(rows):
        # 分类列每行唯一（如非功能清单的"类型"列）：作条目前缀，不加中间层
        return [row_node(r, prefix=key) for key, rs in groups.items() for r in rs]
    return [
        {"text": f"{key}（{len(nodes)}）", "children": nodes}
        for key, nodes in (
            (key, [row_node(r) for r in rs]) for key, rs in groups.items()
        )
    ]


def _bullet_nodes(body: str) -> list[dict]:
    """嵌套列表 → 同构层级（缩进即深度，支持多子节点）。"""
    nodes: list[dict] = []
    stack: list[tuple[int, dict]] = []
    for line in body.splitlines():
        m = re.match(r"^(\s*)[-*+]\s+(.*)$", line)
        if not m:
            continue
        text = re.sub(r"\*+", "", m.group(2)).strip()
        # 入口/出口准则的 checkbox 无导图价值
        text = re.sub(r"^\[[ xX]\]\s*", "", text)
        if not text or text == "无":
            continue
        indent = len(m.group(1).replace("\t", "  "))
        node = {"text": text[:80], "children": []}
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if stack:
            stack[-1][1]["children"].append(node)
        else:
            nodes.append(node)
        stack.append((indent, node))
    return nodes


def _section_nodes(title: str, body: str) -> list[dict]:
    if not body or body.strip() == "无":
        return []
    tables = _table_nodes(body)
    if tables:
        return tables
    bullets = _bullet_nodes(body)
    if bullets:
        return bullets
    snippet = re.sub(r"\*+", "", " ".join(body.split()))
    if snippet:
        return [{"text": snippet[:80], "children": []}]
    return []


def _build_requirements_tree(text: str) -> dict:
    title = _first_heading(text) or "测试需求"
    children: list[dict] = []
    for heading, body in _h2_sections(text):
        if any(skip in heading for skip in _SKIP_SECTIONS):
            continue
        nodes = _section_nodes(heading, body)
        if nodes:
            children.append({"text": heading, "children": nodes})
    if not children:
        children = [{"text": "（暂无要点）", "children": []}]
    return {"text": title, "children": children}


def markdown_to_opml(text: str) -> str:
    """把标题层级或嵌套列表 Markdown 转成 OPML 2.0。"""
    return _render_opml(parse_markdown_outline(text))


def markdown_to_drawio(text: str) -> str:
    """把标题层级或嵌套列表 Markdown 转成 Draw.io mxfile。"""
    return _render_drawio(parse_markdown_outline(text))


def markdown_to_xmind(text: str) -> bytes:
    """把标题层级或嵌套列表 Markdown 转成 XMind(.xmind) 二进制内容。

    返回的 bytes 是一个 ZIP 包，内含 ``content.json``，可直接存盘为 ``.xmind``。
    """
    return _render_xmind(parse_markdown_outline(text))


def write_xmind(source: Path, out: Path) -> Path:
    """把 Markdown 大纲（通用标题/嵌套列表）写入 ``.xmind`` 文件。"""
    text = source.read_text(encoding="utf-8")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(markdown_to_xmind(text))
    return out


def write_requirements_xmind(req_path: Path, xmind_path: Path) -> Path:
    """根据 test-requirements.md 写出与 Draw.io 同构的 XMind(.xmind)。"""
    text = req_path.read_text(encoding="utf-8")
    tree = _build_requirements_tree(text)
    xmind_path.parent.mkdir(parents=True, exist_ok=True)
    xmind_path.write_bytes(_render_xmind(tree))
    return xmind_path


_PLAN_SKIP_SECTIONS = ("需求来源",)
_PLAN_REQ_BLOCK_RE = re.compile(r"```requirements\s*\n(.*?)\n```", re.DOTALL)


def _plan_requirement_items(text: str) -> list[tuple[str, str]]:
    """提取 ```requirements 块中的 RID: 描述 条目（导图叶子）。"""
    match = _PLAN_REQ_BLOCK_RE.search(text)
    if not match:
        return []
    items: list[tuple[str, str]] = []
    for line in match.group(1).splitlines():
        if ":" not in line or line.strip().startswith("#"):
            continue
        rid, desc = line.split(":", 1)
        rid, desc = rid.strip(), desc.strip()
        if rid:
            items.append((rid, desc))
    return items


def _build_plan_tree(text: str) -> dict:
    """test-plan.md → 导图树：章节为分支，需求条目清单的 R 为叶子。

    通用 parse_markdown_outline 会跳过 fenced 块，R 清单（在
    ```requirements 块内）会整段丢失，因此方案导图走专用建树。
    """
    title = _first_heading(text) or "测试方案"
    children: list[dict] = []
    req_items = _plan_requirement_items(text)
    for heading, body in _h2_sections(text):
        if any(skip in heading for skip in _PLAN_SKIP_SECTIONS):
            continue
        if "需求条目" in heading and req_items:
            nodes = [
                {"text": f"{rid} {desc}"[:80], "children": []}
                for rid, desc in req_items
            ]
        else:
            nodes = _section_nodes(heading, body)
        if nodes:
            children.append({"text": heading, "children": nodes})
    if not children:
        children = [{"text": "（暂无要点）", "children": []}]
    return {"text": title, "children": children}


def write_plan_drawio(plan_path: Path, drawio_path: Path) -> Path:
    """根据 test-plan.md 写出与 XMind 同构的 Draw.io。"""
    text = plan_path.read_text(encoding="utf-8")
    tree = _build_plan_tree(text)
    drawio_path.parent.mkdir(parents=True, exist_ok=True)
    drawio_path.write_text(_render_drawio(tree), encoding="utf-8")
    return drawio_path


def write_plan_xmind(plan_path: Path, xmind_path: Path) -> Path:
    """根据 test-plan.md 写出测试方案思维导图 XMind(.xmind)。"""
    text = plan_path.read_text(encoding="utf-8")
    tree = _build_plan_tree(text)
    xmind_path.parent.mkdir(parents=True, exist_ok=True)
    xmind_path.write_bytes(_render_xmind(tree))
    return xmind_path


def parse_markdown_outline(text: str) -> dict:
    """解析 ATX 标题与 `-` / `*` / `1.` 嵌套列表为导图树。"""
    root = {"text": "导图", "children": []}
    stack: list[tuple[int, dict]] = [(0, root)]
    heading_level = 0
    list_indents: list[int] = []
    in_fence = False

    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped or stripped.startswith(">"):
            continue

        heading = _HEADING.match(raw)
        if heading:
            level = len(heading.group(1))
            node = {"text": _clean_md_text(heading.group(2)), "children": []}
            while stack and stack[-1][0] >= level:
                stack.pop()
            if not stack:
                stack = [(0, root)]
            stack[-1][1]["children"].append(node)
            stack.append((level, node))
            heading_level = level
            list_indents = []
            continue

        listed = _LIST.match(raw)
        if listed:
            indent = len(listed.group(1).replace("\t", "  "))
            while list_indents and list_indents[-1] > indent:
                list_indents.pop()
            if not list_indents or indent > list_indents[-1]:
                list_indents.append(indent)
            level = heading_level + len(list_indents)
            node = {"text": _clean_md_text(listed.group(3)), "children": []}
            while stack and stack[-1][0] >= level:
                stack.pop()
            if not stack:
                stack = [(0, root)]
            stack[-1][1]["children"].append(node)
            stack.append((level, node))

    children = root["children"]
    if len(children) == 1:
        return children[0]
    return root


def _clean_md_text(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"\s+#+\s*$", "", cleaned)
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    return cleaned.strip() or "未命名"


def _render_opml(node: dict) -> str:
    title = escape(str(node.get("text") or "导图"))
    body = _opml_outline(node, indent=2)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<opml version="2.0">\n'
        "  <head>\n"
        f"    <title>{title}</title>\n"
        "  </head>\n"
        "  <body>\n"
        f"{body}"
        "  </body>\n"
        "</opml>\n"
    )


def _opml_outline(node: dict, indent: int = 2) -> str:
    pad = "  " * indent
    text = escape(str(node["text"]), {'"': "&quot;"})
    children = node.get("children") or []
    if not children:
        return f'{pad}<outline text="{text}"/>\n'
    parts = [f'{pad}<outline text="{text}">\n']
    for child in children:
        parts.append(_opml_outline(child, indent + 1))
    parts.append(f"{pad}</outline>\n")
    return "".join(parts)


_DRAWIO_H_GAP = 56
_DRAWIO_V_GAP = 14
_DRAWIO_STYLES = (
    "rounded=1;whiteSpace=wrap;html=0;fillColor=#dae8fc;strokeColor=#6c8ebf;fontStyle=1;align=center;",
    "rounded=1;whiteSpace=wrap;html=0;fillColor=#fff2cc;strokeColor=#d6b656;align=center;",
    "rounded=1;whiteSpace=wrap;html=0;fillColor=#f5f5f5;strokeColor=#666666;align=center;",
)
_DRAWIO_EDGE = (
    "endArrow=none;rounded=0;html=0;strokeColor=#9aa0a6;"
    "edgeStyle=orthogonalEdgeStyle;"
    "exitX=1;exitY=0.5;exitDx=0;exitDy=0;"
    "entryX=0;entryY=0.5;entryDx=0;entryDy=0;"
)


def _drawio_size(text: str) -> tuple[int, int]:
    raw = str(text)
    width = min(400, max(120, 12 * min(len(raw), 28) + 24))
    height = 32 if len(raw) <= 28 else 48
    return width, height


def _drawio_subtree_height(node: dict) -> int:
    _, height = _drawio_size(node["text"])
    children = node.get("children") or []
    if not children:
        return height
    return max(
        height,
        sum(_drawio_subtree_height(child) for child in children)
        + _DRAWIO_V_GAP * (len(children) - 1),
    )


def _drawio_place(
    node: dict,
    x: float,
    y_top: float,
    parent_id: str | None,
    acc: list[tuple],
    next_id: list[int],
    depth: int,
) -> None:
    width, height = _drawio_size(node["text"])
    total = _drawio_subtree_height(node)
    nid = str(next_id[0])
    next_id[0] += 1
    acc.append((nid, parent_id, str(node["text"]), x, y_top + (total - height) / 2, width, height, depth))
    child_y = y_top
    for child in node.get("children") or []:
        _drawio_place(child, x + width + _DRAWIO_H_GAP, child_y, nid, acc, next_id, depth + 1)
        child_y += _drawio_subtree_height(child) + _DRAWIO_V_GAP


def _render_drawio(node: dict) -> str:
    placed: list[tuple] = []
    _drawio_place(node, 40, 40, None, placed, [2], 0)
    max_x = max((x + w for _, _, _, x, _, w, _, _ in placed), default=800)
    max_y = max((y + h for _, _, _, _, y, _, h, _ in placed), default=600)
    page_w = max(827, int(max_x + 80))
    page_h = max(1169, int(max_y + 80))
    cells = [
        '        <mxCell id="0"/>\n',
        '        <mxCell id="1" parent="0"/>\n',
    ]
    coords = {nid: (x, y, w, h) for nid, _, _, x, y, w, h, _ in placed}
    for nid, parent_id, text, x, y, w, h, depth in placed:
        value = escape(text, {'"': "&quot;"})
        style = _DRAWIO_STYLES[min(depth, len(_DRAWIO_STYLES) - 1)]
        cells.append(
            f'        <mxCell id="{nid}" value="{value}" style="{style}" '
            f'vertex="1" parent="1">\n'
            f'          <mxGeometry x="{x:.0f}" y="{y:.0f}" width="{w}" height="{h}" as="geometry"/>\n'
            f"        </mxCell>\n"
        )
        if parent_id is not None:
            eid = f"e{nid}"
            px, py, pw, ph = coords[parent_id]
            pcy = py + ph / 2
            ccy = y + h / 2
            mid_x = x - _DRAWIO_H_GAP / 2
            cells.append(
                f'        <mxCell id="{eid}" style="{_DRAWIO_EDGE}" '
                f'edge="1" parent="1" source="{parent_id}" target="{nid}">\n'
                f'          <mxGeometry relative="1" as="geometry">\n'
                f'            <Array as="points">\n'
                f'              <mxPoint x="{px + pw:.0f}" y="{pcy:.0f}"/>\n'
                f'              <mxPoint x="{mid_x:.0f}" y="{pcy:.0f}"/>\n'
                f'              <mxPoint x="{mid_x:.0f}" y="{ccy:.0f}"/>\n'
                f'              <mxPoint x="{x:.0f}" y="{ccy:.0f}"/>\n'
                f"            </Array>\n"
                f"          </mxGeometry>\n"
                f"        </mxCell>\n"
            )
    title = escape(str(node.get("text") or "测试需求"))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<mxfile host="QAgent" agent="QAgent">\n'
        f'  <diagram id="plan" name="{title}">\n'
        f'    <mxGraphModel dx="1200" dy="800" grid="1" gridSize="10" guides="1" '
        f'tooltips="1" connect="1" arrows="1" fold="1" page="1" pageScale="1" '
        f'pageWidth="{page_w}" pageHeight="{page_h}" math="0" shadow="0">\n'
        "      <root>\n"
        f"{''.join(cells)}"
        "      </root>\n"
        "    </mxGraphModel>\n"
        "  </diagram>\n"
        "</mxfile>\n"
    )


def _xmind_topic(node: dict) -> dict:
    topic: dict = {"id": uuid4().hex, "title": str(node.get("text") or "未命名")}
    children = node.get("children") or []
    if children:
        topic["children"] = {"attached": [_xmind_topic(child) for child in children]}
    return topic


def _render_xmind(node: dict) -> bytes:
    title = str(node.get("text") or "导图")
    sheet_id = uuid4().hex
    content = [
        {
            "id": sheet_id,
            "class": "sheet",
            "title": title,
            # 右向逻辑树：所有分支向右展开，避免平衡图左右摊开的散乱观感
            "structure": "logic-right",
            "rootTopic": _xmind_topic(node),
        }
    ]
    # XMind 2020+ 打开时强校验 metadata.json（缺失即报
    # "MUST have a metadata.json file"），manifest 需登记全部条目
    metadata = {
        "creator": {"name": "QAgent", "version": "1.0"},
        "activeSheetId": sheet_id,
    }
    manifest = {
        "file-entries": {"content.json": {}, "metadata.json": {}},
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "content.json",
            json.dumps(content, ensure_ascii=False, indent=2),
        )
        zf.writestr(
            "metadata.json",
            json.dumps(metadata, ensure_ascii=False, indent=2),
        )
        zf.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2),
        )
    return buffer.getvalue()
