from collections import deque
import ipaddress
import re
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
import requests

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

SKIP_EXTS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico",
    ".pdf", ".zip", ".rar", ".7z", ".tar", ".gz",
    ".mp4", ".mp3", ".avi", ".mkv", ".mov", ".wav",
    ".css", ".js", ".json", ".xml", ".woff", ".woff2", ".ttf",
}


def _is_blocked_host(hostname: str) -> bool:
    host = (hostname or "").strip().lower().strip(".")
    if not host:
        return True
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return True
    except ValueError:
        pass
    return False


def _validate_http_url(url: str) -> tuple[bool, str]:
    raw = (url or "").strip()
    if not raw:
        return False, "URL kosong."
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False, f"Skema URL tidak didukung: '{parsed.scheme}'. Gunakan http/https."
    if _is_blocked_host(parsed.hostname or ""):
        return False, f"Host URL diblokir demi keamanan: '{parsed.hostname}'."
    return True, raw


def _clean_text(soup: BeautifulSoup) -> str:
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "template"]):
        tag.decompose()

    main_node = soup.find("main") or soup.find("article") or soup.body or soup
    raw_text = main_node.get_text(separator="\n", strip=True)
    lines = [re.sub(r"\s+", " ", line).strip() for line in raw_text.splitlines()]
    lines = [line for line in lines if line]
    return "\n".join(lines)


def _extract_same_domain_links(soup: BeautifulSoup, base_url: str, limit: int = 15) -> list[str]:
    base_parsed = urlparse(base_url)
    base_host = (base_parsed.hostname or "").lower()
    seen: set[str] = set()
    links: list[str] = []

    for a in soup.find_all("a", href=True):
        href = (a["href"] or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue

        joined = urljoin(base_url, href)
        parsed = urlparse(joined)
        if parsed.scheme.lower() not in {"http", "https"}:
            continue
        if (parsed.hostname or "").lower() != base_host:
            continue

        ext = re.search(r"(\.[a-z0-9]+)$", parsed.path.lower())
        if ext and ext.group(1) in SKIP_EXTS:
            continue

        normalized = parsed._replace(fragment="").geturl()
        if normalized not in seen and normalized != base_url.split("#")[0]:
            seen.add(normalized)
            links.append(normalized)
            if len(links) >= limit:
                break

    return links


def inspect_url(url: str, max_chars: int = 8000, timeout: int = 12) -> str:
    """Ambil judul, ringkasan teks utama, dan tautan internal dari satu URL."""
    ok, msg = _validate_http_url(url)
    if not ok:
        return f"[Error] {msg}"

    try:
        resp = requests.get(msg, headers=DEFAULT_HEADERS, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        return f"[Error] Gagal mengambil URL '{msg}': {exc}"

    content_type = (resp.headers.get("Content-Type") or "").lower()
    if "html" not in content_type and "xml" not in content_type and "text" not in content_type:
        return f"[Info] Konten '{msg}' bertipe '{content_type or 'unknown'}' (bukan halaman teks/HTML)."

    if not resp.encoding:
        resp.encoding = resp.apparent_encoding or "utf-8"

    soup = BeautifulSoup(resp.text, "html.parser")
    title = soup.title.string.strip() if (soup.title and soup.title.string) else "(Tanpa Judul)"

    meta_desc = ""
    meta_tag = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    if meta_tag and meta_tag.get("content"):
        meta_desc = re.sub(r"\s+", " ", meta_tag["content"]).strip()

    body_text = _clean_text(soup)
    truncated = False
    if len(body_text) > max_chars:
        body_text = body_text[:max_chars].rstrip() + "\n...[terpotong]..."
        truncated = True

    same_domain_links = _extract_same_domain_links(soup, resp.url, limit=12)

    parts = [
        f"URL: {resp.url}",
        f"Judul: {title}",
    ]
    if meta_desc:
        parts.append(f"Deskripsi: {meta_desc}")
    parts.append(f"Terpotong: {'ya' if truncated else 'tidak'}")
    parts.append(f"\n--- KONTEN ---\n{body_text}")
    if same_domain_links:
        links_str = "\n".join(f"- {u}" for u in same_domain_links)
        parts.append(f"\n--- LINK TERKAIT (DOMAIN SAMA) ---\n{links_str}")

    return "\n".join(parts)


def review_site_pages(
    start_url: str,
    max_pages: int = 5,
    max_chars_per_page: int = 4500,
    timeout: int = 12,
) -> str:
    """Telusuri beberapa halaman di domain yang sama untuk di-review satu per satu."""
    ok, msg = _validate_http_url(start_url)
    if not ok:
        return f"[Error] {msg}"

    max_pages = max(1, min(int(max_pages), 10))
    queue: deque[str] = deque([msg.split("#")[0]])
    visited: set[str] = set()
    results: list[str] = []

    while queue and len(results) < max_pages:
        current_url = queue.popleft()
        if current_url in visited:
            continue
        visited.add(current_url)

        try:
            resp = requests.get(current_url, headers=DEFAULT_HEADERS, timeout=timeout)
            resp.raise_for_status()
        except requests.RequestException as exc:
            results.append(
                f"=== HALAMAN {len(results) + 1}: {current_url} ===\n[Error] {exc}"
            )
            continue

        final_url = resp.url.split("#")[0]
        if final_url in visited and final_url != current_url:
            continue
        visited.add(final_url)

        if not resp.encoding:
            resp.encoding = resp.apparent_encoding or "utf-8"

        soup = BeautifulSoup(resp.text, "html.parser")
        title = soup.title.string.strip() if (soup.title and soup.title.string) else "(Tanpa Judul)"
        text = _clean_text(soup)
        if len(text) > max_chars_per_page:
            text = text[:max_chars_per_page].rstrip() + "\n...[terpotong]..."

        for nxt in _extract_same_domain_links(soup, resp.url, limit=10):
            if nxt not in visited:
                queue.append(nxt)

        results.append(
            f"=== HALAMAN {len(results) + 1} ===\n"
            f"URL   : {resp.url}\n"
            f"Judul : {title}\n"
            f"Isi   :\n{text}"
        )

    if not results:
        return f"[Error] Tidak ada halaman yang berhasil diambil dari '{start_url}'."

    return "\n\n".join(results)