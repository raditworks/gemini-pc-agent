import re
from pathlib import Path
from typing import Any
from google.genai import errors
from prompt_toolkit import PromptSession
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.application.current import get_app
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.styles import Style

import config
from agent.client import create_client, list_models
from agent.instructions import LoadedInstructions, load_agents_instructions
from agent.loop import (
    build_active_request_contents,
    build_chat_only_window,
    compact_session_overflow,
    compose_system_instruction,
    count_active_tokens,
    estimate_context_chars,
    format_token_badge,
    restore_history_from_session,
    run_agent_turn,
)
from agent.session_store import SessionStore
from tools.doc_inspect import (
    DOC_EXTS,
    MAX_DOC_BYTES,
    find_exact_document,
    find_similar_documents,
)
from ui.clipboard_img import (
    IMAGE_EXTS,
    MAX_IMAGE_BYTES,
    cleanup_temp_clipboard_images,
    read_clipboard_images,
)
from ui.colors import ACTIVE_THEME, enable_windows_ansi

import time
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.theme import Theme

_CONSOLE = Console(
    theme=Theme({
        "markdown.h1": "bold bright_white",
        "markdown.h2": "bold bright_white",
        "markdown.h3": "bold white",
        "markdown.h4": "white",
        "markdown.block_quote": "cyan",
        "markdown.hr": "bright_black",
    })
)

from rich import box
from rich.console import Group
from rich.table import Table

_TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


def _split_cells(line: str) -> list[str]:
    stripped = line.strip().strip("|")
    return [cell.strip() for cell in stripped.split("|")]


def _parse_align(sep_line: str) -> list[str]:
    cells = _split_cells(sep_line)
    aligns: list[str] = []
    for cell in cells:
        left = cell.startswith(":")
        right = cell.endswith(":")
        if left and right:
            aligns.append("center")
        elif right:
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def _build_rich_table(lines: list[str]) -> Table | None:
    if len(lines) < 2 or not _TABLE_SEP_RE.match(lines[1]):
        return None

    headers = _split_cells(lines[0])
    aligns = _parse_align(lines[1])

    table = Table(
        box=box.ROUNDED,
        show_lines=True,          # garis horizontal antar baris juga muncul
        border_style="cyan",
        header_style="bold bright_white",
        padding=(0, 1),
    )

    for idx, col_name in enumerate(headers):
        justify = aligns[idx] if idx < len(aligns) else "left"
        table.add_column(Markdown(col_name), justify=justify)

    for row_line in lines[2:]:
        cells = _split_cells(row_line)
        if len(cells) < len(headers):
            cells.extend([""] * (len(headers) - len(cells)))
        elif len(cells) > len(headers):
            cells = cells[: len(headers)]
        table.add_row(*(Markdown(c) for c in cells))

    return table


def _compile_renderables(text: str) -> list:
    """Pisahkan teks menjadi Markdown biasa dan Table kotak penuh."""
    lines = text.splitlines()
    renderables: list = []
    md_buf: list[str] = []
    i = 0

    while i < len(lines):
        # Deteksi blok tabel GFM: baris header + baris separator + minimal 1 baris data
        if (
            i + 2 < len(lines)
            and _TABLE_ROW_RE.match(lines[i])
            and _TABLE_SEP_RE.match(lines[i + 1])
            and _TABLE_ROW_RE.match(lines[i + 2])
        ):
            if md_buf:
                renderables.append(Markdown("\n".join(md_buf)))
                md_buf.clear()

            table_lines = [lines[i], lines[i + 1]]
            i += 2
            while i < len(lines) and _TABLE_ROW_RE.match(lines[i]):
                table_lines.append(lines[i])
                i += 1

            tbl = _build_rich_table(table_lines)
            if tbl is not None:
                renderables.append(tbl)
            else:
                renderables.append(Markdown("\n".join(table_lines)))
            continue

        md_buf.append(lines[i])
        i += 1

    if md_buf:
        renderables.append(Markdown("\n".join(md_buf)))

    return renderables


