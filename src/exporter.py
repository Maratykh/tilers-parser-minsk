from __future__ import annotations

import html
import io
import logging
import math
from datetime import datetime
from pathlib import Path
import pandas as pd
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from src.models import ContactRecord

_PREFERRED_COLUMN_ORDER = [
    "Имя / Бригада",
    "Приоритет",
    "Основной телефон",
    "Ссылка",
    "Регион / Район",
    "Тип",
    "Источники",
    "Описание / Bio",
    "Цена",
    "Instagram",
    "Telegram",
    "Viber / WhatsApp",
    "Доп. телефоны",
    "Рейтинг / Подписчики",
    "Сайт",
    "Все ссылки",
    "Дата сбора",
    "Статус",
]


def _build_dataframe(records: list[ContactRecord], omit_empty_website: bool = True) -> pd.DataFrame:
    rows = [r.to_export_dict() for r in records]
    if not rows:
        rows = [ContactRecord().to_export_dict()]
        df = pd.DataFrame(rows).iloc[0:0]
    else:
        df = pd.DataFrame(rows)

    cols = [c for c in _PREFERRED_COLUMN_ORDER if c in df.columns]
    extra_cols = [c for c in df.columns if c not in cols]
    df = df[cols + extra_cols]

    if omit_empty_website and "Сайт" in df.columns and (df["Сайт"].fillna("").astype(str).str.strip() == "").all():
        df = df.drop(columns=["Сайт"])

    return df


