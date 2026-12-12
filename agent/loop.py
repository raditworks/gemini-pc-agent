import json
import mimetypes
import re
from pathlib import Path
from google import genai
from google.genai import types
from agent.client import generate_step, get_shell_tool_declaration
from tools.shell import is_risky_command, run_shell
from ui.colors import ACTIVE_THEME

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
IMAGE_PATH_PATTERN = re.compile(
    r"""(?:["']([^"']+\.(?:png|jpe?g|webp|gif))["']|([^\s"']+\.(?:png|jpe?g|webp|gif)))""",
    re.IGNORECASE,
)
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MB
GENERIC_IMAGE_WORDS = re.compile(
    r"\b(gambar|foto|image|img|screenshot)\b", re.IGNORECASE
)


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

    # Sisakan ruang untuk 1 pasang turn aktif yang sedang berlangsung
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


def _guess_image_mime_type(path: Path) -> str:
    mime_type, _ = mimetypes.guess_type(path.name)
    if mime_type and mime_type.startswith("image/"):
        return mime_type
    ext = path.suffix.lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    return f"image/{ext.lstrip('.')}"


def _collect_image_parts(prompt: str, work_dir: Path) -> list[types.Part]:
    image_parts: list[types.Part] = []
    seen_paths: set[Path] = set()

    def _try_attach(candidate: Path) -> None:
        resolved = candidate.resolve()
        if resolved in seen_paths or not resolved.is_file():
            return
        if resolved.suffix.lower() not in IMAGE_EXTS:
            return
        if resolved.stat().st_size > MAX_IMAGE_BYTES:
            return

        mime_type = _guess_image_mime_type(resolved)
        image_parts.append(
            types.Part.from_bytes(
                data=resolved.read_bytes(),
                mime_type=mime_type,
            )
        )
        seen_paths.add(resolved)
        print(
            ACTIVE_THEME.colorize(
                f"  [step 0] attach_image: {resolved.name} ({mime_type})",
                ACTIVE_THEME.image,
            ),
            flush=True,
        )

    # 1. Path / nama file eksplisit di prompt
    for match in IMAGE_PATH_PATTERN.finditer(prompt):
        raw_path = (match.group(1) or match.group(2) or "").strip()
        if not raw_path:
            continue
        p = Path(raw_path).expanduser()
        _try_attach(p if p.is_absolute() else work_dir / p)

    # 2. Fallback bila prompt menyebut gambar/foto tanpa nama file eksplisit
    if not image_parts and GENERIC_IMAGE_WORDS.search(prompt):
        candidates = sorted(
            (
                f
                for f in work_dir.iterdir()
                if f.is_file() and f.suffix.lower() in IMAGE_EXTS
            ),
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            _try_attach(candidates[0])

    return image_parts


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
) -> str:
    if history and getattr(history[-1], "role", None) == "model":
        history.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text="Lanjutkan.")],
            )
        )

    user_parts: list[types.Part] = [types.Part.from_text(text=user_prompt)]
    user_parts.extend(_collect_image_parts(user_prompt, work_dir))

    history.append(
        types.Content(
            role="user",
            parts=user_parts,
        )
    )

    shell_tool = get_shell_tool_declaration()
    last_call_signature = None
    repeat_count = 0

    for step in range(1, max_steps + 1):
        contents_to_send = build_active_request_contents(
            history, max_pairs=max_chat_pairs
        )

        response = generate_step(
            client=client,
            model=model,
            contents=contents_to_send,
            system_instruction=system_instruction,
            tool=shell_tool,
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
                return f"(Selesai tanpa teks, finish_reason={finish_reason})"
            return final_text or "(Tugas selesai tanpa pesan teks.)"

        response_parts: list[types.Part] = []

        for fc in function_calls:
            fn_name = fc.name
            fn_args = dict(fc.args or {})
            sig = f"{fn_name}:{json.dumps(fn_args, sort_keys=True)}"

            if sig == last_call_signature:
                repeat_count += 1
            else:
                last_call_signature = sig
                repeat_count = 1

            if repeat_count >= 3:
                return (
                    f"[Dihentikan] Model mengulang tool `{fn_name}` dengan argumen yang sama "
                    f"{repeat_count} kali berturut-turut."
                )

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

        history.append(types.Content(role="user", parts=response_parts))

    return f"[Batas langkah tercapai] Tugas belum selesai setelah {max_steps} langkah."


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