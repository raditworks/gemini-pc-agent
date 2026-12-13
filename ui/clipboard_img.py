import os
import shutil
import tempfile
import uuid
from pathlib import Path
from PIL import Image, ImageGrab

try:
    import win32clipboard
except ImportError:
    win32clipboard = None

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".jpe", ".jfif", ".webp", ".gif"}
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MB


def _temp_clip_dir() -> Path:
    return Path(tempfile.gettempdir()) / "gemini_pc_agent_clip"


def cleanup_temp_clipboard_images(paths: list[Path] | None = None) -> None:
    """Hapus file gambar sementara hasil bitmap atau screenshot clipboard."""
    clip_root = _temp_clip_dir().resolve()
    targets = list(paths or [])

    if targets:
        for p in targets:
            try:
                rp = p.resolve()
                if clip_root in rp.parents and rp.is_file():
                    rp.unlink(missing_ok=True)
            except Exception:
                pass
    elif clip_root.exists() and clip_root.is_dir():
        try:
            shutil.rmtree(clip_root, ignore_errors=True)
        except Exception:
            pass


def read_clipboard_images() -> tuple[list[Path], list[str], list[Path]]:
    """
    Baca file gambar atau bitmap dari clipboard.
    Mengembalikan: (valid_paths, warnings, temp_paths_created)
    """
    valid_paths: list[Path] = []
    warnings: list[str] = []
    temp_created: list[Path] = []
    seen: set[Path] = set()

    def _check_and_add(raw_path: Path, is_temp: bool = False) -> None:
        try:
            resolved = raw_path.expanduser().resolve()
        except Exception:
            return

        if not resolved.is_file() or resolved.suffix.lower() not in IMAGE_EXTS:
            return

        size_bytes = resolved.stat().st_size
        if size_bytes > MAX_IMAGE_BYTES:
            size_mb = size_bytes / (1024 * 1024)
            warnings.append(
                f"Gambar '{resolved.name}' melebihi batas 8 MB ({size_mb:.2f} MB)."
            )
            if is_temp:
                cleanup_temp_clipboard_images([resolved])
            return

        if resolved not in seen:
            seen.add(resolved)
            valid_paths.append(resolved)
            if is_temp:
                temp_created.append(resolved)

    # 1. Cek file gambar yang di-copy dari File Explorer (Windows CF_HDROP)
    if os.name == "nt" and win32clipboard is not None:
        opened = False
        try:
            win32clipboard.OpenClipboard()
            opened = True
            if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_HDROP):
                raw_files = win32clipboard.GetClipboardData(win32clipboard.CF_HDROP) or ()
                for item in raw_files:
                    _check_and_add(Path(item), is_temp=False)
        except Exception as exc:
            warnings.append(f"Gagal membaca file clipboard: {exc}")
        finally:
            if opened:
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass

    if valid_paths or warnings:
        return valid_paths, warnings, temp_created

    # 2. Fallback: cek bitmap / screenshot / copy image di clipboard
    try:
        grabbed = ImageGrab.grabclipboard()
    except Exception as exc:
        warnings.append(f"Gagal membaca gambar clipboard: {exc}")
        return valid_paths, warnings, temp_created

    if isinstance(grabbed, list):
        for item in grabbed:
            _check_and_add(Path(item), is_temp=False)
    elif isinstance(grabbed, Image.Image):
        clip_dir = _temp_clip_dir()
        clip_dir.mkdir(parents=True, exist_ok=True)
        out_file = clip_dir / f"paste_{uuid.uuid4().hex[:8]}.png"
        grabbed.save(out_file, format="PNG")
        _check_and_add(out_file, is_temp=True)

    return valid_paths, warnings, temp_created