def export_html_report(records: list[ContactRecord], output_dir: Path, base_name: str = "tilers_minsk") -> Path:
    """Export a clean, searchable standalone HTML report for easy viewing in a browser."""
    output_dir.mkdir(parents=True, exist_ok=True)
    html_path = output_dir / f"{base_name}.html"

    rows_html: list[str] = []
    for r in records:
        phone_html = (
            f'<a href="tel:{html.escape(r.phone_primary)}">{html.escape(r.phone_primary)}</a>'
            if r.phone_primary
            else '<span class="muted">—</span>'
        )
        if r.phones_extra:
            phone_html += "<br><small>" + ", ".join(html.escape(p) for p in r.phones_extra) + "</small>"

        socials: list[str] = []
        if r.instagram:
            ig_handle = r.instagram.lstrip("@")
            socials.append(f'<a href="https://instagram.com/{html.escape(ig_handle)}" target="_blank">{html.escape(r.instagram)}</a>')
        if r.telegram:
            socials.append(f'<a href="{html.escape(r.telegram)}" target="_blank">Telegram</a>')
        if r.viber_whatsapp:
            socials.append(html.escape(r.viber_whatsapp))
        socials_html = "<br>".join(socials) if socials else '<span class="muted">—</span>'

        link_html = (
            f'<a class="btn" href="{html.escape(r.source_url)}" target="_blank">Открыть</a>'
            if r.source_url
            else "—"
        )
        sources_badges = " ".join(f'<span class="badge">{html.escape(s)}</span>' for s in r.sources)

        rows_html.append(
            f"<tr>"
            f"<td><strong>{html.escape(r.name or '—')}</strong><br><small class='muted'>{html.escape(r.entity_type)}</small></td>"
            f"<td>{phone_html}</td>"
            f"<td>{socials_html}</td>"
            f"<td>{html.escape(r.region or '—')}</td>"
            f"<td>{sources_badges}</td>"
            f"<td class='desc'>{html.escape(r.description or '—')}</td>"
            f"<td>{html.escape(r.price or '—')}</td>"
            f"<td>{link_html}</td>"
            f"</tr>"
        )

    body_rows = "\n".join(rows_html) if rows_html else '<tr><td colspan="8" style="text-align:center;padding:24px;">Нет записей</td></tr>'

    page = f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>Плиточники Минска и области — отчёт ({len(records)})</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 24px; background: #f5f7fa; color: #1f2937; }}
    .header {{ display: flex; flex-wrap: wrap; gap: 16px; align-items: center; justify-content: space-between; margin-bottom: 16px; }}
    h1 {{ font-size: 20px; margin: 0; }}
    .controls {{ display: flex; gap: 10px; align-items: center; }}
    input[type="search"] {{ padding: 8px 12px; border: 1px solid #d1d5db; border-radius: 8px; width: 300px; font-size: 14px; }}
    .card {{ background: #fff; border-radius: 10px; box-shadow: 0 1px 3px rgba(0,0,0,0.08); overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th {{ background: #1f4e78; color: #fff; text-align: left; padding: 10px 12px; position: sticky; top: 0; white-space: nowrap; }}
    td {{ padding: 10px 12px; border-bottom: 1px solid #e5e7eb; vertical-align: top; }}
    tr:nth-child(even) {{ background: #f9fafb; }}
    tr:hover {{ background: #eff6ff; }}
    .desc {{ max-width: 420px; line-height: 1.4; }}
    .badge {{ display: inline-block; background: #e0e7ff; color: #1e40af; padding: 2px 8px; border-radius: 12px; font-size: 11px; font-weight: 600; }}
    .btn {{ display: inline-block; padding: 5px 10px; background: #2563eb; color: #fff; text-decoration: none; border-radius: 6px; font-size: 12px; }}
    .btn:hover {{ background: #1d4ed8; }}
    .muted {{ color: #6b7280; }}
    a {{ color: #2563eb; }}
  </style>
</head>
<body>
  <div class="header">
    <h1>Плиточники Минска и области (без сайта) — всего: {len(records)}</h1>
    <div class="controls">
      <input type="search" id="searchInput" placeholder="Поиск по имени, телефону, описанию..." oninput="filterRows()">
    </div>
  </div>
  <div class="card">
    <table id="dataTable">
      <thead>
        <tr>
          <th>Имя / Бригада</th>
          <th>Телефон</th>
          <th>Мессенджеры / IG</th>
          <th>Регион</th>
          <th>Источники</th>
          <th>Описание / Bio</th>
          <th>Цена</th>
          <th>Ссылка</th>
        </tr>
      </thead>
      <tbody>
        {body_rows}
      </tbody>
    </table>
  </div>
  <script>
    function filterRows() {{
      const q = document.getElementById('searchInput').value.toLowerCase();
      const rows = document.querySelectorAll('#dataTable tbody tr');
      rows.forEach(tr => {{
        tr.style.display = tr.innerText.toLowerCase().includes(q) ? '' : 'none';
      }});
    }}
  </script>
</body>
</html>
"""
    html_path.write_text(page, encoding="utf-8")
    return html_path


def _write_formatted_excel(df: pd.DataFrame, target: Path | io.BytesIO) -> None:
    """Write formatted DataFrame with auto-widths, borders, zebra rows, and hyperlinks."""
    with pd.ExcelWriter(target, engine="openpyxl") as writer:
        sheet_name = "База контактов"
        df.to_excel(writer, index=False, sheet_name=sheet_name)
        ws = writer.sheets[sheet_name]

        header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        header_font = Font(bold=True, color="FFFFFF", size=11)
        zebra_fill = PatternFill(start_color="F7F9FC", end_color="F7F9FC", fill_type="solid")
        link_font = Font(color="0563C1", underline="single")
        thin_side = Side(style="thin", color="D9E1F2")
        cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

        ws.row_dimensions[1].height = 28

        wrap_cols = {"Описание / Bio", "Все ссылки", "Заметка"}
        link_cols = {"Ссылка"}

        for col_idx, col_name in enumerate(df.columns, start=1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
            cell.border = cell_border

            min_header_width = len(str(col_name)) + 7
            max_val_len = 0
            for row_idx in range(2, len(df) + 2):
                c = ws.cell(row=row_idx, column=col_idx)
                val_str = str(c.value) if c.value is not None else ""
                max_val_len = max(max_val_len, len(val_str))

                c.border = cell_border
                if row_idx % 2 == 0:
                    c.fill = zebra_fill

                if col_name in wrap_cols:
                    c.alignment = Alignment(vertical="top", wrap_text=True)
                elif col_name in link_cols and val_str.startswith("http"):
                    c.hyperlink = val_str
                    c.font = link_font
                    c.alignment = Alignment(vertical="top")
                else:
                    c.alignment = Alignment(vertical="top")

            if col_name == "Описание / Bio":
                col_width = 52
            elif col_name in {"Все ссылки", "Заметка"}:
                col_width = 36
            elif col_name == "Ссылка":
                col_width = 34
            else:
                col_width = max(min_header_width, min(max_val_len + 4, 38))

            ws.column_dimensions[get_column_letter(col_idx)].width = col_width

        if "Описание / Bio" in df.columns:
            desc_col_idx = list(df.columns).index("Описание / Bio") + 1
            for row_idx in range(2, len(df) + 2):
                val = ws.cell(row=row_idx, column=desc_col_idx).value
                text_len = len(str(val)) if val else 0
                lines = max(1, min(8, math.ceil(text_len / 48)))
                ws.row_dimensions[row_idx].height = max(20, lines * 15 + 6)

        ws.freeze_panes = "A2"
        if len(df.columns) > 0:
            last_col = get_column_letter(len(df.columns))
            last_row = max(len(df) + 1, 1)
            ws.auto_filter.ref = f"A1:{last_col}{last_row}"


def export_crm_xlsx_bytes(leads: list[dict]) -> bytes:
    """Build formatted Excel bytes directly from SQLite CRM lead dicts."""
    if not leads:
        df = _build_dataframe([], omit_empty_website=True)
    else:
        rows = []
        for item in leads:
            rec = ContactRecord(
                name=item["name"],
                entity_type=item["entity_type"] if item["entity_type"] in ("частник", "компания", "неизвестно") else "неизвестно",
                sources=item["sources"],
                phone_primary=item["phone_primary"],
                phones_extra=item["phones_extra"],
                instagram=item["instagram"],
                telegram=item["telegram"],
                viber_whatsapp=item["viber_whatsapp"],
                website=item["website"],
                region=item["region"],
                description=item["description"],
                price=item["price"],
                rating_or_followers=item["rating_or_followers"],
                source_url=item["source_url"],
                all_source_urls=item["all_source_urls"],
                collected_at=item["collected_at"],
                is_new=item["is_new"],
                priority=item.get("priority", "Обычный"),
                priority_reason=item.get("priority_reason", ""),
            )
            row = rec.to_export_dict()
            row["Статус"] = item.get("crm_status", "Новый")
            row["Заметка"] = item.get("notes", "")
            rows.append(row)
        df = pd.DataFrame(rows)
        cols = [c for c in [*_PREFERRED_COLUMN_ORDER, "Заметка"] if c in df.columns]
        extra = [c for c in df.columns if c not in cols]
        df = df[cols + extra]
        if "Сайт" in df.columns and (df["Сайт"].fillna("").astype(str).str.strip() == "").all():
            df = df.drop(columns=["Сайт"])

    buf = io.BytesIO()
    _write_formatted_excel(df, buf)
    return buf.getvalue()


def export_records(records: list[ContactRecord], output_dir: Path, base_name: str = "tilers_minsk") -> tuple[Path, Path]:
    """Export records to UTF-8-SIG CSV, formatted Excel (.xlsx), and searchable HTML."""
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / f"{base_name}.csv"
    xlsx_path = output_dir / f"{base_name}.xlsx"

    df = _build_dataframe(records, omit_empty_website=True)
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    try:
        _write_formatted_excel(df, xlsx_path)
    except PermissionError:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        xlsx_path = output_dir / f"{base_name}_{stamp}.xlsx"
        logging.getLogger("exporter").warning(
            "Файл %s.xlsx заблокирован (возможно, открыт в Excel). Сохраняем в %s",
            base_name,
            xlsx_path.name,
        )
        _write_formatted_excel(df, xlsx_path)

    export_html_report(records, output_dir, base_name=base_name)
    return csv_path, xlsx_path
