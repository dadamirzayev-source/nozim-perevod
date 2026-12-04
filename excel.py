"""Отчёт «Выданные деньги» в Excel (.xlsx)."""
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

BRAND = "0F3D3E"
THIN = Side(style="thin", color="D0CCC2")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
USD_FMT = '"$"#,##0.00'
UZS_FMT = '#,##0" сум"'


def issued_report(db, rows, title: str, period_text: str, local) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Выдано"
    ws["A1"] = title
    ws["A1"].font = Font(bold=True, size=14, color=BRAND)
    ws["A2"] = period_text
    ws["A2"].font = Font(italic=True, color="6B726F")

    head = ["№", "Выдан", "Выдал", "Откуда", "Отправитель", "Получатель", "Телефон получателя",
            "Сумма USD", "Сумма сум", "Код", "Создал перевод"]
    r0 = 4
    for c, name in enumerate(head, 1):
        cell = ws.cell(r0, c, name)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=BRAND)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
    ws.row_dimensions[r0].height = 30

    r = r0
    for t in rows:
        r += 1
        vals = [t["id"], local(t["issued_at"]), db.user_name(t["issued_by"]),
                "из кассы" if db.issued_from_cash(t["id"]) else "лично",
                t["sender_name"], t["recipient_name"], t["recipient_phone"],
                float(t["amount_usd"] or 0), int(t["amount_uzs"] or 0), t["code"], db.user_name(t["creator_id"])]
        for c, v in enumerate(vals, 1):
            cell = ws.cell(r, c, v)
            cell.border = BORDER
            if c == 8:
                cell.number_format = USD_FMT
            elif c == 9:
                cell.number_format = UZS_FMT
        if r % 2 == 0:
            for c in range(1, len(head) + 1):
                ws.cell(r, c).fill = PatternFill("solid", fgColor="F3F1EC")

    # итог формулами — пересчитается, если что-то поправить в файле
    tr = r + 1
    ws.cell(tr, 1, "ИТОГО").font = Font(bold=True)
    ws.cell(tr, 2, f"=COUNT(A{r0 + 1}:A{r})" if rows else 0).font = Font(bold=True)
    ws.cell(tr, 3, "переводов").font = Font(bold=True)
    for c, fmt in ((8, USD_FMT), (9, UZS_FMT)):
        col = get_column_letter(c)
        cell = ws.cell(tr, c, f"=SUM({col}{r0 + 1}:{col}{r})" if rows else 0)
        cell.font = Font(bold=True)
        cell.number_format = fmt
    for c in range(1, len(head) + 1):
        ws.cell(tr, c).border = Border(top=Side(style="medium", color=BRAND))
        ws.cell(tr, c).fill = PatternFill("solid", fgColor="E3F3EA")
    if not rows:
        ws.cell(r0 + 1, 1, "За этот период выдач нет").font = Font(italic=True, color="6B726F")

    widths = [7, 17, 14, 10, 18, 22, 19, 13, 16, 8, 16]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(r0 + 1, 1)
    ws.auto_filter.ref = f"A{r0}:{get_column_letter(len(head))}{max(r, r0)}"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
