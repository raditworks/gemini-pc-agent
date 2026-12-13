import csv
import io
import mimetypes
from pathlib import Path
from docx import Document
from google.genai import types
from openpyxl import load_workbook
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pypdf import PdfReader

DOC_EXTS = {
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
    ".csv",
    ".txt",
    ".md",
    ".markdown",
    ".json",
    ".yaml",
    ".yml",
    ".log",
    ".py",
    ".js",
    ".ts",
    ".html",
    ".htm",
    ".css",
    ".sql",
    ".xml",
    ".ini",
    ".toml",
}

SKIP_DIRS = {".venv", "venv", ".git", "__pycache__", "node_modules", ".idea", ".vscode"}
MAX_DOC_BYTES = 15 * 1024 * 1024  # 15 MB
DEFAULT_MAX_DOC_CHARS = 24000
MAX_SHEET_ROWS = 300
MAX_SHEET_COLS = 30


def _search_roots(work_dir: Path) -> list[Path]:
    roots: list[Path] = []
    for p in [
        work_dir,
        Path.home() / "Downloads",
        Path.home() / "Documents",
        Path.home() / "Desktop",
    ]:
        if p.exists() and p.is_dir() and p.resolve() not in roots:
            roots.append(p.resolve())
    return roots


def _iter_doc_files_recursive(root: Path) -> list[Path]:
    if not root.exists() or not root.is_dir():
        return []
    results: list[Path] = []
    for p in root.rglob("*"):
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.is_file() and p.suffix.lower() in DOC_EXTS:
            results.append(p.resolve())
    return results


def find_exact_document(raw_target: str, work_dir: Path) -> Path | None:
    cleaned_raw = (raw_target or "").strip().strip('"').strip("'")
    if not cleaned_raw:
        return None

    expanded = Path(cleaned_raw).expanduser()
    if expanded.suffix.lower() not in DOC_EXTS:
        return None

    direct_candidates = (
        [expanded] if expanded.is_absolute() else [work_dir / expanded, expanded]
    )
    for cand in direct_candidates:
        if cand.is_file() and cand.suffix.lower() in DOC_EXTS:
            return cand.resolve()

    target_name = expanded.name.lower()
    for root in _search_roots(work_dir):
        for doc_path in _iter_doc_files_recursive(root):
            if doc_path.name.lower() == target_name:
                return doc_path

    return None


def find_similar_documents(query_stem: str, work_dir: Path, limit: int = 8) -> list[Path]:
    q = (query_stem or "").strip().lower()
    if not q:
        return []

    q_tokens = [t for t in q.replace("-", "_").replace(" ", "_").split("_") if t]
    scored: list[tuple[int, Path]] = []
    seen: set[Path] = set()

    for root_idx, root in enumerate(_search_roots(work_dir)):
        root_bonus = 50 if root_idx == 0 else 0
        for doc_path in _iter_doc_files_recursive(root):
            if doc_path in seen:
                continue
            seen.add(doc_path)

            stem = doc_path.stem.lower()
            score = 0
            if stem == q:
                score = 100 + root_bonus
            elif stem.startswith(q):
                score = 80 + root_bonus
            elif q in stem:
                score = 65 + root_bonus
            elif q_tokens and all(tok in stem for tok in q_tokens):
                score = 50 + root_bonus
            elif q_tokens and any(tok in stem for tok in q_tokens):
                matched_count = sum(1 for tok in q_tokens if tok in stem)
                score = (20 * matched_count) + root_bonus

            if score > 0:
                scored.append((score, doc_path))

        if root_idx == 0 and scored:
            break

    scored.sort(key=lambda item: (-item[0], item[1].name.lower()))
    return [path for _, path in scored[:limit]]


