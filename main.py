import re
from pathlib import Path
from google.genai import errors
from prompt_toolkit import PromptSession
from prompt_toolkit.application.current import get_app
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.styles import Style
from prompt_toolkit.application import run_in_terminal

import config
from agent.client import create_client, list_models
from agent.loop import (
    build_active_request_contents,
    build_chat_only_window,
    count_active_tokens,
    estimate_context_chars,
    format_token_badge,
    run_agent_turn,
)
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


def _extract_drag_and_drop_media(
    text: str,
    staged_images: list[Path],
    temp_clip_images: list[Path],
    staged_docs: list[Path],
) -> str:
    """
    Deteksi path file gambar atau dokumen yang di-drag & drop / di-paste ke terminal,
    stage otomatis, lalu hapus path file tersebut dari teks prompt.
    """
    if not text.strip():
        return text

    def _replace_if_dropped_file(match: re.Match) -> str:
        token = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        if not token:
            return match.group(0)

        if token.startswith("&") or token.startswith("^"):
            return match.group(0)

        candidate = Path(token).expanduser()
        ext = candidate.suffix.lower()
        if ext not in IMAGE_EXTS and ext not in DOC_EXTS:
            return match.group(0)

        try:
            resolved = candidate.resolve()
        except Exception:
            return match.group(0)

        if not resolved.is_file():
            return match.group(0)

        if ext in IMAGE_EXTS:
            _stage_image_paths([resolved], staged_images, temp_clip_images, is_temp=False)
            return ""

        if ext in DOC_EXTS:
            _stage_doc_paths([resolved], staged_docs)
            return ""

        return match.group(0)

    cleaned = DND_PATH_RE.sub(_replace_if_dropped_file, text)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _pick_document_file(work_dir: Path) -> Path | None:
    """Buka file dialog GUI jika tersedia, atau fallback ke daftar kandidat / input path."""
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

    print("\n[F3] Pilih dokumen (ketik nomor, nama/path file, atau kosongkan untuk batal):")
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
        bottom_toolbar=_bottom_toolbar,
        style=pt_style,
    )
    session.default_buffer.on_text_changed += _on_text_changed
    return session


def handle_slash_command(
    raw_input: str,
    client,
    current_model: str,
    work_dir: Path,
    max_chat_pairs: int,
    history: list,
) -> tuple[bool, str, Path, int]:
    """Kembalikan (lanjut_loop, model_terbaru, work_dir_terbaru, max_chat_pairs_terbaru)."""
    parts = raw_input.strip().split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/exit", "/quit"):
        print("Keluar dari pc-agent.")
        return False, current_model, work_dir, max_chat_pairs

    if cmd == "/clear":
        history.clear()
        print("Riwayat percakapan direset.")
        return True, current_model, work_dir, max_chat_pairs

    if cmd == "/status":
        clean_window = build_chat_only_window(history, max_pairs=max_chat_pairs)
        est_chars = estimate_context_chars(clean_window)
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
        return True, current_model, work_dir, max_chat_pairs

    if cmd == "/context":
        if not arg:
            clean_window = build_chat_only_window(history, max_pairs=max_chat_pairs)
            est_chars = estimate_context_chars(clean_window)
            print(f"Batas konteks aktif : {max_chat_pairs} pasang ({max_chat_pairs} in + {max_chat_pairs} out)")
            print(f"Item chat bersih    : {len(clean_window)} item (~{est_chars} karakter)")
            print("Gunakan `/context <angka>` (misal `/context 4` atau `/context 2`) untuk mengubah.")
            return True, current_model, work_dir, max_chat_pairs

        if arg.isdigit() and int(arg) >= 1:
            new_limit = int(arg)
            print(f"Batas konteks diubah menjadi: {new_limit} pasang ({new_limit} in + {new_limit} out)")
            return True, current_model, work_dir, new_limit

        print("Gunakan angka minimal 1, contoh: /context 4")
        return True, current_model, work_dir, max_chat_pairs

    if cmd == "/cd":
        if not arg:
            print("Gunakan: /cd <path_folder>")
            return True, current_model, work_dir, max_chat_pairs
        target = Path(arg).expanduser().resolve()
        if not target.exists() or not target.is_dir():
            print(f"Folder tidak valid: {target}")
            return True, current_model, work_dir, max_chat_pairs
        print(f"Work dir diubah ke: {target}")
        return True, current_model, target, max_chat_pairs

    if cmd == "/model":
        try:
            models = list_models(client)
        except Exception as exc:
            print(f"Gagal mengambil daftar model: {exc}")
            return True, current_model, work_dir, max_chat_pairs

        if not arg:
            print(f"Model aktif saat ini: {current_model}")
            for idx, m_name in enumerate(models, start=1):
                marker = "*" if m_name == current_model else " "
                print(f"  {marker} [{idx}] {m_name}")
            print("Gunakan `/model <nomor atau nama_model>` untuk mengganti.")
            return True, current_model, work_dir, max_chat_pairs

        if arg.isdigit():
            idx = int(arg) - 1
            if 0 <= idx < len(models):
                selected = models[idx]
                print(f"Model diganti ke: {selected}")
                return True, selected, work_dir, max_chat_pairs
            print("Nomor model di luar jangkauan.")
            return True, current_model, work_dir, max_chat_pairs

        print(f"Model diganti ke: {arg}")
        return True, arg, work_dir, max_chat_pairs

    print(
        f"Perintah tidak dikenal: {cmd} "
        f"(tersedia: /model, /context, /status, /cd, /clear, /exit)"
    )
    return True, current_model, work_dir, max_chat_pairs


