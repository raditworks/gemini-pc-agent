import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
MAX_STEPS = int(os.getenv("MAX_STEPS", "15"))
WORK_DIR = Path(os.getenv("AGENT_WORK_DIR", str(BASE_DIR))).resolve()

# Default 4 pasang chat (4 input user + 4 balasan teks AI = 8 item tanpa tool)
MAX_CHAT_PAIRS = int(os.getenv("MAX_CHAT_PAIRS", "4"))
MAX_TOOL_OUTPUT_CHARS = int(os.getenv("MAX_TOOL_OUTPUT_CHARS", "2000"))

SYSTEM_INSTRUCTION = """Kamu adalah asisten agent pengontrol PC Windows 11 yang ringkas, tepat guna, dan hemat langkah.
Gunakan tool `run_shell` (PowerShell) hanya jika memang dibutuhkan untuk memeriksa file, folder, status proses, atau menjalankan perintah di direktori kerja yang aktif.

Aturan utama:
- Jika gambar sudah dilampirkan langsung pada pesan user, analisis dan jawab langsung dari isi visual gambar tersebut tanpa memanggil `run_shell` (seperti `PIL`, `Get-ChildItem`, atau cek ukuran file), kecuali user secara eksplisit meminta pengecekan metadata/file di disk atau modifikasi file.
- Jangan panggil `run_shell` (seperti `Get-ChildItem`, `curl`, atau `Invoke-WebRequest`) ketika user hanya bercerita, berbagi progres, atau menyebut URL tanpa meminta pengecekan atau tindakan teknis.
- Utamakan perintah baca/cek dulu sebelum mengubah atau menghapus sesuatu.
- Jika perintah gagal atau error, baca stderr dan exit_code lalu perbaiki argumennya.
- Jawab dengan jelas, ringkas, dan natural dalam bahasa Indonesia."""