def _extract_pdf_text(path: Path) -> str:
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as exc:
            raise ValueError(f"PDF terenkripsi dan tidak bisa dibuka otomatis: {exc}") from exc

    total_pages = len(reader.pages)
    pages_out: list[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        raw = page.extract_text() or ""
        cleaned = "\n".join(line.strip() for line in raw.splitlines() if line.strip())
        pages_out.append(
            f"[Halaman {idx}/{total_pages}]\n"
            f"{cleaned or '(Tidak ada teks terbaca / kemungkinan hasil scan)'}"
        )
    return "\n\n".join(pages_out)


def _extract_docx_text(path: Path) -> str:
    doc = Document(str(path))
    parts: list[str] = []

    for p in doc.paragraphs:
        txt = p.text.strip()
        if txt:
            parts.append(txt)

    for t_idx, table in enumerate(doc.tables, start=1):
        parts.append(f"\n[Tabel {t_idx}]")
        for row in table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            parts.append(" | ".join(cells))

    return "\n".join(parts)


def _collect_pptx_shape_texts(shape, items: list[str]) -> None:
    if getattr(shape, "shape_type", None) == MSO_SHAPE_TYPE.GROUP:
        for child in shape.shapes:
            _collect_pptx_shape_texts(child, items)
        return

    if getattr(shape, "has_text_frame", False) and shape.text_frame:
        txt = shape.text_frame.text.strip()
        if txt:
            items.append(txt)

    if getattr(shape, "has_table", False) and shape.has_table:
        for row in shape.table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            items.append(" | ".join(cells))


def _extract_pptx_text(path: Path) -> str:
    prs = Presentation(str(path))
    total_slides = len(prs.slides)
    slides_out: list[str] = []

    for s_idx, slide in enumerate(prs.slides, start=1):
        items: list[str] = []
        for shape in slide.shapes:
            _collect_pptx_shape_texts(shape, items)

        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                items.append(f"[Catatan Slide]: {notes}")

        joined = "\n".join(items) if items else "(Slide kosong)"
        slides_out.append(f"[Slide {s_idx}/{total_slides}]\n{joined}")

    return "\n\n".join(slides_out)


def _extract_xlsx_text(path: Path) -> str:
    wb = load_workbook(filename=str(path), read_only=True, data_only=True)
    try:
        sheets_out: list[str] = []
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows_txt: list[str] = []
            row_count = 0
            truncated_rows = False

            for row in ws.iter_rows(values_only=True):
                trimmed_row = list(row[:MAX_SHEET_COLS])
                if any(v is not None and str(v).strip() != "" for v in trimmed_row):
                    row_count += 1
                    if row_count > MAX_SHEET_ROWS:
                        truncated_rows = True
                        break
                    cells = [
                        "" if v is None else str(v).strip().replace("\n", " ")
                        for v in trimmed_row
                    ]
                    rows_txt.append(" | ".join(cells))

            if truncated_rows:
                rows_txt.append(f"...(baris dibatasi sampai {MAX_SHEET_ROWS} baris per sheet)...")

            body = "\n".join(rows_txt) if rows_txt else "(Sheet kosong)"
            sheets_out.append(f"[Sheet: {sheet_name}]\n{body}")
        return "\n\n".join(sheets_out)
    finally:
        wb.close()


def _extract_csv_text(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="replace")
    sample = raw[:4096]
    delimiter = ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        if sample.count(";") > sample.count(","):
            delimiter = ";"

    reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
    rows_txt: list[str] = []
    for idx, row in enumerate(reader, start=1):
        if idx > MAX_SHEET_ROWS:
            rows_txt.append(f"...(baris dibatasi sampai {MAX_SHEET_ROWS} baris)...")
            break
        trimmed = row[:MAX_SHEET_COLS]
        if any(cell.strip() for cell in trimmed):
            rows_txt.append(" | ".join(cell.strip().replace("\n", " ") for cell in trimmed))
    return "\n".join(rows_txt)


def _extract_plain_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def extract_document_payload(path: Path, max_chars: int = DEFAULT_MAX_DOC_CHARS) -> str:
    resolved = path.expanduser().resolve()
    ext = resolved.suffix.lower()

    if ext == ".pdf":
        raw_content = _extract_pdf_text(resolved)
    elif ext == ".docx":
        raw_content = _extract_docx_text(resolved)
    elif ext == ".pptx":
        raw_content = _extract_pptx_text(resolved)
    elif ext == ".xlsx":
        raw_content = _extract_xlsx_text(resolved)
    elif ext == ".csv":
        raw_content = _extract_csv_text(resolved)
    elif ext in DOC_EXTS:
        raw_content = _extract_plain_text(resolved)
    else:
        raise ValueError(f"Ekstensi dokumen tidak didukung: {ext}")

    truncated = False
    if len(raw_content) > max_chars:
        raw_content = (
            raw_content[:max_chars].rstrip()
            + "\n\n...[isi dokumen dipotong karena batas karakter aman]..."
        )
        truncated = True

    return (
        f"=== DOKUMEN TERLAMPIR: {resolved.name} ===\n"
        f"Path: {resolved}\n"
        f"Format: {ext}\n"
        f"Terpotong: {'ya' if truncated else 'tidak'}\n\n"
        f"{raw_content}\n"
        f"=== AKHIR DOKUMEN: {resolved.name} ==="
    )


def build_document_part(path: Path) -> types.Part:
    resolved = path.expanduser().resolve()
    ext = resolved.suffix.lower()
    mime_map = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".csv": "text/csv",
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".json": "application/json",
    }
    guessed, _ = mimetypes.guess_type(resolved.name)
    mime_type = mime_map.get(ext) or (guessed if guessed else "text/plain")
    return types.Part.from_bytes(data=resolved.read_bytes(), mime_type=mime_type)