import json
import mimetypes
import re
from pathlib import Path
from typing import Callable

from google import genai
from google.genai import types

from agent.client import generate_step, get_agent_tools
from agent.session_store import SessionStore
from tools.doc_inspect import (
    DOC_EXTS,
    MAX_DOC_BYTES,
    extract_document_payload,
    find_exact_document,
    find_similar_documents,
)
from tools.shell import is_risky_command, run_shell
from tools.web_inspect import inspect_url, review_site_pages
from ui.clipboard_img import IMAGE_EXTS, MAX_IMAGE_BYTES
from ui.colors import ACTIVE_THEME

# Mencocokkan:
# 1) &"nama file.jpg" atau &'nama file.jpg' atau &nama_file.jpg (dengan ekstensi)
# 2) &"nama mirip" atau &'nama mirip' atau &nama_mirip (tanpa ekstensi, berhenti sebelum spasi/kutip)
AND_TOKEN_PATTERN = re.compile(
    r"""(?<!\S)&(?:
        "([^"]+)"
        | '([^']+)'
        | ([^\s"']+)
    )""",
    re.VERBOSE,
)

# Mencocokkan:
# 1) ^"nama file.pdf" atau ^'nama file.pdf' atau ^nama_file.docx (dengan ekstensi / path)
# 2) ^"nama mirip" atau ^'nama mirip' atau ^nama_mirip (tanpa ekstensi untuk cari file mirip)
CARET_TOKEN_PATTERN = re.compile(
    r"""(?<!\S)\^(?:
        "([^"]+)"
        | '([^']+)'
        | ([^\s"']+)
    )""",
    re.VERBOSE,
)

SummarizeFn = Callable[[str], str]


def _is_plain_text_turn(content: types.Content) -> bool:
    role = getattr(content, "role", None)
    parts = getattr(content, "parts", None) or []
    if not parts:
        return False

    has_tool_part = any(
        getattr(p, "function_call", None) or getattr(p, "function_response", None)
        for p in parts
    )
    if has_tool_part:
        return False

    return role in ("user", "model") and any(getattr(p, "text", None) for p in parts)


def _is_human_user_message(content: types.Content) -> bool:
    return _is_plain_text_turn(content) and getattr(content, "role", None) == "user"


def build_chat_only_window(history: list, max_pairs: int = 4) -> list:
    """Ambil maksimal max_pairs pasang chat (4 in + 4 out = 8 item tanpa tool)."""
    if max_pairs <= 0 or not history:
        return []

    chat_items = [item for item in history if _is_plain_text_turn(item)]
    max_items = max_pairs * 2
    window = chat_items[-max_items:]

    while window and getattr(window[0], "role", None) != "user":
        window.pop(0)

    return window


def build_active_request_contents(history: list, max_pairs: int = 4) -> list:
    """Gabungkan riwayat chat bersih (maks max_pairs pasang) dengan turn yang sedang berjalan."""
    if not history:
        return []

    last_user_idx = max(
        (i for i, item in enumerate(history) if _is_human_user_message(item)),
        default=0,
    )

    past_history = history[:last_user_idx]
    active_turn = history[last_user_idx:]

    prior_pairs = max(0, max_pairs - 1)
    prior_chat = build_chat_only_window(past_history, max_pairs=prior_pairs)

    return prior_chat + active_turn


def estimate_context_chars(contents: list) -> int:
    total = 0
    for item in contents:
        for part in getattr(item, "parts", None) or []:
            if getattr(part, "text", None):
                total += len(part.text)
            elif getattr(part, "function_call", None):
                total += len(str(part.function_call.args or ""))
            elif getattr(part, "function_response", None):
                total += len(str(part.function_response.response or ""))
    return total


def compose_system_instruction(
    base_instruction: str,
    agents_instruction: str = "",
    session_summary: str = "",
) -> str:
    """Gabungkan core prompt, prioritas AGENTS.md, dan rolling summary sesi aktif."""
    blocks: list[str] = []
    if base_instruction.strip():
        blocks.append(base_instruction.strip())
    if agents_instruction.strip():
        blocks.append(
            "=== WORKSPACE & SOUL INSTRUCTIONS ===\n" + agents_instruction.strip()
        )
    if session_summary.strip():
        blocks.append(
            "=== RINGKASAN MEMORI SESI (PAIR TERLAMA) ===\n" + session_summary.strip()
        )
    return "\n\n".join(blocks)


