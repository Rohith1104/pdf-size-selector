import io
import re
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Dict, List, Set

import pandas as pd
import pdfplumber
import streamlit as st
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

SIZE_HEADER_HINTS = {"size", "sz", "sizes"}
CUT_HEADER_HINTS = {"cut", "cut no", "cut number", "cutno", "cutnumber"}
INTERNAL_COLUMNS = {"_SIZE_", "_CUT_", "_HEADER_META_"}
SIZE_VALUE_PATTERN = re.compile(
    r"^(?:XXXS|XXS|XS|S|M|L|XL|XXL|XXXL|2XL|3XL|4XL|5XL|6XL|\d{2,3}|\d{1,3}[A-Z]?)$",
    flags=re.IGNORECASE,
)


def normalize_header(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip().lower()
    text = re.sub(r"\s+", " ", text)
    return text


def clean_cell(value: object) -> str:
    if value is None:
        return ""
    text = str(value).replace("\n", " ").strip()
    text = re.sub(r"\s+", " ", text)
    return text


def find_size_column(headers: List[str]) -> int:
    for idx, header in enumerate(headers):
        h = normalize_header(header)
        if h in SIZE_HEADER_HINTS or "size" in h:
            return idx
    return -1


def find_cut_column(headers: List[str]) -> int:
    for idx, header in enumerate(headers):
        h = normalize_header(header)
        if h in CUT_HEADER_HINTS or "cut" in h:
            return idx
    return -1


def looks_like_size(value: str) -> bool:
    return bool(SIZE_VALUE_PATTERN.match(value.strip()))


def extract_cut_from_page_text(text: str) -> str:
    patterns = [
        r"\bCUT\s*#\s*[:\-]?\s*([A-Z0-9]+)\b",
        r"\bCUT#\s*[:\-]?\s*([A-Z0-9]+)\b",
        r"\bCUT\s+([A-Z0-9]+)\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, text or "", flags=re.IGNORECASE)
        if match:
            return match.group(1).upper()
    return "00"


def format_export_timestamp() -> str:
    now = datetime.now().astimezone()
    day = now.day
    hour_12 = now.strftime("%I").lstrip("0") or "12"
    tz = now.tzname() or ""
    return f"{now.strftime('%b')} {day}, {now.year} {hour_12}:{now.strftime('%M %p')} {tz}".strip()


def extract_header_metadata(pdf_bytes: bytes, source_name: str) -> Dict[str, str]:
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        first_text = (pdf.pages[0].extract_text() or "") if pdf.pages else ""

    def search(pattern: str) -> str:
        m = re.search(pattern, first_text, flags=re.IGNORECASE)
        return clean_cell(m.group(1)) if m else ""

    style = search(r"\bStyle\s+(.+?)\s+Season\b")
    season = search(r"\bSeason\s+([A-Z0-9-]+)")
    color = search(r"\bColor\s+(.+?)\s+SO Date/\s*Buy\b")
    ratio = ""
    line_no = ""
    for line in first_text.splitlines():
        if "Ratio" in line:
            m = re.search(r"\bRatio\s+(.+?)(?:\s+Line#\s*(.*))?$", line, flags=re.IGNORECASE)
            if m:
                ratio = clean_cell(m.group(1))
                line_no = clean_cell(m.group(2) if m.group(2) else "")
                break
    if ratio.upper() == "LINE#":
        ratio = ""
    if not ratio:
        ratio = search(r"((?:\d{1,2}-REG/\d,\s*)+\d{1,2}-REG/\d\s*=\s*\d+)")
    print_time = search(r"([A-Za-z]{3}\s+\d{1,2},\s+\d{4}\s+\d{1,2}:\d{2}\s+[AP]M(?:\s+[A-Z]+)?)")

    cr_no = ""
    m_cr = re.search(r"(WCR\d+)-(\d+)", source_name, flags=re.IGNORECASE)
    if m_cr:
        cr_no = f"{m_cr.group(1).upper()}/{m_cr.group(2)}"

    return {
        "facility": search(r"\bFacility\s+([A-Z0-9]+)"),
        "to_facility": search(r"\bTo Facility\s+([A-Z0-9]+)"),
        "cut_no": extract_cut_from_page_text(first_text),
        "po_no": search(r"\bPO#\s*([A-Z0-9,]+)"),
        "date": search(r"\bDate\s+([0-9A-Za-z-]+)"),
        "ply_qty": search(r"\bPly Qty\s+([0-9]+)"),
        "color": color,
        "so_date_buy": search(r"\bSO Date/\s*Buy\s+(.+)"),
        "shrinkage": search(r"\bShrinkage\s+([A-Z0-9]+)"),
        "marker_descr": search(r"\bMarker Descr\s+(.+?)\s+Ratio\b"),
        "ratio": ratio,
        "line_no": line_no,
        "layer_group": search(r"\bLayer Group\s+(.+)"),
        "style": style,
        "season": season,
        "cr_no": cr_no,
        "print_time": print_time,
    }


def natural_sort_key(value: str) -> tuple:
    parts = re.split(r"(\d+)", str(value).strip().upper())
    key = []
    for part in parts:
        if part.isdigit():
            key.append(int(part))
        else:
            key.append(part)
    return tuple(key)


def extract_from_tables(pdf_bytes: bytes) -> pd.DataFrame:
    rows: List[Dict[str, str]] = []

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text() or ""
            page_cut = extract_cut_from_page_text(page_text)
            tables = page.extract_tables() or []
            for table in tables:
                if not table or len(table) < 2:
                    continue

                header_row = [clean_cell(c) for c in table[0]]
                size_idx = find_size_column(header_row)
                if size_idx == -1:
                    continue
                cut_idx = find_cut_column(header_row)

                for raw_row in table[1:]:
                    if not raw_row:
                        continue
                    values = [clean_cell(c) for c in raw_row]
                    if all(v == "" for v in values):
                        continue

                    while len(values) < len(header_row):
                        values.append("")

                    size_val = values[size_idx].strip()
                    if not looks_like_size(size_val):
                        continue
                    cut_val = page_cut
                    if cut_idx != -1 and cut_idx < len(values):
                        cut_candidate = values[cut_idx].strip()
                        if cut_candidate:
                            cut_val = cut_candidate

                    row_obj = {
                        header_row[i] if header_row[i] else f"Column_{i+1}": values[i]
                        for i in range(len(header_row))
                    }
                    row_obj["_SIZE_"] = size_val.upper()
                    row_obj["_CUT_"] = cut_val
                    rows.append(row_obj)

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    df = df.drop_duplicates().reset_index(drop=True)
    return df


def extract_from_text_fallback(pdf_bytes: bytes) -> pd.DataFrame:
    fallback_rows: List[Dict[str, str]] = []
    row_pattern = re.compile(
        r"^\s*(\d+)\s+([A-Z0-9]+)\s+([A-Z0-9/_-]+)\s+\S+\s+([A-Z0-9]+)-[A-Z]+\s+(\d+)\s*-\s*(\d+)\s+(\d+)\s*$",
        flags=re.IGNORECASE,
    )

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page_index, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            page_cut = extract_cut_from_page_text(text)

            for line in text.splitlines():
                line_clean = clean_cell(line)
                if not line_clean:
                    continue

                match = row_pattern.match(line_clean)
                if not match:
                    continue

                bundle_no, shade_raw, sticker_raw, size_raw, serial_start, serial_end, qty_raw = match.groups()
                size_token = size_raw.upper()
                if not looks_like_size(size_token):
                    continue

                fallback_rows.append(
                    {
                        "Page": str(page_index),
                        "Bundle#": bundle_no,
                        "Shade": shade_raw,
                        "Sticker Color": sticker_raw,
                        "Size": f"{size_token}-REG",
                        "Serial Range": f"{serial_start} - {serial_end}",
                        "Qty": qty_raw,
                        "_SIZE_": size_token,
                        "_CUT_": page_cut,
                    }
                )

    if not fallback_rows:
        return pd.DataFrame()

    df = pd.DataFrame(fallback_rows)
    df = df.drop_duplicates().reset_index(drop=True)
    return df


def extract_pdf_data(pdf_bytes: bytes, source_name: str) -> pd.DataFrame:
    df = extract_from_tables(pdf_bytes)
    if df.empty:
        df = extract_from_text_fallback(pdf_bytes)

    if df.empty:
        return df

    df.insert(0, "_SOURCE_FILE_", source_name)
    return df


def get_visible_columns(df: pd.DataFrame) -> List[str]:
    return [col for col in df.columns if col not in INTERNAL_COLUMNS and col != "_SOURCE_FILE_"]


def build_export_dataframe(filtered_df: pd.DataFrame) -> pd.DataFrame:
    visible_columns = get_visible_columns(filtered_df)
    export_df = filtered_df[visible_columns].copy()
    return export_df


def find_column_by_hints(columns: List[str], hints: List[str]) -> str:
    normalized = {col: normalize_header(col) for col in columns}
    for hint in hints:
        for col, norm in normalized.items():
            if hint == norm or hint in norm:
                return col
    return ""


def extract_first_int(text: str) -> int:
    match = re.search(r"\d+", str(text))
    return int(match.group(0)) if match else 0


def parse_range_bounds(text: str) -> tuple[int, int]:
    nums = re.findall(r"\d+", str(text))
    if len(nums) >= 2:
        return int(nums[0]), int(nums[1])
    if len(nums) == 1:
        n = int(nums[0])
        return n, n
    return 0, 0


def build_consolidated_output(filtered_df: pd.DataFrame, include_total: bool = True) -> pd.DataFrame:
    visible_cols = get_visible_columns(filtered_df)

    bundle_col = find_column_by_hints(
        visible_cols, ["bundle #", "bundle no", "bundle number", "bundle", "bndl"]
    )
    serial_range_col = find_column_by_hints(
        visible_cols, ["serial range", "serial no range", "range", "serial"]
    )
    qty_col = find_column_by_hints(
        visible_cols, ["qty", "quantity", "pcs", "pieces", "piece"]
    )
    shade_col = find_column_by_hints(visible_cols, ["shade"])
    sticker_col = find_column_by_hints(
        visible_cols, ["sticker color", "sticker", "color marker", "color"]
    )

    rows: List[Dict[str, str | int]] = []
    for _, row in filtered_df.iterrows():
        size_val = clean_cell(row.get("_SIZE_", ""))
        cut_val = clean_cell(row.get("_CUT_", ""))

        bundle_val = clean_cell(row.get(bundle_col, "")) if bundle_col else ""
        serial_range_val = clean_cell(row.get(serial_range_col, "")) if serial_range_col else ""
        shade_val = clean_cell(row.get(shade_col, "")) if shade_col else ""
        sticker_val = clean_cell(row.get(sticker_col, "")) if sticker_col else ""

        qty_val = 0
        if qty_col:
            qty_val = extract_first_int(clean_cell(row.get(qty_col, "")))
        if not qty_val and serial_range_val:
            start, end = parse_range_bounds(serial_range_val)
            if start and end and end >= start:
                qty_val = end - start + 1
            elif start:
                qty_val = 1
        if not qty_val:
            qty_val = 1

        rows.append(
            {
                "Size": size_val,
                "Cut #": cut_val,
                "Shade": shade_val,
                "Sticker Color": sticker_val,
                "Bundle #": bundle_val,
                "Serial Range": serial_range_val,
                "Qty": qty_val,
            }
        )

    consolidated = pd.DataFrame(rows)
    consolidated = consolidated.drop_duplicates().reset_index(drop=True)

    consolidated["__sort_size"] = consolidated["Size"].map(natural_sort_key)
    consolidated["__sort_cut"] = consolidated["Cut #"].map(natural_sort_key)
    consolidated["__sort_bundle"] = consolidated["Bundle #"].map(natural_sort_key)
    consolidated = consolidated.sort_values(
        by=["__sort_size", "__sort_cut", "__sort_bundle"], kind="mergesort"
    ).reset_index(drop=True)
    consolidated = consolidated.drop(columns=["__sort_size", "__sort_cut", "__sort_bundle"])

    prev_size = ""
    prev_cut = ""
    for i in range(len(consolidated)):
        size_i = consolidated.at[i, "Size"]
        cut_i = consolidated.at[i, "Cut #"]
        if size_i == prev_size and cut_i == prev_cut:
            consolidated.at[i, "Size"] = ""
            consolidated.at[i, "Cut #"] = ""
        else:
            prev_size = size_i
            prev_cut = cut_i

    consolidated["Qty"] = pd.to_numeric(consolidated["Qty"], errors="coerce").fillna(0).astype(int)
    if include_total:
        total_qty = int(consolidated["Qty"].sum())
        total_row = {
            "Size": "",
            "Cut #": "",
            "Shade": "",
            "Sticker Color": "",
            "Bundle #": "TOTAL",
            "Serial Range": "",
            "Qty": total_qty,
        }
        consolidated = pd.concat([consolidated, pd.DataFrame([total_row])], ignore_index=True)
    return consolidated[["Size", "Cut #", "Shade", "Sticker Color", "Bundle #", "Serial Range", "Qty"]]


def render_consolidated_table(df: pd.DataFrame) -> None:
    headers = ["Size", "Cut #", "Shade", "Sticker Color", "Bundle #", "Serial Range", "Qty"]
    body_html = []
    for _, row in df.iterrows():
        cut_val = escape(str(row["Cut #"]))
        cut_html = f"<span class='cut-pill'>{cut_val}</span>" if cut_val.strip() else ""
        is_total = str(row.get("Bundle #", "")).strip().upper() == "TOTAL"
        row_class = " class='total-row'" if is_total else ""
        body_html.append(
            f"<tr{row_class}>"
            f"<td>{escape(str(row['Size']))}</td>"
            f"<td>{cut_html}</td>"
            f"<td>{escape(str(row['Shade']))}</td>"
            f"<td>{escape(str(row['Sticker Color']))}</td>"
            f"<td>{escape(str(row['Bundle #']))}</td>"
            f"<td>{escape(str(row['Serial Range']))}</td>"
            f"<td class='qty-cell'>{escape(str(row['Qty']))}</td>"
            "</tr>"
        )

    header_html = "".join([f"<th>{escape(h)}</th>" for h in headers])
    table_html = (
        "<div class='output-table-wrap'>"
        "<table class='output-table'>"
        f"<thead><tr>{header_html}</tr></thead>"
        f"<tbody>{''.join(body_html)}</tbody>"
        "</table>"
        "</div>"
    )
    st.markdown(table_html, unsafe_allow_html=True)


def visible_columns_for_source(source_df: pd.DataFrame) -> List[str]:
    columns = get_visible_columns(source_df)
    useful = []
    for col in columns:
        series = source_df[col].fillna("").astype(str).str.strip()
        if (series != "").any():
            useful.append(col)
    return useful


def clean_sheet_name(name: str) -> str:
    sanitized = re.sub(r"[\\/*?:\[\]]", "_", name)
    return sanitized[:31] if sanitized else "Sheet1"


def dataframe_to_excel_bytes(df: pd.DataFrame) -> bytes:
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        if "_SOURCE_FILE_" in df.columns:
            for source_name, group in df.groupby("_SOURCE_FILE_", sort=False):
                cols = visible_columns_for_source(group)
                export_group = group[cols].copy()
                if export_group.empty:
                    continue
                sheet_name = clean_sheet_name(Path(str(source_name)).stem)
                export_group.to_excel(writer, sheet_name=sheet_name, index=False)
        else:
            df.to_excel(writer, sheet_name="SelectedSizes", index=False)
    buffer.seek(0)
    return buffer.read()


def dataframe_to_pdf_bytes(df: pd.DataFrame, title: str = "Selected Size Data") -> bytes:
    buffer = io.BytesIO()

    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=20,
        rightMargin=20,
        topMargin=20,
        bottomMargin=20,
    )
    styles = getSampleStyleSheet()
    styles["Normal"].fontSize = 9
    export_timestamp = format_export_timestamp()
    hdr_label_style = ParagraphStyle(
        "HdrLabel",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=10,
    )
    hdr_value_style = ParagraphStyle(
        "HdrValue",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=10,
    )

    elements = [Paragraph(title, styles["Title"]), Spacer(1, 12)]

    if "_SOURCE_FILE_" in df.columns:
        grouped = list(df.groupby("_SOURCE_FILE_", sort=False))
    else:
        grouped = [("SelectedSizes", df)]

    grand_total_qty = 0
    default_col_widths: List[float] = []
    for i, (source_name, group) in enumerate(grouped):
        if group.empty:
            continue

        header_meta = {}
        if "_HEADER_META_" in group.columns:
            header_meta = group.iloc[0]["_HEADER_META_"]  # type: ignore[index]
        header_meta = header_meta if isinstance(header_meta, dict) else {}

        consolidated = build_consolidated_output(group, include_total=False)
        grand_total_qty += int(pd.to_numeric(consolidated["Qty"], errors="coerce").fillna(0).sum())

        elements.append(Paragraph("<b>CLASSIC FASHION</b>", styles["Heading2"]))
        elements.append(Paragraph("APPAREL INDUSTRY LTD.CO.", styles["Normal"]))
        elements.append(
            Paragraph(
                f"<b>Cutting Input Sheet</b> &nbsp;&nbsp; <b>CR# {header_meta.get('cr_no','')}</b> "
                f"&nbsp;&nbsp; {export_timestamp}",
                styles["Normal"],
            )
        )
        elements.append(Spacer(1, 6))

        def cell(text: str, is_value: bool = False) -> Paragraph:
            safe = escape(clean_cell(text))
            return Paragraph(safe, hdr_value_style if is_value else hdr_label_style)

        hdr_rows = [
            [cell("Facility"), cell(header_meta.get("facility", ""), True), cell("Cut#"), cell(header_meta.get("cut_no", ""), True),
             cell("Style"), cell(header_meta.get("style", ""), True), cell("Season"), cell(header_meta.get("season", ""), True)],
            [cell("To Facility"), cell(header_meta.get("to_facility", ""), True), cell("PO#"), cell(header_meta.get("po_no", ""), True),
             cell(""), cell(""), cell(""), cell("")],
            [cell("Date"), cell(header_meta.get("date", ""), True), cell("Ply Qty"), cell(header_meta.get("ply_qty", ""), True),
             cell("Color"), cell(header_meta.get("color", ""), True), cell("SO Date/ Buy"), cell(header_meta.get("so_date_buy", ""), True)],
            [cell("Shrinkage"), cell(header_meta.get("shrinkage", ""), True), cell("Marker Descr"), cell(header_meta.get("marker_descr", ""), True),
             cell("Ratio"), cell(header_meta.get("ratio", ""), True), cell("Line#"), cell(header_meta.get("line_no", ""), True)],
            [cell("Layer Group"), cell(header_meta.get("layer_group", ""), True), cell(""), cell(""), cell(""), cell(""), cell(""), cell("")],
        ]

        hdr_col_widths = [58, 108, 64, 90, 56, 260, 58, 108]
        hdr_table = Table(hdr_rows, colWidths=hdr_col_widths)
        hdr_table.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f2f2f2")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 3),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]
            )
        )
        elements.append(hdr_table)
        elements.append(Spacer(1, 8))

        headers = list(consolidated.columns)
        data = [headers] + consolidated.astype(str).values.tolist()
        col_weights = [8, 8, 9, 15, 8, 13, 6]
        total_w = 802
        unit = total_w / sum(col_weights)
        col_widths = [w * unit for w in col_weights]
        default_col_widths = col_widths

        table = Table(data, repeatRows=1, colWidths=col_widths)
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2b6cb0")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#8a8a8a")),
                    ("ALIGN", (-1, 1), (-1, -1), "RIGHT"),
                    ("FONTSIZE", (0, 0), (-1, -1), 9),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ]
            )
        )
        elements.append(table)

        if i != len(grouped) - 1:
            elements.append(PageBreak())

    if grouped and default_col_widths:
        total_table = Table(
            [["", "", "", "", "GRAND TOTAL", "", str(grand_total_qty)]],
            colWidths=default_col_widths,
        )
        total_table.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.6, colors.HexColor("#7a7a7a")),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#e8eff9")),
                    ("FONTNAME", (4, 0), (6, 0), "Helvetica-Bold"),
                    ("ALIGN", (6, 0), (6, 0), "RIGHT"),
                    ("FONTSIZE", (0, 0), (-1, -1), 9),
                ]
            )
        )
        elements.append(Spacer(1, 8))
        elements.append(total_table)

    doc.build(elements)
    buffer.seek(0)
    return buffer.read()


