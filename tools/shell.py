import subprocess
from pathlib import Path
from config import MAX_TOOL_OUTPUT_CHARS

DANGEROUS_PATTERNS = (
    "remove-item",
    "rm ",
    "rmdir",
    "del ",
    "format-volume",
    "clear-disk",
    "stop-computer",
    "restart-computer",
    "reg delete",
    "reg add",
    "set-executionpolicy",
)


def is_risky_command(command: str) -> bool:
    lowered = command.lower()
    return any(pattern in lowered for pattern in DANGEROUS_PATTERNS)


def _truncate_output(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"...[dipotong {len(text) - limit} karakter]...\n" + text[-limit:]


def run_shell(command: str, cwd: str | Path, timeout: int = 30) -> dict:
    work_path = Path(cwd).resolve()
    if not work_path.exists():
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": f"Working directory tidak ditemukan: {work_path}",
        }

    utf8_command = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$OutputEncoding = [System.Text.Encoding]::UTF8; "
        f"{command}"
    )

    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", utf8_command],
            cwd=str(work_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        return {
            "exit_code": proc.returncode,
            "stdout": _truncate_output(stdout, MAX_TOOL_OUTPUT_CHARS),
            "stderr": _truncate_output(stderr, MAX_TOOL_OUTPUT_CHARS),
        }
    except subprocess.TimeoutExpired:
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": f"Perintah timeout setelah {timeout} detik.",
        }
    except Exception as exc:
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": str(exc),
        }