def _print_ai_markdown(
    text: str,
    animate: bool = True,
    chunk_size: int = 48,
    delay: float = 0.012,
    skip_above: int = 1500,
) -> None:
    if not text:
        return

    final_group = Group(*_compile_renderables(text))

    if not animate or len(text) > skip_above or not _CONSOLE.is_terminal:
        _CONSOLE.print(final_group)
        return

    rendered = ""
    try:
        with Live(
            Markdown(""),
            console=_CONSOLE,
            refresh_per_second=24,
            transient=True,
        ) as live:
            for i in range(0, len(text), chunk_size):
                rendered += text[i : i + chunk_size]
                live.update(Group(*_compile_renderables(rendered)))
                time.sleep(delay)
        _CONSOLE.print(final_group)
    except KeyboardInterrupt:
        _CONSOLE.print(final_group)
# endl

ERROR_COLOR = "\033[91m"
V_TOKEN_RE = re.compile(r"(?<!\S)&v(?=\s|$)", re.IGNORECASE)
DND_PATH_RE = re.compile(
    r"""(?<!\S)(?:
        "([^"]+)"
        | '([^']+)'
        | ([^\s"']+)
    )""",
    re.VERBOSE,
)


def _render_token_badge(tokens: int) -> str:
    raw_badge = format_token_badge(tokens)
    return ACTIVE_THEME.colorize(raw_badge, ACTIVE_THEME.step)


def _refresh_token_badge(
    client,
    model: str,
    history: list,
    max_chat_pairs: int,
    system_instruction: str,
    current_badge: str,
) -> str:
    active_contents = build_active_request_contents(
        history, max_pairs=max_chat_pairs
    )
    total_tokens = count_active_tokens(
        client=client,
        model=model,
        contents=active_contents,
        system_instruction=system_instruction,
    )
    if total_tokens is None:
        return current_badge
    return _render_token_badge(total_tokens)


def _format_staged_line(
    staged_images: list[Path],
    staged_docs: list[Path],
) -> str:
    chunks: list[str] = []
    if staged_images:
        img_names = ", ".join(p.name for p in staged_images)
        chunks.append(f"{len(staged_images)} attach image: {img_names}")
    if staged_docs:
        doc_names = ", ".join(p.name for p in staged_docs)
        chunks.append(f"{len(staged_docs)} attach doc: {doc_names}")
    if not chunks:
        return ""
    return ACTIVE_THEME.colorize(
        f"[{' | '.join(chunks)}]",
        ACTIVE_THEME.image,
    )


def _print_warning(msg: str) -> None:
    print(
        ACTIVE_THEME.colorize(f"[!] {msg}", ACTIVE_THEME.step),
        flush=True,
    )


def _print_error(msg: str) -> None:
    print(
        ACTIVE_THEME.colorize(f"[x] {msg}", ERROR_COLOR),
        flush=True,
    )


def _clear_staging(
    staged_images: list[Path],
    temp_clip_images: list[Path],
    staged_docs: list[Path] | None = None,
) -> None:
    staged_images.clear()
    if staged_docs is not None:
        staged_docs.clear()
    if temp_clip_images:
        cleanup_temp_clipboard_images(temp_clip_images)
        temp_clip_images.clear()


def _stage_image_paths(
    candidates: list[Path],
    staged_images: list[Path],
    temp_clip_images: list[Path] | None = None,
    is_temp: bool = False,
) -> bool:
    added = False
    for raw in candidates:
        try:
            resolved = raw.expanduser().resolve()
        except Exception as exc:
            _print_error(f"Path gambar tidak valid '{raw}': {exc}")
            continue

        if not resolved.is_file() or resolved.suffix.lower() not in IMAGE_EXTS:
            continue

        size_bytes = resolved.stat().st_size
        if size_bytes > MAX_IMAGE_BYTES:
            size_mb = size_bytes / (1024 * 1024)
            _print_warning(
                f"Gambar '{resolved.name}' melebihi batas 8 MB ({size_mb:.2f} MB)."
            )
            if is_temp:
                cleanup_temp_clipboard_images([resolved])
            continue

        if resolved not in staged_images:
            staged_images.append(resolved)
            added = True
            if (
                is_temp
                and temp_clip_images is not None
                and resolved not in temp_clip_images
            ):
                temp_clip_images.append(resolved)

    return added