def inject_styles() -> None:
    st.markdown(
        """
        <style>
            :root {
                --ink-900: #0f172a;
                --ink-700: #1e3a5f;
                --ink-600: #334e68;
                --line-200: #d7e2ef;
                --line-300: #c8d4e3;
                --brand-700: #0f6e9e;
                --brand-900: #133c77;
                --surface-100: #f8fafc;
                --surface-0: #ffffff;
            }
            .stApp {
                background:
                    radial-gradient(1200px 500px at 10% 0%, #deecff 0%, transparent 55%),
                    radial-gradient(1000px 420px at 100% 15%, #e5f7ef 0%, transparent 58%),
                    var(--surface-100);
                color: var(--ink-900) !important;
            }
            .block-container {
                max-width: 1200px;
                padding-top: 1.6rem;
            }
            h1, h2, h3, h4, h5, h6, p, label, small {
                color: var(--ink-900) !important;
            }
            div[data-testid="stMarkdownContainer"] p {
                color: var(--ink-600) !important;
            }
            div[data-testid="stFileUploader"] label {
                color: var(--ink-900) !important;
                font-weight: 700;
            }
            section[data-testid="stFileUploaderDropzone"] {
                border-radius: 16px;
                border: 1px solid #243b53 !important;
                background: linear-gradient(135deg, #1d2233 0%, #232a3f 100%);
                box-shadow: 0 12px 26px rgba(16, 24, 40, 0.22);
            }
            section[data-testid="stFileUploaderDropzone"] * {
                color: #f8fbff !important;
            }
            section[data-testid="stFileUploaderDropzone"] svg {
                fill: #f8fbff !important;
            }
            .stAlert p {
                color: var(--ink-900) !important;
                font-weight: 600;
            }
            .filter-card {
                background: linear-gradient(145deg, #ffffff 0%, #f4f8ff 100%);
                border: 1px solid #d6e2f1;
                border-radius: 20px;
                padding: 22px 22px 18px 22px;
                box-shadow: 0 16px 36px rgba(20, 30, 60, 0.10);
                margin-bottom: 20px;
            }
            .filter-title {
                font-weight: 800;
                font-size: 30px;
                margin-bottom: 16px;
                color: var(--ink-900);
                letter-spacing: 0.2px;
            }
            .section-label {
                font-weight: 700;
                margin: 10px 0 8px 0;
                color: #243b53;
                font-size: 1.45rem;
            }
            div[data-testid="stButton"] > button {
                border-radius: 14px;
                min-height: 46px;
                font-weight: 700;
                letter-spacing: 0.25px;
                border: 1px solid #d3dce8;
                transition: all 0.18s ease-in-out;
            }
            div[data-testid="stButton"] > button[kind="secondary"] {
                background: #ffffff;
                color: var(--ink-700) !important;
                border-color: #bfcde0;
                box-shadow: 0 4px 11px rgba(36, 59, 83, 0.09);
            }
            div[data-testid="stButton"] > button[kind="primary"] {
                background: linear-gradient(135deg, var(--brand-900) 0%, var(--brand-700) 100%);
                color: #ffffff !important;
                border-color: #0e5a8a;
                box-shadow: 0 10px 24px rgba(15, 110, 158, 0.30);
            }
            div[data-testid="stButton"] > button[kind="primary"] span,
            div[data-testid="stButton"] > button[kind="primary"] p,
            div[data-testid="stButton"] > button[kind="primary"] div {
                color: #ffffff !important;
            }
            div[data-testid="stButton"] > button[kind="secondary"] span,
            div[data-testid="stButton"] > button[kind="secondary"] p,
            div[data-testid="stButton"] > button[kind="secondary"] div {
                color: var(--ink-700) !important;
            }
            div[data-testid="stButton"] > button:hover {
                transform: translateY(-1px) scale(1.01);
            }
            div[data-testid="stDownloadButton"] > button {
                border-radius: 12px;
                min-height: 46px;
                font-weight: 700;
                border: 1px solid #c2d0e0;
                background: linear-gradient(180deg, #ffffff 0%, #f2f6fb 100%);
                color: var(--ink-700) !important;
                box-shadow: 0 6px 16px rgba(28, 43, 64, 0.12);
            }
            div[data-baseweb="tag"] {
                color: var(--ink-900) !important;
            }
            .output-head {
                display: flex;
                align-items: center;
                justify-content: space-between;
                margin: 12px 0 8px 0;
            }
            .output-title {
                font-size: 34px;
                font-weight: 800;
                color: #102a43;
                margin: 0;
                line-height: 1.1;
            }
            .output-meta {
                color: #486581 !important;
                font-weight: 500;
                margin-top: 4px;
            }
            .output-table-wrap {
                border: 1px solid var(--line-300);
                border-radius: 16px;
                overflow: hidden;
                background: var(--surface-0);
                box-shadow: 0 14px 30px rgba(20, 33, 61, 0.10);
            }
            .output-table {
                width: 100%;
                border-collapse: collapse;
                font-size: 16px;
            }
            .output-table thead th {
                background: linear-gradient(90deg, #1b3659 0%, #23456f 100%);
                color: #ffffff !important;
                text-align: left;
                font-weight: 700;
                padding: 16px 18px;
                border-bottom: 1px solid #1a3252;
            }
            .output-table tbody td {
                padding: 14px 18px;
                border-bottom: 1px solid var(--line-200);
                color: #243b53 !important;
                font-weight: 500;
                font-size: 15px;
            }
            .output-table tbody tr:nth-child(even) td {
                background: #fbfdff;
            }
            .output-table tbody tr:last-child td {
                border-bottom: none;
            }
            .output-table tbody tr.total-row td {
                background: #e9f1ff !important;
                font-weight: 800 !important;
                color: #102a43 !important;
            }
            .qty-cell {
                text-align: right;
                font-weight: 800 !important;
                color: #102a43 !important;
            }
            .cut-pill {
                display: inline-block;
                padding: 2px 10px;
                border-radius: 999px;
                border: 1px solid #c8d4e3;
                background: #f8fbff;
                font-weight: 700;
            }
        </style>
        """,
        unsafe_allow_html=True,
    )


