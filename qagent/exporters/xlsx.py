"""Excel 导出器：柔和观感（微软雅黑 / 青瓷表头 / 斑马纹 / 发丝分隔线）。"""

from __future__ import annotations

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from qagent.exporters import ExportContext

# 观感基调：中文无衬线圆体（缺字体时 Excel/WPS 自动回退苹方/等线），
# 表头用品牌青瓷，行间只留发丝线并去网格，P0/P2 用语义色弱强调
_FONT = "微软雅黑"
_FONT_ID = "Consolas"
_TEXT = "333333"
_MUTED = "8A9490"
_HEADER_FILL = PatternFill("solid", fgColor="0D6B5E")
_HEADER_FONT = Font(name=_FONT, size=10, bold=True, color="FFFFFF")
_BODY_FONT = Font(name=_FONT, size=10, color=_TEXT)
_ID_FONT = Font(name=_FONT_ID, size=10, color=_TEXT)
_ZEBRA_FILL = PatternFill("solid", fgColor="F3F7F5")
_HAIRLINE = Border(bottom=Side(style="thin", color="DCE5E0"))
_ALIGN = Alignment(wrap_text=True, vertical="top", horizontal="left")
_ALIGN_CENTER = Alignment(vertical="center", horizontal="center")
_PRIORITY_FONT = {
    "P0": Font(name=_FONT, size=10, bold=True, color="C0392B"),
    "P1": _BODY_FONT,
    "P2": Font(name=_FONT, size=10, color=_MUTED),
}


def _cell_value(case: dict, field: str) -> str:
    value = case.get(field)
    if value is None:
        return ""
    if isinstance(value, list):
        return "\n".join(
            f"{i}. {item}" if field == "steps" else str(item)
            for i, item in enumerate(value, start=1)
        )
    return str(value)


class XlsxExporter:
    def export(self, ctx: ExportContext) -> Path:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "测试用例"
        sheet.sheet_view.showGridLines = False  # 自带发丝线，关掉默认网格更干净

        columns = ctx.schema.export_columns
        for col, (field, header, width) in enumerate(columns, start=1):
            cell = sheet.cell(row=1, column=col, value=header)
            cell.font = _HEADER_FONT
            cell.fill = _HEADER_FILL
            cell.alignment = _ALIGN_CENTER
            sheet.column_dimensions[get_column_letter(col)].width = width
        sheet.row_dimensions[1].height = 24
        sheet.freeze_panes = "A2"

        for row, case in enumerate(ctx.cases, start=2):
            zebra = row % 2 == 0
            for col, (field, _, _) in enumerate(columns, start=1):
                cell = sheet.cell(row=row, column=col, value=_cell_value(case, field))
                cell.alignment = _ALIGN
                cell.border = _HAIRLINE
                cell.font = _BODY_FONT
                if field == "id":
                    cell.font = _ID_FONT
                elif field == "priority":
                    cell.font = _PRIORITY_FONT.get(str(case.get("priority")), _BODY_FONT)
                if zebra:
                    cell.fill = _ZEBRA_FILL

        ctx.output_path.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(ctx.output_path)
        return ctx.output_path