def _stage_doc_paths(
    candidates: list[Path],
    staged_docs: list[Path],
) -> bool:
    added = False
    for raw in candidates:
        try:
            resolved = raw.expanduser().resolve()
        except Exception as exc:
            _print_error(f"Path dokumen tidak valid '{raw}': {exc}")
            continue

        if not resolved.is_file() or resolved.suffix.lower() not in DOC_EXTS:
            continue

        size_bytes = resolved.stat().st_size
        if size_bytes > MAX_DOC_BYTES:
            size_mb = size_bytes / (1024 * 1024)
            _print_warning(
                f"Dokumen '{resolved.name}' melebihi batas 15 MB ({size_mb:.2f} MB)."
            )
            continue

        if resolved not in staged_docs:
            staged_docs.append(resolved)
            added = True

    return added

def _is_explicit_path_token(raw_match: str, token: str) -> bool:
    stripped_raw = raw_match.lstrip()
    if stripped_raw.startswith("&") or stripped_raw.startswith("^"):
        return False
    if token.startswith(("file://", "~", "/", "\\")):
        return True
    if len(token) >= 2 and token[1] == ":" and token[0].isalpha():
        return True
    # Drag-and-drop path biasanya punya separator folder atau diapit kutip
    if "/" in token or "\\" in token:
        return True
    return False