def render_chip_selector(
    title: str, options: List[str], state_key: str, counts: Dict[str, int]
) -> List[str]:
    if state_key not in st.session_state:
        st.session_state[state_key] = set()

    saved_options_key = f"{state_key}_options"
    if saved_options_key not in st.session_state or st.session_state[saved_options_key] != options:
        st.session_state[state_key] = set()
        st.session_state[saved_options_key] = options.copy()

    st.markdown(f"<div class='section-label'>{title}</div>", unsafe_allow_html=True)
    c1, c2, c3 = st.columns([8, 1, 1])
    with c2:
        if st.button("Select All", key=f"{state_key}_all"):
            st.session_state[state_key] = set(options)
    with c3:
        if st.button("Clear", key=f"{state_key}_clear"):
            st.session_state[state_key] = set()

    selected: Set[str] = set(st.session_state[state_key])
    chips_per_row = 8
    row_count = (len(options) + chips_per_row - 1) // chips_per_row
    for row_index in range(row_count):
        row_options = options[row_index * chips_per_row : (row_index + 1) * chips_per_row]
        row_cols = st.columns(len(row_options))
        for col, option in zip(row_cols, row_options):
            label = f"{option}  ({counts.get(option, 0)})"
            is_selected = option in selected
            if col.button(
                label,
                key=f"{state_key}_chip_{option}",
                type="primary" if is_selected else "secondary",
                use_container_width=True,
            ):
                if option in selected:
                    selected.remove(option)
                else:
                    selected.add(option)
                st.session_state[state_key] = selected

    return [opt for opt in options if opt in st.session_state[state_key]]


