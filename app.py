import io
import re
from datetime import datetime
from html import escape
import os
from pathlib import Path
from typing import Dict, List, Set

import pandas as pd
import pdfplumber
import streamlit as st
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

SIZE_HEADER_HINTS = {"size", "sz", "sizes"}
CUT_HEADER_HINTS = {"cut", "cut no", "cut number", "cutno", "cutnumber"}
INTERNAL_COLUMNS = {"_SIZE_", "_CUT_", "_HEADER_META_", "_STYLE_"}
SIZE_VALUE_PATTERN = re.compile(
    r"^(?:XXXS|XXS|XS|S|M|L|XL|XXL|XXXL|2XL|3XL|4XL|5XL|6XL|\d{2,3}|\d{1,3}(?:[A-WYZ])?|\d{1,3}X\d{1,3}(?:[A-WYZ])?)$",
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
    return bool(SIZE_VALUE_PATTERN.match(normalize_size_token(value)))


def normalize_size_token(value: str) -> str:
    token = clean_cell(value).upper()
    token = re.sub(r"\s*[Xx]\s*", "X", token)
    token = token.rstrip(".")
    return token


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

                    size_val = normalize_size_token(values[size_idx])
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
                    row_obj["_SIZE_"] = size_val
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
        r"^\s*(\d+)\s+([A-Z0-9]+)\s+([A-Z0-9/_-]+)\s+\S+\s+([A-Z0-9X]+)-[A-Z]+\s+(\d+)\s*-\s*(\d+)\s+(\d+)\s*$",
        flags=re.IGNORECASE,
    )
    block_row_pattern = re.compile(
        r"\b(\d{3,4})\s+([A-Z]\d)\s+([A-Z0-9/_-]+)\s+[A-Z0-9]\s+([0-9A-Z]+(?:X[0-9A-Z]+)?(?:-REG)?\.?)\s+(\d+)\s*-\s*(\d+)\s+(\d{1,3})\b",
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
                size_token = normalize_size_token(size_raw)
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

            # Handle multi-column text PDFs where multiple bundle rows are on one line.
            for match in block_row_pattern.finditer(text):
                bundle_no, shade_raw, sticker_raw, size_raw, serial_start, serial_end, qty_raw = match.groups()
                size_token = normalize_size_token(size_raw)
                base_size = size_token.split("-")[0] if "-REG" in size_token else size_token
                if not looks_like_size(base_size):
                    continue

                fallback_rows.append(
                    {
                        "Page": str(page_index),
                        "Bundle#": bundle_no,
                        "Shade": shade_raw.upper(),
                        "Sticker Color": sticker_raw.upper(),
                        "Size": size_token,
                        "Serial Range": f"{serial_start} - {serial_end}",
                        "Qty": qty_raw,
                        "_SIZE_": base_size,
                        "_CUT_": page_cut,
                    }
                )

    if not fallback_rows:
        return pd.DataFrame()

    df = pd.DataFrame(fallback_rows)
    df = df.drop_duplicates().reset_index(drop=True)
    return df


def extract_pdf_data(pdf_bytes: bytes, source_name: str) -> pd.DataFrame:
    table_df = extract_from_tables(pdf_bytes)
    text_df = extract_from_text_fallback(pdf_bytes)

    # Use the richer extraction result; some PDFs yield partial rows from table parsing.
    df = table_df if len(table_df) >= len(text_df) else text_df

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


def unique_join(values: List[str]) -> str:
    cleaned = [clean_cell(v) for v in values if clean_cell(v)]
    uniq = sorted(set(cleaned), key=natural_sort_key)
    return ", ".join(uniq)


def build_consolidated_output(
    filtered_df: pd.DataFrame, include_total: bool = True, collapse_repeats: bool = True
) -> pd.DataFrame:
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

    if collapse_repeats:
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


def build_pdf_header_values(filtered_df: pd.DataFrame, selected_sizes: List[str]) -> Dict[str, str]:
    meta_values: List[Dict[str, str]] = []
    if "_HEADER_META_" in filtered_df.columns:
        for v in filtered_df["_HEADER_META_"].tolist():
            if isinstance(v, dict):
                meta_values.append(v)

    def from_meta(key: str) -> str:
        return unique_join([str(m.get(key, "")) for m in meta_values])

    po_values: List[str] = []
    for m in meta_values:
        raw = str(m.get("po_no", ""))
        po_values.extend([clean_cell(x) for x in raw.split(",") if clean_cell(x)])

    current = datetime.now().astimezone()
    current_date = f"{current.month}/{current.day}/{current.year}"

    try:
        generated_by = os.getlogin()
    except Exception:
        generated_by = os.environ.get("USERNAME", "System")

    cuts = sorted(filtered_df["_CUT_"].dropna().astype(str).unique().tolist(), key=natural_sort_key)
    sizes = sorted([str(s) for s in selected_sizes], key=natural_sort_key)

    so_dates = []
    for m in meta_values:
        so_raw = clean_cell(str(m.get("so_date_buy", "")))
        if so_raw:
            so_dates.append(so_raw.split("(")[0].strip())

    return {
        "Facility": from_meta("facility"),
        "Date": current_date,
        "Style": from_meta("style"),
        "Colour": from_meta("color"),
        "PO(s)": unique_join(po_values),
        "Selected Sizes": ", ".join(sizes),
        "Cut No(s)": ", ".join(cuts),
        "Shrinkages": from_meta("shrinkage"),
        "Line": from_meta("line_no"),
        "Season": from_meta("season"),
        "SO Date": unique_join(so_dates),
        "Generated By": generated_by,
    }


def build_size_cut_summary(body_df: pd.DataFrame) -> pd.DataFrame:
    df = body_df.copy()
    df["Qty"] = pd.to_numeric(df["Qty"], errors="coerce").fillna(0).astype(int)
    df["Size"] = df["Size"].astype(str)
    df["Cut #"] = df["Cut #"].astype(str)
    size_order = sorted(df["Size"].dropna().unique().tolist(), key=natural_sort_key)

    pivot = (
        df.pivot_table(index="Cut #", columns="Size", values="Qty", aggfunc="sum", fill_value=0)
        .reindex(columns=size_order, fill_value=0)
        .reset_index()
    )
    pivot = pivot.sort_values(by="Cut #", key=lambda s: s.map(natural_sort_key)).reset_index(drop=True)
    pivot["Total"] = pivot[size_order].sum(axis=1)

    grand = {"Cut #": "GRAND TOTAL"}
    for s in size_order:
        grand[s] = int(pivot[s].sum())
    grand["Total"] = int(pivot["Total"].sum())
    pivot = pd.concat([pivot, pd.DataFrame([grand])], ignore_index=True)
    return pivot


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
        pagesize=A4,
        leftMargin=18,
        rightMargin=18,
        topMargin=18,
        bottomMargin=18,
    )
    styles = getSampleStyleSheet()
    styles["Normal"].fontSize = 9
    styles["Title"].fontName = "Times-Bold"
    styles["Title"].alignment = 0
    styles["Normal"].fontName = "Times-Roman"
    elements = [Paragraph("Size-wise Consolidated Sheet", styles["Title"]), Spacer(1, 8)]
    available_width = A4[0] - doc.leftMargin - doc.rightMargin

    body_df = build_consolidated_output(df, include_total=False, collapse_repeats=False)
    selected_sizes = sorted(df["_SIZE_"].dropna().astype(str).unique().tolist(), key=natural_sort_key)
    header_values = build_pdf_header_values(df, selected_sizes)

    header_order = [
        "Facility",
        "Date",
        "Style",
        "Colour",
        "PO(s)",
        "Selected Sizes",
        "Cut No(s)",
        "Shrinkages",
        "Line",
        "Season",
        "SO Date",
        "Generated By",
    ]

    hdr_rows: List[List[Paragraph]] = []
    for idx in range(0, len(header_order), 2):
        left_key = header_order[idx]
        right_key = header_order[idx + 1] if idx + 1 < len(header_order) else ""
        left_val = header_values.get(left_key, "")
        right_val = header_values.get(right_key, "") if right_key else ""
        hdr_rows.append(
            [
                Paragraph(f"<b>{escape(left_key)}</b>", styles["Normal"]),
                Paragraph(escape(left_val), styles["Normal"]),
                Paragraph(f"<b>{escape(right_key)}</b>" if right_key else "", styles["Normal"]),
                Paragraph(escape(right_val), styles["Normal"]),
            ]
        )

    header_table = Table(hdr_rows, colWidths=[72, 205, 72, 206], hAlign="LEFT")
    header_table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#666666")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f7f7f7")),
                ("FONTNAME", (0, 0), (-1, -1), "Times-Roman"),
                ("FONTNAME", (0, 0), (0, -1), "Times-Bold"),
                ("FONTNAME", (2, 0), (2, -1), "Times-Bold"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    elements.append(header_table)
    elements.append(Spacer(1, 8))

    body_cols = ["Size", "Cut #", "Bundle #", "Serial Range", "Shade", "Sticker Color", "Qty"]
    body_display = body_df.rename(columns={"Sticker Color": "Sticker"})[  # type: ignore[call-arg]
        ["Size", "Cut #", "Bundle #", "Serial Range", "Shade", "Sticker", "Qty"]
    ]
    body_data = [list(body_display.columns)] + body_display.astype(str).values.tolist()
    body_col_widths = [45, 50, 60, 100, 45, 65, 35]
    body_table = Table(body_data, repeatRows=1, colWidths=body_col_widths, hAlign="LEFT")
    body_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2b6cb0")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Times-Bold"),
                ("FONTNAME", (0, 1), (-1, -1), "Times-Roman"),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#8a8a8a")),
                ("ALIGN", (-1, 1), (-1, -1), "RIGHT"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    elements.append(body_table)
    elements.append(Spacer(1, 10))

    summary_df = build_size_cut_summary(body_df)
    summary_cols = list(summary_df.columns)
    summary_data = [summary_cols] + summary_df.astype(str).values.tolist()
    summary_col_count = len(summary_cols)
    first_col = 70
    last_col = 55
    middle_cols = max(summary_col_count - 2, 1)
    middle_w = max(32, int((available_width - first_col - last_col) / middle_cols))
    summary_col_widths = [first_col] + [middle_w] * (summary_col_count - 2) + [last_col]
    elements.append(Paragraph("<b>SUMMARY SECTION</b>", styles["Heading4"]))
    summary_table = Table(summary_data, repeatRows=1, colWidths=summary_col_widths, hAlign="LEFT")
    summary_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e9eef5")),
                ("FONTNAME", (0, 0), (-1, 0), "Times-Bold"),
                ("FONTNAME", (0, 1), (-1, -1), "Times-Roman"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#7f7f7f")),
                ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                ("FONTNAME", (0, -1), (-1, -1), "Times-Bold"),
                ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f5f8fc")),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
            ]
        )
    )
    elements.append(summary_table)
    elements.append(Spacer(1, 12))
    elements.append(Paragraph("Verification Signature: ________________________________", styles["Normal"]))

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
                df["_STYLE_"] = header_meta.get("style", "")
                all_frames.append(df)

    if not all_frames:
        st.warning(
            "No size rows were detected. Try a clearer table PDF or adjust the parser rules."
        )
        return

    full_df = pd.concat(all_frames, ignore_index=True)
    full_df["_CUT_"] = full_df["_CUT_"].fillna("00").astype(str)
    full_df["_STYLE_"] = full_df["_STYLE_"].fillna("").astype(str)
    sizes = sorted(full_df["_SIZE_"].dropna().unique().tolist(), key=natural_sort_key)
    cut_numbers = sorted(full_df["_CUT_"].dropna().unique().tolist(), key=natural_sort_key)
    styles = sorted([s for s in full_df["_STYLE_"].dropna().unique().tolist() if clean_cell(s)])
    size_counts = full_df["_SIZE_"].value_counts().to_dict()
    cut_counts = full_df["_CUT_"].value_counts().to_dict()
    style_counts = full_df["_STYLE_"].value_counts().to_dict()

    st.markdown("<div class='filter-card'>", unsafe_allow_html=True)
    st.markdown("<div class='filter-title'>2. SELECT FILTERS</div>", unsafe_allow_html=True)
    selected_styles = render_chip_selector("Styles", styles, "selected_styles", style_counts)
    selected_cuts = render_chip_selector("Cut Numbers", cut_numbers, "selected_cuts", cut_counts)
    selected_sizes = render_chip_selector("Sizes", sizes, "selected_sizes", size_counts)
    generate_clicked = st.button("Generate Size-wise Sheet", type="primary")
    st.markdown("</div>", unsafe_allow_html=True)

    if generate_clicked:
        st.session_state["generate_sheet"] = True

    if not st.session_state.get("generate_sheet"):
        st.info("Select your filters and click 'Generate Size-wise Sheet'.")
        return

    # Style and Size selection are mandatory; cut selection is optional.
    if not selected_styles or not selected_sizes:
        st.warning("Select at least one Style and one Size.")
        return

    cuts_to_apply = selected_cuts if selected_cuts else cut_numbers
    styles_to_apply = selected_styles if selected_styles else styles
    filtered_df = full_df[
        (full_df["_STYLE_"].isin(styles_to_apply))
        & (full_df["_SIZE_"].isin(selected_sizes))
        & (full_df["_CUT_"].isin(cuts_to_apply))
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

    pdf_bytes = dataframe_to_pdf_bytes(filtered_df, title="Consolidated Output")

    with right:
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
