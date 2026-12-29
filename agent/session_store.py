from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _slugify(text: str, max_len: int = 24) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return s[:max_len].strip("-") or "sesi"


def _normalize_work_dir(work_dir: str | Path) -> str:
    try:
        return str(Path(work_dir).expanduser().resolve())
    except OSError:
        return str(work_dir)


class SessionStore:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = Path(base_dir).expanduser().resolve()
        self.logs_dir = self.base_dir / "logs"
        self.db_path = self.base_dir / "sessions.db"

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    work_dir TEXT NOT NULL,
                    model TEXT NOT NULL,
                    jsonl_path TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    summarized_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    is_last_active INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.commit()

    def _resolve_jsonl_path(self, jsonl_rel: str) -> Path:
        base_resolved = self.base_dir.resolve()
        target = (self.base_dir / jsonl_rel).resolve()
        if base_resolved != target and base_resolved not in target.parents:
            raise ValueError(f"Path jsonl di luar base_dir: {jsonl_rel}")
        return target

    def create_session(
        self,
        work_dir: str | Path,
        model: str,
        title: str = "Sesi baru",
    ) -> dict[str, Any]:
        norm_work_dir = _normalize_work_dir(work_dir)
        ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
        short_id = uuid.uuid4().hex[:6]
        session_id = f"{ts_tag}_{short_id}"
        jsonl_name = f"{session_id}_{_slugify(title)}.jsonl"
        jsonl_rel = f"logs/{jsonl_name}"
        jsonl_file = self._resolve_jsonl_path(jsonl_rel)
        jsonl_file.parent.mkdir(parents=True, exist_ok=True)
        jsonl_file.touch(exist_ok=True)

        now = _now_iso()
        with self._connect() as conn:
            conn.execute("UPDATE sessions SET is_last_active = 0")
            conn.execute(
                """
                INSERT INTO sessions
                (id, title, work_dir, model, jsonl_path, summary, summarized_count, updated_at, is_last_active)
                VALUES (?, ?, ?, ?, ?, '', 0, ?, 1)
                """,
                (session_id, title, norm_work_dir, model, jsonl_rel, now),
            )
            conn.commit()
        session = self.get_session(session_id)
        if session is None:
            raise RuntimeError(f"Gagal membuat sesi: {session_id}")
        return session

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_last_active(self, work_dir: str | Path | None = None) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = None
            if work_dir is not None:
                norm_work_dir = _normalize_work_dir(work_dir)
                row = conn.execute(
                    """
                    SELECT * FROM sessions
                    WHERE work_dir = ?
                    ORDER BY is_last_active DESC, updated_at DESC
                    LIMIT 1
                    """,
                    (norm_work_dir,),
                ).fetchone()
            if row is None:
                row = conn.execute(
                    """
                    SELECT * FROM sessions
                    ORDER BY is_last_active DESC, updated_at DESC
                    LIMIT 1
                    """
                ).fetchone()
        return dict(row) if row else None

    def list_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sessions
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def find_sessions_by_prefix(self, prefix: str, limit: int = 20) -> list[dict[str, Any]]:
        cleaned = prefix.strip()
        if not cleaned:
            return []
        escaped = (
            cleaned.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sessions
                WHERE id LIKE ? ESCAPE '\\'
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (f"{escaped}%", limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def set_last_active(self, session_id: str) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.execute("UPDATE sessions SET is_last_active = 0")
            conn.execute(
                "UPDATE sessions SET is_last_active = 1, updated_at = ? WHERE id = ?",
                (now, session_id),
            )
            conn.commit()

    def update_title(self, session_id: str, title: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
                (title[:80], _now_iso(), session_id),
            )
            conn.commit()

    def update_model(self, session_id: str, model: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE sessions SET model = ?, updated_at = ? WHERE id = ?",
                (model, _now_iso(), session_id),
            )
            conn.commit()

    def update_summary(
        self,
        session_id: str,
        summary: str,
        summarized_count: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE sessions
                SET summary = ?, summarized_count = ?, updated_at = ?
                WHERE id = ?
                """,
                (summary.strip(), summarized_count, _now_iso(), session_id),
            )
            conn.commit()

    def delete_session(self, session_id: str, remove_file: bool = True) -> bool:
        session = self.get_session(session_id)
        if not session:
            return False

        if remove_file:
            jsonl_file = self._resolve_jsonl_path(session["jsonl_path"])
            if jsonl_file.exists():
                jsonl_file.unlink()

        with self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            conn.commit()
        return True

    def append_pair(
        self,
        session_id: str,
        user_text: str,
        model_text: str,
        attachments: list[str] | None = None,
    ) -> None:
        session = self.get_session(session_id)
        if not session:
            raise ValueError(f"Session tidak ditemukan: {session_id}")

        jsonl_file = self._resolve_jsonl_path(session["jsonl_path"])
        jsonl_file.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "type": "pair",
            "ts": _now_iso(),
            "user": user_text,
            "model": model_text,
            "attachments": attachments or [],
        }
        with jsonl_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

        if session["title"] == "Sesi baru" and user_text.strip():
            first_title = " ".join(user_text.strip().split()[:7])
            self.update_title(session_id, first_title)

        self.set_last_active(session_id)

    def append_summary_event(
        self,
        session_id: str,
        summary_text: str,
        covered_count: int,
    ) -> None:
        session = self.get_session(session_id)
        if not session:
            return
        jsonl_file = self._resolve_jsonl_path(session["jsonl_path"])
        jsonl_file.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "type": "summary",
            "ts": _now_iso(),
            "covered_pairs": covered_count,
            "summary": summary_text.strip(),
        }
        with jsonl_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def read_all_pairs(self, session_id: str) -> list[dict[str, Any]]:
        session = self.get_session(session_id)
        if not session:
            return []
        jsonl_file = self._resolve_jsonl_path(session["jsonl_path"])
        if not jsonl_file.exists():
            return []

        pairs: list[dict[str, Any]] = []
        with jsonl_file.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("type") == "pair":
                    pairs.append(obj)
        return pairs

    def build_active_context(
        self,
        session_id: str,
        max_chat_pairs: int,
    ) -> tuple[str, list[dict[str, Any]], int]:
        """Return: (summary_aktif, pairs_aktif, total_pairs_di_jsonl)."""
        session = self.get_session(session_id)
        if not session:
            return "", [], 0
        all_pairs = self.read_all_pairs(session_id)
        active_pairs = all_pairs[-max_chat_pairs:] if max_chat_pairs > 0 else []
        return str(session["summary"] or ""), active_pairs, len(all_pairs)