def app() -> None:
    st.set_page_config(page_title="PDF Size Selector", layout="wide")
    inject_styles()
    st.title("PDF Size Selector and Export")
    st.caption("Upload PDF sheets, pick sizes, and export filtered rows.")

    uploaded_files = st.file_uploader(
        "Upload one or more PDF files",
        type=["pdf"],
        accept_multiple_files=True,
    )

    if not uploaded_files:
        st.info("Upload PDF files to begin.")
        return

    all_frames: List[pd.DataFrame] = []

    with st.spinner("Reading PDFs and extracting size data..."):
        for f in uploaded_files:
            pdf_bytes = f.read()
            df = extract_pdf_data(pdf_bytes, f.name)
            if not df.empty:
                header_meta = extract_header_metadata(pdf_bytes, f.name)
                df["_HEADER_META_"] = [header_meta] * len(df)
                all_frames.append(df)

    if not all_frames:
        st.warning(
            "No size rows were detected. Try a clearer table PDF or adjust the parser rules."
        )
        return

    full_df = pd.concat(all_frames, ignore_index=True)
    full_df["_CUT_"] = full_df["_CUT_"].fillna("00").astype(str)
    sizes = sorted(full_df["_SIZE_"].dropna().unique().tolist(), key=natural_sort_key)
    cut_numbers = sorted(full_df["_CUT_"].dropna().unique().tolist(), key=natural_sort_key)
    size_counts = full_df["_SIZE_"].value_counts().to_dict()
    cut_counts = full_df["_CUT_"].value_counts().to_dict()

    st.markdown("<div class='filter-card'>", unsafe_allow_html=True)
    st.markdown("<div class='filter-title'>2. SELECT FILTERS</div>", unsafe_allow_html=True)
    selected_cuts = render_chip_selector("Cut Numbers", cut_numbers, "selected_cuts", cut_counts)
    selected_sizes = render_chip_selector("Sizes", sizes, "selected_sizes", size_counts)
    generate_clicked = st.button("Generate Size-wise Sheet", type="primary")
    st.markdown("</div>", unsafe_allow_html=True)

    if generate_clicked:
        st.session_state["generate_sheet"] = True

    if not st.session_state.get("generate_sheet"):
        st.info("Select your filters and click 'Generate Size-wise Sheet'.")
        return

    # Size selection is mandatory; cut selection is optional.
    if not selected_sizes:
        st.warning("Select at least one Size.")
        return

    cuts_to_apply = selected_cuts if selected_cuts else cut_numbers
    filtered_df = full_df[
        (full_df["_SIZE_"].isin(selected_sizes)) & (full_df["_CUT_"].isin(cuts_to_apply))
    ].copy()
    filtered_df = filtered_df.reset_index(drop=True)

    if filtered_df.empty:
        st.warning("No rows match the selected filters.")
        return

    consolidated_df = build_consolidated_output(filtered_df)

    groups = len(
        consolidated_df[
            (consolidated_df["Size"].astype(str).str.strip() != "")
            | (consolidated_df["Cut #"].astype(str).str.strip() != "")
        ]
    )
    detail_rows = consolidated_df[consolidated_df["Bundle #"].astype(str).str.upper() != "TOTAL"]
    pieces = int(pd.to_numeric(detail_rows["Qty"], errors="coerce").fillna(0).sum())

    left, right = st.columns([6, 2])
    with left:
        st.markdown("<h3 style='margin-bottom:0'>3. CONSOLIDATED OUTPUT</h3>", unsafe_allow_html=True)
        st.markdown(
            f"<div class='output-meta'>{groups} groups \u2022 {pieces} pieces</div>",
            unsafe_allow_html=True,
        )

    excel_bytes = dataframe_to_excel_bytes(consolidated_df)
    pdf_bytes = dataframe_to_pdf_bytes(filtered_df, title="Consolidated Output")

    with right:
        b1, b2 = st.columns(2)
        with b1:
            st.download_button(
                label="Export Excel",
                data=excel_bytes,
                file_name="consolidated_output.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )
        with b2:
            st.download_button(
                label="Export PDF",
                data=pdf_bytes,
                file_name="consolidated_output.pdf",
                mime="application/pdf",
                use_container_width=True,
            )

    render_consolidated_table(consolidated_df)


if __name__ == "__main__":
    app()