def restore_history_from_session(
    store: SessionStore,
    session_id: str,
    max_pairs: int = 4,
    include_all: bool = False,
) -> tuple[list[types.Content], str, list[dict]]:
    """
    Bangun ulang `history` (types.Content) dari file .jsonl milik sesi.
    Default hanya muat `max_pairs` pasang terakhir biar ctx ringan; `include_all=True` untuk dump penuh.
    """
    session = store.get_session(session_id) or {}
    summary = str(session.get("summary") or "").strip()
    pairs = store.read_all_pairs(session_id)
    selected = pairs if include_all else pairs[-max(1, max_pairs) :]

    restored: list[types.Content] = []
    for pair in selected:
        user_txt = str(pair.get("user") or "").strip()
        model_txt = str(pair.get("model") or "").strip()
        atts = pair.get("attachments") or []
        if atts:
            user_txt = f"{user_txt}\n[Lampiran sebelumnya: {', '.join(str(a) for a in atts)}]".strip()
        if user_txt:
            restored.append(
                types.Content(role="user", parts=[types.Part.from_text(text=user_txt)])
            )
        if model_txt:
            restored.append(
                types.Content(role="model", parts=[types.Part.from_text(text=model_txt)])
            )

    return restored, summary, selected


def _default_summarize_text(
    client: genai.Client,
    model: str,
    prompt: str,
) -> str:
    """Ringkas overflow pairs tanpa tool calling."""
    res = generate_step(
        client=client,
        model=model,
        contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
        system_instruction=(
            "Kamu adalah compressor memori sesi CLI. Buat ringkasan singkat, padat, "
            "maksimal 10-12 baris (keputusan teknis, path/file, bug & solusi, tugas tersisa). "
            "Jangan menyalin log mentah panjang."
        ),
        tool=None,
    )
    return (getattr(res, "text", None) or "").strip()


def compact_session_overflow(
    store: SessionStore,
    session_id: str,
    max_chat_pairs: int,
    summarize_fn: SummarizeFn,
    force_all: bool = False,
) -> tuple[bool, str]:
    """
    Ringkas pair yang keluar dari jendela aktif (atau semua pair jika force_all=True)
    ke dalam `summary` di sessions.db + event di .jsonl.
    """
    session = store.get_session(session_id)
    if not session:
        return False, ""

    all_pairs = store.read_all_pairs(session_id)
    if not all_pairs:
        return False, str(session.get("summary") or "")

    already = int(session.get("summarized_count") or 0)
    target_end = len(all_pairs) if force_all else max(0, len(all_pairs) - max(1, max_chat_pairs))

    if target_end <= already:
        return False, str(session.get("summary") or "")

    delta = all_pairs[already:target_end]
    old_summary = str(session.get("summary") or "").strip()

    transcript = "\n\n".join(
        f"[Pair {i}]"
        + (
            f" [lampiran: {', '.join(str(a) for a in (p.get('attachments') or []))}]"
            if p.get("attachments")
            else ""
        )
        + f"\nUser: {str(p.get('user') or '').strip()}\nAssistant: {str(p.get('model') or '').strip()}"
        for i, p in enumerate(delta, start=already + 1)
    )

    prompt = (
        f"Ringkasan sebelumnya:\n{old_summary or '(belum ada)'}\n\n"
        f"Percakapan baru yang perlu dipadatkan:\n{transcript}"
    )

    new_summary = summarize_fn(prompt).strip()
    if not new_summary:
        return False, old_summary

    store.update_summary(session_id, new_summary, target_end)
    store.append_summary_event(session_id, new_summary, target_end)
    return True, new_summary


def _guess_image_mime_type(path: Path) -> str:
    mime_type, _ = mimetypes.guess_type(path.name)
    if mime_type and mime_type.startswith("image/"):
        return mime_type
    ext = path.suffix.lower()
    if ext in (".jpg", ".jpeg", ".jpe", ".jfif"):
        return "image/jpeg"
    return f"image/{ext.lstrip('.')}"


def _iter_image_files_recursive(root: Path) -> list[Path]:
    if not root.exists() or not root.is_dir():
        return []
    results: list[Path] = []
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
            results.append(p.resolve())
    return results