def main() -> None:
    enable_windows_ansi()

    try:
        client = create_client()
    except Exception as exc:
        print(f"Error inisialisasi client: {exc}")
        return

    current_model = config.MODEL_NAME
    work_dir = config.WORK_DIR
    work_dir_ref = [work_dir]
    max_chat_pairs = config.MAX_CHAT_PAIRS
    history: list = []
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

    # print(
    #     f"pc-agent siap | model={current_model} | "
    #     f"chat_window={max_chat_pairs} in+{max_chat_pairs} out | dir={work_dir}"
    # )
    print(BANNER_ART)
    print("Perintah: /model, /context, /status, /cd, /clear, /exit")

    try:
        while True:
            work_dir_ref[0] = work_dir
            try:
                user_ansi = ACTIVE_THEME.user if ACTIVE_THEME.enabled else ""
                prompt_msg = ANSI(f"\n{active_token_badge} > {user_ansi}")
                raw_line = session.prompt(prompt_msg)
                if ACTIVE_THEME.enabled:
                    print("\033[0m", end="")
                user_input = raw_line.strip()
            except (KeyboardInterrupt, EOFError):
                if ACTIVE_THEME.enabled:
                    print("\033[0m", end="")
                print("\nKeluar.")
                break

            # Proses drag & drop / paste path gambar & dokumen jika ada yang belum tertangkap buffer
            user_input = _extract_drag_and_drop_media(
                user_input, staged_images, temp_clip_images, staged_docs
            )

            # Proses token &v di posisi mana pun pada input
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

            # Input kosong dan tidak ada gambar maupun dokumen yang di-stage: diam saja
            if not user_input and not staged_images and not staged_docs:
                continue

            if user_input.startswith("/"):
                cmd_name = user_input.split(maxsplit=1)[0].lower()
                keep_going, current_model, work_dir, max_chat_pairs = handle_slash_command(
                    raw_input=user_input,
                    client=client,
                    current_model=current_model,
                    work_dir=work_dir,
                    max_chat_pairs=max_chat_pairs,
                    history=history,
                )
                work_dir_ref[0] = work_dir
                if not keep_going:
                    break
                if cmd_name == "/clear":
                    _clear_staging(staged_images, temp_clip_images, staged_docs)
                    active_token_badge = _render_token_badge(0)
                elif cmd_name in ("/context", "/model"):
                    active_token_badge = _refresh_token_badge(
                        client=client,
                        model=current_model,
                        history=history,
                        max_chat_pairs=max_chat_pairs,
                        system_instruction=config.SYSTEM_INSTRUCTION,
                        current_badge=active_token_badge,
                    )
                continue

            if staged_images or staged_docs:
                print(_format_staged_line(staged_images, staged_docs), flush=True)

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
                )
                ai_output = ACTIVE_THEME.colorize(output, ACTIVE_THEME.ai)
                print(f"\n{ai_output}")

                active_token_badge = _refresh_token_badge(
                    client=client,
                    model=current_model,
                    history=history,
                    max_chat_pairs=max_chat_pairs,
                    system_instruction=config.SYSTEM_INSTRUCTION,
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