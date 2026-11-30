from __future__ import annotations

from pathlib import Path
import pandas as pd
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter

from src.models import ContactRecord


def export_records(records: list[ContactRecord], output_dir: Path, base_name: str = "tilers_minsk") -> tuple[Path, Path]:
    """Export records to UTF-8-SIG CSV and formatted Excel (.xlsx) with autofilters and column widths."""
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / f"{base_name}.csv"
    xlsx_path = output_dir / f"{base_name}.xlsx"

    rows = [r.to_export_dict() for r in records]
    if not rows:
        rows = [ContactRecord().to_export_dict()]
        df = pd.DataFrame(rows).iloc[0:0]
    else:
        df = pd.DataFrame(rows)

    df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        sheet_name = "Плиточники Минск"
        df.to_excel(writer, index=False, sheet_name=sheet_name)
        ws = writer.sheets[sheet_name]

        header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        header_font = Font(bold=True, color="FFFFFF")

        for col_idx, col_name in enumerate(df.columns, start=1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

            max_len = len(str(col_name))
            for row_idx in range(2, len(df) + 2):
                val = ws.cell(row=row_idx, column=col_idx).value
                if val is not None:
                    max_len = max(max_len, min(len(str(val)), 60))
            ws.column_dimensions[get_column_letter(col_idx)].width = max(max_len + 4, 14)

        ws.freeze_panes = "A2"
        if len(df.columns) > 0:
            last_col = get_column_letter(len(df.columns))
            last_row = max(len(df) + 1, 1)
            ws.auto_filter.ref = f"A1:{last_col}{last_row}"

    return csv_path, xlsx_path