def _find_exact_image(raw_target: str, work_dir: Path) -> Path | None:
    expanded = Path(raw_target).expanduser()
    if expanded.suffix.lower() not in IMAGE_EXTS:
        return None

    direct_candidates = (
        [expanded] if expanded.is_absolute() else [work_dir / expanded, expanded]
    )
    for cand in direct_candidates:
        if cand.is_file() and cand.suffix.lower() in IMAGE_EXTS:
            return cand.resolve()

    target_name = expanded.name.lower()
    search_roots = [
        work_dir,
        Path.home() / "Pictures",
        Path.home() / "Downloads",
        Path.home() / "Desktop",
    ]
    for root in search_roots:
        for img_path in _iter_image_files_recursive(root):
            if img_path.name.lower() == target_name:
                return img_path

    return None


def _find_similar_images(query_stem: str, work_dir: Path) -> list[Path]:
    q = query_stem.strip().lower()
    if not q:
        return []

    search_roots = [
        work_dir,
        Path.home() / "Pictures",
        Path.home() / "Downloads",
        Path.home() / "Desktop",
    ]

    exact_stem_matches: list[Path] = []
    partial_stem_matches: list[Path] = []
    seen: set[Path] = set()

    for root in search_roots:
        for img_path in _iter_image_files_recursive(root):
            if img_path in seen:
                continue
            seen.add(img_path)
            stem = img_path.stem.lower()
            if stem == q:
                exact_stem_matches.append(img_path)
            elif q in stem:
                partial_stem_matches.append(img_path)

        if root == work_dir and (exact_stem_matches or partial_stem_matches):
            break

    return exact_stem_matches or partial_stem_matches


def _resolve_and_attach_path(
    resolved_input: Path,
    image_parts: list[types.Part],
    seen_paths: set[Path],
    attached_labels: list[str],
    errors: list[str],
    matched_via_search: bool = False,
) -> None:
    try:
        resolved = resolved_input.expanduser().resolve()
    except Exception as exc:
        errors.append(f"Path gambar tidak valid '{resolved_input}': {exc}")
        return

    if not resolved.is_file() or resolved.suffix.lower() not in IMAGE_EXTS:
        errors.append(f"File gambar tidak valid: {resolved}")
        return

    size_bytes = resolved.stat().st_size
    if size_bytes > MAX_IMAGE_BYTES:
        size_mb = size_bytes / (1024 * 1024)
        errors.append(
            f"Gambar '{resolved.name}' dilewati karena ukurannya {size_mb:.2f} MB (batas maksimal 8 MB)."
        )
        return

    if resolved in seen_paths:
        return

    mime_type = _guess_image_mime_type(resolved)
    image_parts.append(
        types.Part.from_bytes(
            data=resolved.read_bytes(),
            mime_type=mime_type,
        )
    )
    seen_paths.add(resolved)
    attached_labels.append(resolved.name)

    via_label = f" (ditemukan: {resolved.name})" if matched_via_search else ""
    print(
        ACTIVE_THEME.colorize(
            f"  [step 0] attach_image: {resolved.name} ({mime_type}){via_label}",
            ACTIVE_THEME.image,
        ),
        flush=True,
    )


def _extract_and_attach_images(
    prompt: str,
    work_dir: Path,
    initial_paths: list[Path] | None = None,
) -> tuple[str, list[types.Part], list[str], list[str]]:
    image_parts: list[types.Part] = []
    seen_paths: set[Path] = set()
    attached_labels: list[str] = []
    errors: list[str] = []

    for extra_path in initial_paths or []:
        _resolve_and_attach_path(
            extra_path,
            image_parts,
            seen_paths,
            attached_labels,
            errors,
            matched_via_search=False,
        )

    def _handle_token(match: re.Match) -> str:
        raw_target = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        if not raw_target:
            return ""

        has_image_ext = Path(raw_target).suffix.lower() in IMAGE_EXTS

        if has_image_ext:
            exact = _find_exact_image(raw_target, work_dir)
            if not exact:
                errors.append(f"File gambar tidak ditemukan: {raw_target}")
                return ""
            _resolve_and_attach_path(
                exact, image_parts, seen_paths, attached_labels, errors, matched_via_search=False
            )
            return ""

        matches = _find_similar_images(raw_target, work_dir)
        if not matches:
            errors.append(f"Tidak ada file gambar yang cocok dengan '&{raw_target}'.")
            return ""

        if len(matches) == 1:
            _resolve_and_attach_path(
                matches[0], image_parts, seen_paths, attached_labels, errors, matched_via_search=True
            )
            return ""

        names = ", ".join(m.name for m in matches[:5])
        errors.append(
            f"Ditemukan beberapa file mirip '&{raw_target}': {names}. Sebutkan nama lengkapnya (misal &{matches[0].name})."
        )
        return ""

    cleaned_prompt = re.sub(
        r"\s{2,}", " ", AND_TOKEN_PATTERN.sub(_handle_token, prompt)
    ).strip()

    for err in errors:
        print(
            ACTIVE_THEME.colorize(f"  [!] {err}", ACTIVE_THEME.step),
            flush=True,
        )

    return cleaned_prompt, image_parts, attached_labels, errors


