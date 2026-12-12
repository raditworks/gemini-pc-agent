# PC-AGENT

CLI agent berbasis Gemini untuk Windows yang mendukung eksekusi perintah PowerShell, analisis gambar (*vision*), pembatasan langkah (`MAX_STEPS`), pengaturan jendela konteks (`MAX_CHAT_PAIRS`), indikator token aktif di *prompt*, serta *setup* API key interaktif saat pertama kali dijalankan.

## Struktur Proyek

```text
pc-agent/
├── .venv/                # Virtual environment Python
├── .env                  # Konfigurasi lokal (diabaikan oleh Git)
├── .env.example          # Template variabel lingkungan
├── .gitignore            # Daftar file/folder yang diabaikan Git
├── requirements.txt      # Dependensi Python (google-genai, python-dotenv)
├── config.py             # Pemuatan konfigurasi dan direktori kerja
├── main.py               # Entry point CLI dan handler perintah slash
├── agent/
│   ├── __init__.py
│   ├── client.py         # Inisialisasi client Gemini, setup API key, dan tool calling
│   └── loop.py           # Agent loop, lampiran gambar, deteksi loop macet, dan token badge
├── tools/
│   ├── __init__.py
│   └── shell.py          # Eksekusi PowerShell via subprocess dengan timeout & cek perintah berisiko
└── ui/
    ├── __init__.py
    └── colors.py         # Tema warna output CLI
```

## Instalasi & Menjalankan

1. **Buat & aktifkan virtual environment (Windows):**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

2. **Install dependensi:**
   ```powershell
   pip install -r requirements.txt
   ```

3. **Konfigurasi environment:**
   Salin `.env.example` menjadi `.env` (opsional), atau langsung jalankan `main.py`—jika `GEMINI_API_KEY` belum terpasang, program akan meminta input API key secara interaktif dan menawarkan penyimpanan ke `.env` lokal.
   ```powershell
   Copy-Item .env.example .env
   ```

4. **Jalankan agent:**
   ```powershell
   .\.venv\Scripts\python.exe main.py
   ```

## Variabel Lingkungan (`.env`)

* `GEMINI_API_KEY`: API key Gemini kamu.
* `GEMINI_MODEL`: Model default yang dipakai (contoh: `gemini-3.5-flash-lite`).
* `MAX_STEPS`: Batas maksimum iterasi *tool call* per *turn*.
* `MAX_CHAT_PAIRS`: Jumlah maksimal pasang riwayat *chat* yang disertakan ke konteks aktif.
* `MAX_TOOL_OUTPUT_CHARS`: Batas panjang karakter *output* perintah *shell*.
* `AGENT_WORK_DIR`: Direktori kerja awal agent.

## Perintah CLI

* `/model` — Ganti atau pilih model Gemini aktif.
* `/context` — Lihat informasi konteks aktif.
* `/status` — Lihat status konfigurasi dan sesi agent.
* `/cd` — Pindah direktori kerja aktif.
* `/clear` — Bersihkan riwayat percakapan.
* `/exit` — Keluar dari CLI.