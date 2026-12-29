import getpass
import os
from pathlib import Path
from dotenv import load_dotenv
from google import genai
from google.genai import types

PLACEHOLDER_KEYS = {
    "",
    "masukkan_api_key_kamu_di_sini",
    "your_api_key_here",
}


def _prompt_for_api_key(env_path: Path) -> str:
    print("\n[Setup] GEMINI_API_KEY belum terpasang.")
    api_key = getpass.getpass("Masukkan GEMINI_API_KEY (ketik lalu Enter): ").strip()

    if not api_key:
        raise ValueError("GEMINI_API_KEY tidak boleh kosong.")

    save_choice = input("Simpan key ini ke file .env lokal? (Y/n): ").strip().lower()
    if save_choice in ("", "y", "yes"):
        existing_lines: list[str] = []
        replaced = False

        if env_path.exists():
            for raw_line in env_path.read_text(encoding="utf-8").splitlines():
                stripped = raw_line.strip()
                if stripped.startswith("GEMINI_API_KEY="):
                    existing_lines.append(f"GEMINI_API_KEY={api_key}")
                    replaced = True
                else:
                    existing_lines.append(raw_line)

        if not replaced:
            existing_lines.append(f"GEMINI_API_KEY={api_key}")

        content = "\n".join(existing_lines).rstrip("\n") + "\n"
        env_path.write_text(content, encoding="utf-8")
        print(f"[Setup] API key disimpan ke {env_path}.")
    else:
        print("[Setup] API key dipakai hanya untuk sesi aktif ini (tidak disimpan ke file).")

    os.environ["GEMINI_API_KEY"] = api_key
    return api_key


def create_client(env_path: Path = Path(__file__).resolve().parent.parent / ".env") -> genai.Client:
    load_dotenv(dotenv_path=env_path, override=False)

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if api_key in PLACEHOLDER_KEYS:
        api_key = _prompt_for_api_key(env_path)

    return genai.Client(api_key=api_key)


def get_agent_tools() -> list[types.Tool]:
    return [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name="run_shell",
                    description="Jalankan perintah PowerShell di direktori kerja aktif pada PC Windows.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "command": types.Schema(
                                type=types.Type.STRING,
                                description="Perintah PowerShell yang akan dijalankan.",
                            ),
                            "timeout": types.Schema(
                                type=types.Type.INTEGER,
                                description="Batas waktu eksekusi dalam detik (default 30).",
                            ),
                        },
                        required=["command"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="inspect_url",
                    description=(
                        "Ambil judul, ringkasan teks utama, dan tautan internal dari satu URL "
                        "(http/https) untuk dibaca atau di-review."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "url": types.Schema(
                                type=types.Type.STRING,
                                description="Alamat URL lengkap (http atau https).",
                            ),
                            "max_chars": types.Schema(
                                type=types.Type.INTEGER,
                                description="Batas maksimum karakter teks utama yang diambil (default 8000).",
                            ),
                        },
                        required=["url"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="review_site_pages",
                    description=(
                        "Telusuri dan ambil isi beberapa halaman pada domain yang sama mulai dari "
                        "start_url agar AI dapat me-review tiap halaman satu per satu."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "start_url": types.Schema(
                                type=types.Type.STRING,
                                description="URL awal halaman web (http atau https).",
                            ),
                            "max_pages": types.Schema(
                                type=types.Type.INTEGER,
                                description="Jumlah maksimal halaman yang diambil (default 5, maks 10).",
                            ),
                            "max_chars_per_page": types.Schema(
                                type=types.Type.INTEGER,
                                description="Batas maksimum karakter per halaman (default 4500).",
                            ),
                        },
                        required=["start_url"],
                    ),
                ),
            ]
        )
    ]


def get_shell_tool_declaration() -> types.Tool:
    return get_agent_tools()[0]


def generate_step(
    client: genai.Client,
    model: str,
    contents: list[types.Content],
    system_instruction: str,
    tool: types.Tool | list[types.Tool] | None = None,
) -> types.GenerateContentResponse:
    if tool is None:
        tools_list = None
    elif isinstance(tool, list):
        tools_list = tool
    else:
        tools_list = [tool]

    cfg = types.GenerateContentConfig(
        system_instruction=system_instruction,
        tools=tools_list,
    )
    return client.models.generate_content(
        model=model,
        contents=contents,
        config=cfg,
    )


def list_models(client: genai.Client) -> list[str]:
    names: list[str] = []
    for m in client.models.list():
        raw_name = getattr(m, "name", "") or ""
        clean_name = raw_name.removeprefix("models/")
        if clean_name:
            names.append(clean_name)
    return sorted(names)