def _resolve_and_attach_doc(
    doc_input: Path,
    doc_blocks: list[str],
    seen_docs: set[Path],
    attached_labels: list[str],
    errors: list[str],
    matched_via_search: bool = False,
) -> None:
    try:
        resolved = doc_input.expanduser().resolve()
    except Exception as exc:
        errors.append(f"Path dokumen tidak valid '{doc_input}': {exc}")
        return

    if not resolved.is_file() or resolved.suffix.lower() not in DOC_EXTS:
        errors.append(f"File dokumen tidak valid atau format tidak didukung: {resolved}")
        return

    size_bytes = resolved.stat().st_size
    if size_bytes > MAX_DOC_BYTES:
        size_mb = size_bytes / (1024 * 1024)
        errors.append(
            f"Dokumen '{resolved.name}' dilewati karena ukurannya {size_mb:.2f} MB (batas maksimal 15 MB)."
        )
        return

    if resolved in seen_docs:
        return

    try:
        payload = extract_document_payload(resolved)
    except Exception as exc:
        errors.append(f"Gagal membaca dokumen '{resolved.name}': {exc}")
        return

    doc_blocks.append(payload)
    seen_docs.add(resolved)
    attached_labels.append(resolved.name)

    via_label = f" (ditemukan: {resolved.name})" if matched_via_search else ""
    print(
        ACTIVE_THEME.colorize(
            f"  [step 0] attach_doc: {resolved.name}{via_label}",
            ACTIVE_THEME.image,
        ),
        flush=True,
    )


def _extract_and_attach_docs(
    prompt: str,
    work_dir: Path,
    initial_doc_paths: list[Path] | None = None,
) -> tuple[str, list[str], list[str], list[str]]:
    doc_blocks: list[str] = []
    seen_docs: set[Path] = set()
    attached_labels: list[str] = []
    errors: list[str] = []

    for extra_doc in initial_doc_paths or []:
        _resolve_and_attach_doc(
            extra_doc,
            doc_blocks,
            seen_docs,
            attached_labels,
            errors,
            matched_via_search=False,
        )

    def _handle_caret_token(match: re.Match) -> str:
        raw_target = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        if not raw_target:
            return ""

        has_doc_ext = Path(raw_target).suffix.lower() in DOC_EXTS

        if has_doc_ext:
            exact = find_exact_document(raw_target, work_dir)
            if not exact:
                errors.append(f"File dokumen tidak ditemukan: {raw_target}")
                return ""
            _resolve_and_attach_doc(
                exact, doc_blocks, seen_docs, attached_labels, errors, matched_via_search=False
            )
            return ""

        matches = find_similar_documents(raw_target, work_dir)
        if not matches:
            errors.append(f"Tidak ada file dokumen yang cocok dengan '^{raw_target}'.")
            return ""

        if len(matches) == 1:
            _resolve_and_attach_doc(
                matches[0], doc_blocks, seen_docs, attached_labels, errors, matched_via_search=True
            )
            return ""

        names = ", ".join(m.name for m in matches[:5])
        errors.append(
            f"Ditemukan beberapa dokumen mirip '^{raw_target}': {names}. Sebutkan nama lengkapnya (misal ^{matches[0].name})."
        )
        return ""

    cleaned_prompt = re.sub(
        r"\s{2,}", " ", CARET_TOKEN_PATTERN.sub(_handle_caret_token, prompt)
    ).strip()

    for err in errors:
        print(
            ACTIVE_THEME.colorize(f"  [!] {err}", ACTIVE_THEME.step),
            flush=True,
        )

    return cleaned_prompt, doc_blocks, attached_labels, errors


def _extract_model_content(response) -> types.Content | None:
    if not getattr(response, "candidates", None):
        return None
    candidate = response.candidates[0]
    if candidate.content and candidate.content.parts:
        return types.Content(role="model", parts=list(candidate.content.parts))
    return None


