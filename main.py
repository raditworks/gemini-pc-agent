from pathlib import Path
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
from ui.colors import ACTIVE_THEME, RESET, enable_windows_ansi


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
        print(f"Batas chat     : {max_chat_pairs} pasang ({max_chat_pairs} in + {max_chat_pairs} out = {max_chat_pairs * 2} item)")
        print(f"Chat tersimpan : {len(clean_window)} item bersih dari {len(history)} total item (~{est_chars} karakter)")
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

    print(f"Perintah tidak dikenal: {cmd} (tersedia: /model, /context, /status, /cd, /clear, /exit)")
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
    max_chat_pairs = config.MAX_CHAT_PAIRS
    history: list = []
    active_token_badge = _render_token_badge(0)

    print(f"pc-agent siap | model={current_model} | chat_window={max_chat_pairs} in+{max_chat_pairs} out | dir={work_dir}")
    print("Perintah: /model, /context, /status, /cd, /clear, /exit")

    while True:
        try:
            prompt_prefix = ACTIVE_THEME.colorize("> ", ACTIVE_THEME.user)
            user_color_start = ACTIVE_THEME.user if ACTIVE_THEME.enabled else ""
            raw_line = input(f"\n{active_token_badge} {prompt_prefix}{user_color_start}")
            if ACTIVE_THEME.enabled:
                print(RESET, end="")
            user_input = raw_line.strip()
        except (KeyboardInterrupt, EOFError):
            if ACTIVE_THEME.enabled:
                print(RESET, end="")
            print("\nKeluar.")
            break

        if not user_input:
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
            if not keep_going:
                break
            if cmd_name == "/clear":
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

        output = run_agent_turn(
            client=client,
            model=current_model,
            history=history,
            user_prompt=user_input,
            work_dir=work_dir,
            system_instruction=config.SYSTEM_INSTRUCTION,
            max_steps=config.MAX_STEPS,
            max_chat_pairs=max_chat_pairs,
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


if __name__ == "__main__":
    main()