def _extract_drag_and_drop_media(
    text: str,
    staged_images: list[Path],
    temp_clip_images: list[Path],
    staged_docs: list[Path],
) -> str:
    if not text.strip():
        return text

    def _replace_if_dropped_file(match: re.Match) -> str:
        raw_match = match.group(0)
        quoted = match.group(1)
        token = (quoted or match.group(2) or match.group(3) or "").strip()
        if not token:
            return raw_match

        if token.startswith("&") or token.startswith("^"):
            return raw_match

        # Kalau bukan quoted path, wajib terlihat seperti path eksplisit/drop
        if not quoted and not _is_explicit_path_token(raw_match, token):
            return raw_match

        cleaned_token = token.removeprefix("file:///").removeprefix("file://")
        candidate = Path(cleaned_token).expanduser()
        ext = candidate.suffix.lower()
        if ext not in IMAGE_EXTS and ext not in DOC_EXTS:
            return raw_match

        try:
            resolved = candidate.resolve()
        except Exception:
            return raw_match

        if not resolved.is_file():
            return raw_match

        if ext in IMAGE_EXTS:
            _stage_image_paths([resolved], staged_images, temp_clip_images, is_temp=False)
            return ""

        if ext in DOC_EXTS:
            _stage_doc_paths([resolved], staged_docs)
            return ""

        return raw_match

    cleaned = DND_PATH_RE.sub(_replace_if_dropped_file, text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()

def _pick_document_file(work_dir: Path) -> Path | None:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass

        doc_exts_pattern = " ".join(f"*{ext}" for ext in sorted(DOC_EXTS))
        selected = filedialog.askopenfilename(
            title="Pilih Dokumen untuk Di-attach",
            initialdir=str(work_dir),
            filetypes=[
                ("Dokumen & Teks", doc_exts_pattern),
                ("Semua File", "*.*"),
            ],
        )
        root.destroy()

        if selected:
            return Path(selected)
        return None
    except Exception:
        pass

    print("\n[F4] Pilih dokumen (ketik nomor, nama/path file, atau kosongkan untuk batal):")
    candidates: list[Path] = []
    search_roots = [
        work_dir,
        Path.home() / "Downloads",
        Path.home() / "Documents",
        Path.home() / "Desktop",
    ]
    seen: set[Path] = set()
    for root in search_roots:
        if not root.exists() or not root.is_dir():
            continue
        for p in sorted(root.iterdir(), key=lambda x: x.name.lower()):
            if p.is_file() and p.suffix.lower() in DOC_EXTS:
                res = p.resolve()
                if res not in seen:
                    seen.add(res)
                    candidates.append(res)
            if len(candidates) >= 10:
                break
        if len(candidates) >= 10:
            break

    for idx, c_path in enumerate(candidates, start=1):
        print(f"  [{idx}] {c_path.name} ({c_path.parent})")

    choice = input("Pilihan / nama / path: ").strip().strip('"').strip("'")
    if not choice:
        return None

    if choice.isdigit():
        idx = int(choice) - 1
        if 0 <= idx < len(candidates):
            return candidates[idx]
        _print_warning("Nomor pilihan di luar jangkauan.")
        return None

    exact = find_exact_document(choice, work_dir)
    if exact:
        return exact

    stem_query = Path(choice).stem if Path(choice).suffix else choice
    similar = find_similar_documents(stem_query, work_dir)
    if len(similar) == 1:
        return similar[0]
    if len(similar) > 1:
        names = ", ".join(m.name for m in similar[:5])
        _print_warning(f"Ditemukan beberapa file mirip: {names}")
        return None

    _print_warning(f"Dokumen tidak ditemukan: {choice}")
    return None


def _create_prompt_session(
    staged_images: list[Path],
    temp_clip_images: list[Path],
    staged_docs: list[Path],
    work_dir_ref: list[Path],
) -> PromptSession:
    kb = KeyBindings()
    processing_buffer = False

    def _stage_from_clipboard_now(app) -> bool:
        valid_paths, warnings, created_temps = read_clipboard_images()
        for w in warnings:
            if "gagal" in w.lower():
                _print_error(w)
            else:
                _print_warning(w)

        if valid_paths:
            added = _stage_image_paths(
                valid_paths,
                staged_images,
                temp_clip_images,
                is_temp=bool(created_temps),
            )
            if added or staged_images or staged_docs:
                app.invalidate()
            return True
        return False

    @kb.add("c-v")
    def _handle_ctrl_v(event) -> None:
        if not _stage_from_clipboard_now(event.app):
            event.app.current_buffer.paste_from_clipboard()

    @kb.add("f2")
    def _handle_f2(event) -> None:
        _stage_from_clipboard_now(event.app)

    @kb.add("f4")
    def _handle_f4(event) -> None:
        def _open_picker():
            picked = _pick_document_file(work_dir_ref[0])
            if picked is not None:
                _stage_doc_paths([picked], staged_docs)
                try:
                    event.app.invalidate()
                except Exception:
                    pass

        run_in_terminal(_open_picker)

    @kb.add("escape")
    def _handle_escape(event) -> None:
        if staged_images or temp_clip_images or staged_docs:
            _clear_staging(staged_images, temp_clip_images, staged_docs)
            event.app.invalidate()

    @kb.add("escape", "enter")
    @kb.add("c-j")
    def _handle_newline(event) -> None:
        event.app.current_buffer.insert_text("\n")

    @kb.add("c-c")
    def _handle_ctrl_c(event) -> None:
        buf = event.app.current_buffer
        if buf.text:
            buf.reset()
            event.app.invalidate()
        else:
            event.app.exit(exception=KeyboardInterrupt(), style="class:abort")

    def _on_text_changed(buf) -> None:
        nonlocal processing_buffer
        if processing_buffer or not buf.text:
            return

        before_img = len(staged_images)
        before_doc = len(staged_docs)
        cleaned = _extract_drag_and_drop_media(
            buf.text,
            staged_images,
            temp_clip_images,
            staged_docs,
        )
        if (len(staged_images) > before_img or len(staged_docs) > before_doc) and cleaned != buf.text:
            processing_buffer = True
            try:
                buf.text = cleaned
                buf.cursor_position = len(cleaned)
            finally:
                processing_buffer = False

            try:
                app = get_app()
                if app.is_running:
                    app.invalidate()
            except Exception:
                pass

    def _bottom_toolbar():
        line = _format_staged_line(staged_images, staged_docs)
        return ANSI(line) if line else ""

    pt_style = Style.from_dict({
        "": "ansiyellow",
        "prompt": "ansiyellow",
        "bottom-toolbar": "bg:default noreverse",
        "bottom-toolbar.text": "bg:default noreverse",
    })

    session = PromptSession(
        key_bindings=kb,
        multiline=False,
        bottom_toolbar=_bottom_toolbar,
        style=pt_style,
    )
    session.default_buffer.on_text_changed += _on_text_changed
    return session


def _print_session_transcript(
    store: SessionStore,
    session_id: str,
    max_chat_pairs: int,
    show_all: bool = False,
) -> tuple[list, str]:
    restored_history, summary, selected_pairs = restore_history_from_session(
        store=store,
        session_id=session_id,
        max_pairs=max_chat_pairs,
        include_all=show_all,
    )
    session_meta = store.get_session(session_id) or {}
    title = str(session_meta.get("title") or session_id)
    print(f"\n--- Resume: {title} ({session_id}) ---")
    if summary:
        print(ACTIVE_THEME.colorize(f"[Summary]\n{summary}", ACTIVE_THEME.step))

    if not selected_pairs:
        print("(Belum ada pesan di sesi ini.)")
    else:
        for pair in selected_pairs:
            user_txt = str(pair.get("user") or "")
            model_txt = str(pair.get("model") or "")
            atts = pair.get("attachments") or []
            att_suffix = f" [{', '.join(str(a) for a in atts)}]" if atts else ""
            print(ACTIVE_THEME.colorize(f"\n> {user_txt}{att_suffix}", ACTIVE_THEME.user))
            _print_ai_markdown(model_txt, animate=False)

    print("--- Siap lanjut ---")
    return restored_history, summary

def _resolve_resume_target(
    store: SessionStore,
    arg: str,
    work_dir: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    token = arg.strip()
    if not token:
        return store.get_last_active(work_dir=work_dir), []

    if token.isdigit():
        rows = store.list_sessions(limit=200)
        idx = int(token) - 1
        if 0 <= idx < len(rows):
            return rows[idx], []
        return None, []

    exact = store.get_session(token)
    if exact is not None:
        return exact, []

    matches = store.find_sessions_by_prefix(token, limit=20)
    if len(matches) == 1:
        return matches[0], []
    if len(matches) > 1:
        return None, matches

    return None, []

def handle_slash_command(
    raw_input: str,
    client,
    store: SessionStore,
    app_dir: Path,
    current_model: str,
    work_dir: Path,
    max_chat_pairs: int,
    history: list,
    active_session_id: str | None,
    session_summary: str,
    loaded_agents: LoadedInstructions,
) -> tuple[bool, str, Path, int, str | None, str, LoadedInstructions]:
    parts = raw_input.strip().split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/exit", "/quit"):
        print("Keluar dari pc-agent.")
        return False, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

    if cmd == "/new":
        history.clear()
        print("Mulai sesi kosong baru (belum disimpan sampai ada prompt pertama).")
        return True, current_model, work_dir, max_chat_pairs, None, "", loaded_agents

    if cmd == "/clear":
        history.clear()
        print("Konteks aktif di memori direset (arsip .jsonl tetap aman).")
        return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

    if cmd == "/reload":
        loaded_agents = load_agents_instructions(app_dir=app_dir, work_dir=work_dir)
        if loaded_agents.sources:
            print("AGENTS.md dimuat ulang:")
            for src in loaded_agents.sources:
                print(f"  - {src}")
        else:
            print("Tidak ada file AGENTS.md ditemukan.")
        return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

    if cmd == "/sessions":
        rows = store.list_sessions(limit=20)
        if not rows:
            print("Belum ada sesi tersimpan.")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents
        for idx, row in enumerate(rows, start=1):
            marker = "*" if row["id"] == active_session_id else " "
            print(
                f"  {marker} [{idx}] {row['id']} | {row['title']} | "
                f"model={row['model']} | updated={row['updated_at']}"
            )
        return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

    if cmd == "/resume":
        raw_arg = arg.strip()
        if raw_arg.lower() == "all":
            rows = store.list_sessions(limit=50)
            if not rows:
                print("Belum ada sesi tersimpan.")
            else:
                for i, r in enumerate(rows, start=1):
                    title = str(r.get("title") or "(tanpa judul)")
                    print(f"{i}. {r['id']} - {title}")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

        target, ambiguous = _resolve_resume_target(store, raw_arg, work_dir=work_dir)
        if ambiguous:
            print(f"ID sesi ambigu untuk '{raw_arg}', pilih salah satu:")
            for r in ambiguous[:10]:
                print(f"  - {r['id']}")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

        if not target:
            if not raw_arg:
                print("Belum ada sesi untuk di-resume.")
            else:
                print(f"Sesi tidak ditemukan: {raw_arg}")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

        sid = str(target["id"])
        store.set_last_active(sid)
        restored, new_summary = _print_session_transcript(
            store=store,
            session_id=sid,
            max_chat_pairs=max_chat_pairs,
            show_all=False,
        )
        history[:] = restored
        model_out = str(target.get("model") or current_model)
        return True, model_out, work_dir, max_chat_pairs, sid, new_summary, loaded_agents

    if cmd == "/load":
        if not arg:
            print("Gunakan: /load <nomor atau session_id>")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents
        rows = store.list_sessions(limit=50)
        target = None
        if arg.isdigit():
            idx = int(arg) - 1
            if 0 <= idx < len(rows):
                target = rows[idx]
        else:
            target = store.get_session(arg)
            if target is None:
                target = next((r for r in rows if r["id"].startswith(arg)), None)
        if not target:
            print(f"Sesi tidak ditemukan: {arg}")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents
        sid = str(target["id"])
        store.set_last_active(sid)
        restored, new_summary = _print_session_transcript(
            store=store,
            session_id=sid,
            max_chat_pairs=max_chat_pairs,
            show_all=False,
        )
        history[:] = restored
        model_out = str(target.get("model") or current_model)
        return True, model_out, work_dir, max_chat_pairs, sid, new_summary, loaded_agents

    if cmd == "/delete":
        if not arg:
            print("Gunakan: /delete <session_id>")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents
        deleted = store.delete_session(arg, remove_file=True)
        if not deleted:
            print(f"Sesi tidak ditemukan: {arg}")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents
        print(f"Sesi dihapus: {arg}")
        if arg == active_session_id:
            history.clear()
            return True, current_model, work_dir, max_chat_pairs, None, "", loaded_agents
        return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

    if cmd == "/compact":
        if not active_session_id:
            print("Belum ada sesi aktif untuk di-compact.")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents
        from agent.loop import _default_summarize_text

        compacted, new_sum = compact_session_overflow(
            store=store,
            session_id=active_session_id,
            max_chat_pairs=max_chat_pairs,
            summarize_fn=lambda p: _default_summarize_text(client, current_model, p),
            force_all=True,
        )
        if compacted:
            print("Ringkasan sesi diperbarui.")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, new_sum, loaded_agents
        print("Tidak ada pair baru untuk diringkas.")
        return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

    if cmd == "/status":
        clean_window = build_chat_only_window(history, max_pairs=max_chat_pairs)
        est_chars = estimate_context_chars(clean_window)
        print(f"Session aktif  : {active_session_id or '(kosong)'}")
        print(f"Model aktif    : {current_model}")
        print(f"Work dir       : {work_dir}")
        print(f"Max steps      : {config.MAX_STEPS}")
        print(
            f"Batas chat     : {max_chat_pairs} pasang "
            f"({max_chat_pairs} in + {max_chat_pairs} out = {max_chat_pairs * 2} item)"
        )
        print(
            f"Chat tersimpan : {len(clean_window)} item bersih dari "
            f"{len(history)} total item (~{est_chars} karakter)"
        )
        print(f"AGENTS.md      : {', '.join(loaded_agents.sources) or '(none)'}")
        print(f"Summary aktif  : {'ya' if session_summary else 'tidak'}")
        return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

    if cmd == "/context":
        if not arg:
            clean_window = build_chat_only_window(history, max_pairs=max_chat_pairs)
            est_chars = estimate_context_chars(clean_window)
            print(f"Batas konteks aktif : {max_chat_pairs} pasang ({max_chat_pairs} in + {max_chat_pairs} out)")
            print(f"Item chat bersih    : {len(clean_window)} item (~{est_chars} karakter)")
            print("Gunakan `/context <angka>` (misal `/context 4` atau `/context 2`) untuk mengubah.")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

        if arg.isdigit() and int(arg) >= 1:
            new_limit = int(arg)
            print(f"Batas konteks diubah menjadi: {new_limit} pasang ({new_limit} in + {new_limit} out)")
            return True, current_model, work_dir, new_limit, active_session_id, session_summary, loaded_agents

        print("Gunakan angka minimal 1, contoh: /context 4")
        return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

    if cmd == "/cd":
        if not arg:
            print("Gunakan: /cd <path_folder>")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents
        target = Path(arg).expanduser().resolve()
        if not target.exists() or not target.is_dir():
            print(f"Folder tidak valid: {target}")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents
        loaded_agents = load_agents_instructions(app_dir=app_dir, work_dir=target)
        print(f"Work dir diubah ke: {target}")
        return True, current_model, target, max_chat_pairs, active_session_id, session_summary, loaded_agents

    if cmd == "/model":
        try:
            models = list_models(client)
        except Exception as exc:
            print(f"Gagal mengambil daftar model: {exc}")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

        if not arg:
            print(f"Model aktif saat ini: {current_model}")
            for idx, m_name in enumerate(models, start=1):
                marker = "*" if m_name == current_model else " "
                print(f"  {marker} [{idx}] {m_name}")
            print("Gunakan `/model <nomor atau nama_model>` untuk mengganti.")
            return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

        selected = current_model
        if arg.isdigit():
            idx = int(arg) - 1
            if 0 <= idx < len(models):
                selected = models[idx]
            else:
                print("Nomor model di luar jangkauan.")
                return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents
        else:
            selected = arg

        if active_session_id:
            store.update_model(active_session_id, selected)
        print(f"Model diganti ke: {selected}")
        return True, selected, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents

    print(
        f"Perintah tidak dikenal: {cmd} "
        f"(tersedia: /resume, /sessions, /load, /new, /compact, /reload, /delete, /model, /context, /status, /cd, /clear, /exit)"
    )
    return True, current_model, work_dir, max_chat_pairs, active_session_id, session_summary, loaded_agents


def main() -> None:
    enable_windows_ansi()

    try:
        client = create_client()
    except Exception as exc:
        print(f"Error inisialisasi client: {exc}")
        return

    app_dir = Path(__file__).resolve().parent
    store = SessionStore(app_dir / "sessions")

    current_model = config.MODEL_NAME
    work_dir = Path(config.WORK_DIR).expanduser().resolve()
    work_dir_ref = [work_dir]
    max_chat_pairs = config.MAX_CHAT_PAIRS
    history: list = []
    active_session_id: str | None = None
    session_summary: str = ""
    loaded_agents = load_agents_instructions(app_dir=app_dir, work_dir=work_dir)
    active_token_badge = _render_token_badge(0)

    staged_images: list[Path] = []
    temp_clip_images: list[Path] = []
    staged_docs: list[Path] = []
    session = _create_prompt_session(
        staged_images,
        temp_clip_images,
        staged_docs,
        work_dir_ref,
    )

    BANNER_ART = r"""
     ____   ____       _    ____ _____ _   _ _____
    |  _ \ / ___|     / \  / ___| ____| \ | |_   _|
    | |_) | |        / _ \| |  _|  _| |  \| | | |
    |  __/| |___    / ___ \ |_| | |___| |\  | | |
    |_|    \____|  /_/   \_\____|_____|_| \_| |_|
    """

    print(BANNER_ART)
    print(
        "Perintah: /resume, /sessions, /load, /new, /compact, /reload, "
        "/delete, /model, /context, /status, /cd, /clear, /exit"
    )

    try:
        while True:
            work_dir_ref[0] = work_dir
            effective_sys_prompt = compose_system_instruction(
                base_instruction=config.SYSTEM_INSTRUCTION,
                agents_instruction=loaded_agents.text,
                session_summary=session_summary,
            )

            try:
                user_ansi = ACTIVE_THEME.user if ACTIVE_THEME.enabled else ""
                prompt_msg = ANSI(f"\n{active_token_badge} > {user_ansi}")
                raw_line = session.prompt(prompt_msg)
                if ACTIVE_THEME.enabled:
                    print("\033[0m", end="")
                user_input = raw_line.strip()
            except KeyboardInterrupt:
                if ACTIVE_THEME.enabled:
                    print("\033[0m", end="")
                print("\n[Input direset]")
                continue
            except EOFError:
                if ACTIVE_THEME.enabled:
                    print("\033[0m", end="")
                print("\nKeluar.")
                break

            user_input = _extract_drag_and_drop_media(
                user_input, staged_images, temp_clip_images, staged_docs
            )

            if V_TOKEN_RE.search(user_input):
                valid_paths, warnings, created_temps = read_clipboard_images()
                for w in warnings:
                    if "gagal" in w.lower():
                        _print_error(w)
                    else:
                        _print_warning(w)
                if valid_paths:
                    _stage_image_paths(
                        valid_paths,
                        staged_images,
                        temp_clip_images,
                        is_temp=bool(created_temps),
                    )
                user_input = re.sub(r"\s{2,}", " ", V_TOKEN_RE.sub("", user_input)).strip()

            if not user_input and not staged_images and not staged_docs:
                continue

            if user_input.startswith("/"):
                cmd_name = user_input.split(maxsplit=1)[0].lower()
                (
                    keep_going,
                    current_model,
                    work_dir,
                    max_chat_pairs,
                    active_session_id,
                    session_summary,
                    loaded_agents,
                ) = handle_slash_command(
                    raw_input=user_input,
                    client=client,
                    store=store,
                    app_dir=app_dir,
                    current_model=current_model,
                    work_dir=work_dir,
                    max_chat_pairs=max_chat_pairs,
                    history=history,
                    active_session_id=active_session_id,
                    session_summary=session_summary,
                    loaded_agents=loaded_agents,
                )
                work_dir_ref[0] = work_dir
                if not keep_going:
                    break
                if cmd_name in ("/clear", "/new"):
                    _clear_staging(staged_images, temp_clip_images, staged_docs)
                    active_token_badge = _render_token_badge(0)
                elif cmd_name in ("/context", "/model", "/resume", "/load", "/compact"):
                    refreshed_sys = compose_system_instruction(
                        base_instruction=config.SYSTEM_INSTRUCTION,
                        agents_instruction=loaded_agents.text,
                        session_summary=session_summary,
                    )
                    active_token_badge = _refresh_token_badge(
                        client=client,
                        model=current_model,
                        history=history,
                        max_chat_pairs=max_chat_pairs,
                        system_instruction=refreshed_sys,
                        current_badge=active_token_badge,
                    )
                continue

            if staged_images or staged_docs:
                print(_format_staged_line(staged_images, staged_docs), flush=True)

            created_sid_holder: list[str] = []

            def _on_session_created(sid: str) -> None:
                created_sid_holder.append(sid)

            try:
                output = run_agent_turn(
                    client=client,
                    model=current_model,
                    history=history,
                    user_prompt=user_input,
                    work_dir=work_dir,
                    system_instruction=config.SYSTEM_INSTRUCTION,
                    max_steps=config.MAX_STEPS,
                    max_chat_pairs=max_chat_pairs,
                    extra_image_paths=list(staged_images),
                    extra_doc_paths=list(staged_docs),
                    session_store=store,
                    session_id=active_session_id,
                    agents_instruction=loaded_agents.text,
                    session_summary=session_summary,
                    auto_compact=True,
                    summary_model=current_model,
                    on_session_created=_on_session_created,
                )
                if created_sid_holder:
                    active_session_id = created_sid_holder[-1]

                if active_session_id:
                    latest_sess = store.get_session(active_session_id)
                    if latest_sess:
                        session_summary = str(latest_sess.get("summary") or "")

                print()
                _print_ai_markdown(output, animate=True)

                refreshed_sys = compose_system_instruction(
                    base_instruction=config.SYSTEM_INSTRUCTION,
                    agents_instruction=loaded_agents.text,
                    session_summary=session_summary,
                )
                active_token_badge = _refresh_token_badge(
                    client=client,
                    model=current_model,
                    history=history,
                    max_chat_pairs=max_chat_pairs,
                    system_instruction=refreshed_sys,
                    current_badge=active_token_badge,
                )
            except errors.APIError as exc:
                _print_error(f"API Gemini error ({exc.code}): {exc.message}")
                if history and getattr(history[-1], "role", None) == "user":
                    history.pop()
            except Exception as exc:
                _print_error(f"Terjadi kesalahan saat memproses turn: {exc}")
                if history and getattr(history[-1], "role", None) == "user":
                    history.pop()
            finally:
                _clear_staging(staged_images, temp_clip_images, staged_docs)
    finally:
        _clear_staging(staged_images, temp_clip_images, staged_docs)


if __name__ == "__main__":
    main()