def _confirm_risky_command(command: str) -> bool:
    print("\n[PERINGATAN] Perintah berisiko terdeteksi:")
    print(f"  {command}")
    ans = input("Izinkan eksekusi perintah ini? (y/N): ").strip().lower()
    return ans in ("y", "yes")


def run_agent_turn(
    client: genai.Client,
    model: str,
    history: list,
    user_prompt: str,
    work_dir: Path,
    system_instruction: str,
    max_steps: int = 10,
    max_chat_pairs: int = 4,
    extra_image_paths: list[Path] | None = None,
    extra_doc_paths: list[Path] | None = None,
    session_store: SessionStore | None = None,
    session_id: str | None = None,
    agents_instruction: str = "",
    session_summary: str = "",
    auto_compact: bool = True,
    summary_model: str | None = None,
    on_session_created: Callable[[str], None] | None = None,
) -> str:
    if history and getattr(history[-1], "role", None) == "model":
        history.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text="Lanjutkan.")],
            )
        )

    cleaned_after_img, attached_parts, img_labels, image_errors = _extract_and_attach_images(
        user_prompt,
        work_dir,
        initial_paths=extra_image_paths,
    )
    cleaned_prompt, doc_blocks, doc_labels, doc_errors = _extract_and_attach_docs(
        cleaned_after_img,
        work_dir,
        initial_doc_paths=extra_doc_paths,
    )

    all_errors = image_errors + doc_errors
    if all_errors and not attached_parts and not doc_blocks:
        return "\n".join(f"[!] {err}" for err in all_errors)

    if cleaned_prompt:
        base_text = cleaned_prompt
    elif doc_blocks and attached_parts:
        base_text = "Tolong rangkum dokumen dan analisis gambar yang dilampirkan."
    elif doc_blocks:
        base_text = "Tolong rangkum dan jelaskan isi dokumen yang dilampirkan."
    elif attached_parts:
        base_text = "Tolong analisis gambar yang dilampirkan."
    else:
        base_text = user_prompt

    if doc_blocks:
        final_text_prompt = f"{base_text}\n\n" + "\n\n".join(doc_blocks)
    else:
        final_text_prompt = base_text

    user_parts: list[types.Part] = [types.Part.from_text(text=final_text_prompt)]
    user_parts.extend(attached_parts)

    history.append(
        types.Content(
            role="user",
            parts=user_parts,
        )
    )

    # Siapkan sesi aktif jika SessionStore dipakai
    active_session_id = session_id
    active_summary = session_summary
    if session_store is not None:
        if not active_session_id:
            created = session_store.create_session(
                work_dir=str(work_dir),
                model=model,
                title="Sesi baru",
            )
            active_session_id = str(created["id"])
            if on_session_created:
                on_session_created(active_session_id)
        else:
            sess_row = session_store.get_session(active_session_id)
            if sess_row and not active_summary:
                active_summary = str(sess_row.get("summary") or "").strip()

    effective_system_instruction = compose_system_instruction(
        base_instruction=system_instruction,
        agents_instruction=agents_instruction,
        session_summary=active_summary,
    )

    agent_tools = get_agent_tools()
    last_call_signature = None
    repeat_count = 0
    final_reply = ""

    for step in range(1, max_steps + 1):
        contents_to_send = build_active_request_contents(
            history, max_pairs=max_chat_pairs
        )

        response = generate_step(
            client=client,
            model=model,
            contents=contents_to_send,
            system_instruction=effective_system_instruction,
            tool=agent_tools,
        )

        model_content = _extract_model_content(response)
        if model_content:
            history.append(model_content)

        function_calls = getattr(response, "function_calls", None) or []
        if not function_calls:
            final_text = (getattr(response, "text", None) or "").strip()
            finish_reason = None
            if getattr(response, "candidates", None):
                finish_reason = getattr(response.candidates[0], "finish_reason", None)
            if not final_text and finish_reason:
                final_reply = f"(Selesai tanpa teks, finish_reason={finish_reason})"
            else:
                final_reply = final_text or "(Tugas selesai tanpa pesan teks.)"
            break

        response_parts: list[types.Part] = []

        for fc in function_calls:
            fn_name = fc.name
            fn_args = dict(fc.args or {})
            sig = f"{fn_name}:{json.dumps(fn_args, sort_keys=True, default=str)}"

            if sig == last_call_signature:
                repeat_count += 1
            else:
                last_call_signature = sig
                repeat_count = 1

            if repeat_count >= 3:
                final_reply = (
                    f"[Dihentikan] Model mengulang tool `{fn_name}` dengan argumen yang sama "
                    f"{repeat_count} kali berturut-turut."
                )
                break

            if fn_name == "run_shell":
                cmd = str(fn_args.get("command", "")).strip()
                timeout = int(fn_args.get("timeout", 30))

                if not cmd:
                    print(
                        ACTIVE_THEME.colorize(
                            f"  [step {step}] run_shell dengan command kosong",
                            ACTIVE_THEME.step,
                        ),
                        flush=True,
                    )
                    result = {"exit_code": -1, "stdout": "", "stderr": "Command kosong."}
                elif is_risky_command(cmd) and not _confirm_risky_command(cmd):
                    result = {
                        "exit_code": -1,
                        "stdout": "",
                        "stderr": "Dibatalkan oleh user.",
                    }
                else:
                    print(
                        ACTIVE_THEME.colorize(
                            f"  [step {step}] run_shell: {cmd}",
                            ACTIVE_THEME.step,
                        ),
                        flush=True,
                    )
                    result = run_shell(command=cmd, cwd=work_dir, timeout=timeout)
            elif fn_name == "inspect_url":
                target_url = str(fn_args.get("url", "")).strip()
                max_chars = int(fn_args.get("max_chars", 8000))
                print(
                    ACTIVE_THEME.colorize(
                        f"  [step {step}] inspect_url: {target_url}",
                        ACTIVE_THEME.step,
                    ),
                    flush=True,
                )
                result = {"content": inspect_url(url=target_url, max_chars=max_chars)}
            elif fn_name == "review_site_pages":
                start_url = str(fn_args.get("start_url", "")).strip()
                max_pages = int(fn_args.get("max_pages", 5))
                max_chars_per_page = int(fn_args.get("max_chars_per_page", 4500))
                print(
                    ACTIVE_THEME.colorize(
                        f"  [step {step}] review_site_pages: {start_url} (max_pages={max_pages})",
                        ACTIVE_THEME.step,
                    ),
                    flush=True,
                )
                result = {
                    "pages": review_site_pages(
                        start_url=start_url,
                        max_pages=max_pages,
                        max_chars_per_page=max_chars_per_page,
                    )
                }
            else:
                print(
                    ACTIVE_THEME.colorize(
                        f"  [step {step}] tool tidak dikenali: {fn_name}",
                        ACTIVE_THEME.step,
                    ),
                    flush=True,
                )
                result = {
                    "exit_code": -1,
                    "stdout": "",
                    "stderr": f"Tool `{fn_name}` tidak dikenali.",
                }

            response_parts.append(
                types.Part.from_function_response(
                    name=fn_name,
                    response={"result": result},
                )
            )

        if final_reply:
            break

        history.append(types.Content(role="user", parts=response_parts))
    else:
        final_reply = f"[Batas langkah tercapai] Tugas belum selesai setelah {max_steps} langkah."

    # Simpan pair ke .jsonl + update indeks SQLite + auto-compact overflow
    if session_store is not None and active_session_id:
        attachments_meta = [f"img:{n}" for n in img_labels] + [f"doc:{n}" for n in doc_labels]
        session_store.append_pair(
            session_id=active_session_id,
            user_text=cleaned_prompt or user_prompt,
            model_text=final_reply,
            attachments=attachments_meta,
        )
        if auto_compact:
            comp_model = summary_model or model
            compacted, new_sum = compact_session_overflow(
                store=session_store,
                session_id=active_session_id,
                max_chat_pairs=max_chat_pairs,
                summarize_fn=lambda p: _default_summarize_text(client, comp_model, p),
                force_all=False,
            )
            if compacted:
                print(
                    ACTIVE_THEME.colorize(
                        "  [memory] Rolling summary sesi diperbarui.",
                        ACTIVE_THEME.step,
                    ),
                    flush=True,
                )
            _ = new_sum

    return final_reply


def format_token_badge(tokens: int) -> str:
    if tokens >= 1000:
        val = tokens / 1000
        text = f"{val:.1f}K".rstrip("0").rstrip(".") if val < 10 else f"{round(val)}K"
        return f"[{text}]"
    return f"[{tokens}]"


def count_active_tokens(
    client: genai.Client,
    model: str,
    contents: list[types.Content],
    system_instruction: str | None = None,
) -> int | None:
    if not contents:
        return 0
    try:
        res = client.models.count_tokens(
            model=model,
            contents=contents,
        )
        return int(getattr(res, "total_tokens", 0) or 0)
    except Exception:
        return None