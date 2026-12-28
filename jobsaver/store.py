"""SQLite persistence: per-chat scan checkpoints + a record of everything saved.

Two jobs:
1. Remember how far each chat has been scanned (message id **and** timestamp),
   so a restart continues exactly where it stopped and never saves a post twice.
2. Keep an audit trail of what was matched and when, so you can review locally
   without digging through Telegram.
"""

from __future__ import annotations

import sqlite3
import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .deadline import extract_deadline

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_state (
    chat_id           INTEGER PRIMARY KEY,
    title             TEXT,
    last_message_id   INTEGER NOT NULL DEFAULT 0,
    last_scanned_date TEXT,
    updated_at        TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS saved_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id      INTEGER NOT NULL,
    chat_title   TEXT,
    message_id   INTEGER NOT NULL,
    message_date TEXT,
    matched      TEXT,
    mode         TEXT,
    link         TEXT,
    deadline     TEXT,
    match_score  REAL,
    score_hidden INTEGER NOT NULL DEFAULT 0,
    rules_hidden INTEGER NOT NULL DEFAULT 0,
    similarity_exempt INTEGER NOT NULL DEFAULT 0,
    focus_at     TEXT,
    remind_on    TEXT,
    apply_mode   TEXT,
    in_person    INTEGER NOT NULL DEFAULT 0,
    in_person_applied_at TEXT,
    archived_at  TEXT,
    deleted_at   TEXT,
    other_at     TEXT,
    skills_at    TEXT,
    saved_at     TEXT NOT NULL,
    UNIQUE (chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_saved_chat ON saved_messages (chat_id);

CREATE TABLE IF NOT EXISTS scan_audit (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER NOT NULL,
    chat_title    TEXT,
    message_id    INTEGER NOT NULL,
    message_date  TEXT,
    text          TEXT NOT NULL DEFAULT '',
    link          TEXT,
    decision      TEXT NOT NULL,
    reason        TEXT NOT NULL DEFAULT '',
    matched_rules TEXT NOT NULL DEFAULT '[]',
    match_score  REAL,
    evaluated_at  TEXT NOT NULL,
    UNIQUE (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_scan_audit_decision_date ON scan_audit (decision, message_date);
"""

# Number of matched keywords in the comma-joined ``matched`` column.  The
# review list breaks a deadline tie with this: a post that matched more rules
# ranks above one that matched fewer, regardless of match_score.
_MATCHED_COUNT = (
    "CASE WHEN saved_messages.matched IS NULL "
    "OR TRIM(saved_messages.matched) = '' THEN 0 "
    "ELSE (LENGTH(saved_messages.matched) "
    "- LENGTH(REPLACE(saved_messages.matched, ',', '')) + 1) END"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def to_db(dt: Optional[datetime]) -> Optional[str]:
    """Canonical UTC ISO string; lexicographic order == chronological order."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def from_db(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _parse_telegram_link(link: str) -> tuple[str, Optional[int]]:
    """Return ``(channel, message_id)`` from a t.me post link."""
    text = re.sub(r"^https?://", "", str(link or "").strip(), flags=re.I)
    text = re.sub(r"^(?:www\.)?t\.me/", "", text, flags=re.I)
    text = text.split("?", 1)[0].split("#", 1)[0].strip("/")
    parts = [part for part in text.split("/") if part]
    if not parts:
        return "", None
    if parts[0].casefold() == "c" and len(parts) >= 3 and parts[-1].isdigit():
        return f"c/{parts[1]}", int(parts[-1])
    if len(parts) >= 2 and parts[-1].isdigit():
        return parts[0].casefold(), int(parts[-1])
    return text.casefold(), None


class Store:
    def __init__(self, path: str | Path = "jobsaver.sqlite3"):
        self.path = Path(path).expanduser()
        if self.path.parent and str(self.path.parent) not in ("", "."):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # CLI scans and the threaded web server can touch the same database.
        # Give short concurrent writes time to finish instead of failing at
        # SQLite's very short default lock timeout.
        self._conn = sqlite3.connect(self.path, timeout=30)
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after the first release (safe on old DBs)."""
        columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(chat_state)")
        }
        if "last_scanned_date" not in columns:
            self._conn.execute("ALTER TABLE chat_state ADD COLUMN last_scanned_date TEXT")

        saved_columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(saved_messages)")
        }
        if "deadline" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN deadline TEXT")
        if "archived_at" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN archived_at TEXT")
        if "deleted_at" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN deleted_at TEXT")
        if "match_score" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN match_score REAL")
        if "score_hidden" not in saved_columns:
            self._conn.execute(
                "ALTER TABLE saved_messages ADD COLUMN score_hidden INTEGER NOT NULL DEFAULT 0"
            )
        if "rules_hidden" not in saved_columns:
            self._conn.execute(
                "ALTER TABLE saved_messages ADD COLUMN rules_hidden INTEGER NOT NULL DEFAULT 0"
            )
        if "similarity_exempt" not in saved_columns:
            self._conn.execute(
                "ALTER TABLE saved_messages ADD COLUMN similarity_exempt INTEGER NOT NULL DEFAULT 0"
            )
        if "focus_at" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN focus_at TEXT")
        if "remind_on" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN remind_on TEXT")
        if "apply_mode" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN apply_mode TEXT")
        if "apply_note" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN apply_note TEXT")
        if "apply_email" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN apply_email TEXT")
        if "apply_subject" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN apply_subject TEXT")
        if "apply_link" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN apply_link TEXT")
        if "apply_phone" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN apply_phone TEXT")
        if "apply_credentials" not in saved_columns:
            self._conn.execute(
                "ALTER TABLE saved_messages ADD COLUMN apply_credentials INTEGER NOT NULL DEFAULT 0"
            )
        if "apply_single_pdf" not in saved_columns:
            self._conn.execute(
                "ALTER TABLE saved_messages ADD COLUMN apply_single_pdf INTEGER NOT NULL DEFAULT 0"
            )
        if "in_person" not in saved_columns:
            self._conn.execute(
                "ALTER TABLE saved_messages ADD COLUMN in_person INTEGER NOT NULL DEFAULT 0"
            )
        if "in_person_applied_at" not in saved_columns:
            self._conn.execute(
                "ALTER TABLE saved_messages ADD COLUMN in_person_applied_at TEXT"
            )
        if "other_at" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN other_at TEXT")
        if "skills_at" not in saved_columns:
            self._conn.execute("ALTER TABLE saved_messages ADD COLUMN skills_at TEXT")

        audit_columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(scan_audit)")
        }
        if "match_score" not in audit_columns:
            self._conn.execute("ALTER TABLE scan_audit ADD COLUMN match_score REAL")
        self._conn.execute(
            "UPDATE saved_messages SET match_score = ("
            "SELECT scan_audit.match_score FROM scan_audit "
            "WHERE scan_audit.chat_id = saved_messages.chat_id "
            "AND scan_audit.message_id = saved_messages.message_id) "
            "WHERE match_score IS NULL"
        )

    # ------------------------------------------------------------------ #
    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        cursor = self._conn.cursor()
        try:
            yield cursor
            self._conn.commit()
        finally:
            cursor.close()

    # ------------------------------------------------------------------ #
    # Scan checkpoints
    # ------------------------------------------------------------------ #
    def get_last_message_id(self, chat_id: int) -> int:
        row = self._conn.execute(
            "SELECT last_message_id FROM chat_state WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return int(row["last_message_id"]) if row else 0

    def get_checkpoint(self, chat_id: int) -> Optional[datetime]:
        """Timestamp of the newest message already scanned in this chat."""
        row = self._conn.execute(
            "SELECT last_scanned_date FROM chat_state WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return from_db(row["last_scanned_date"]) if row else None

    def set_checkpoint(
        self,
        chat_id: int,
        *,
        title: Optional[str],
        scanned_until: Optional[datetime],
        last_message_id: int,
    ) -> None:
        """Advance the checkpoint. Never moves backwards on either field."""
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO chat_state
                    (chat_id, title, last_message_id, last_scanned_date, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (chat_id) DO UPDATE SET
                    last_message_id = MAX(chat_state.last_message_id, excluded.last_message_id),
                    last_scanned_date = CASE
                        WHEN excluded.last_scanned_date IS NULL
                            THEN chat_state.last_scanned_date
                        WHEN chat_state.last_scanned_date IS NULL
                            THEN excluded.last_scanned_date
                        WHEN excluded.last_scanned_date > chat_state.last_scanned_date
                            THEN excluded.last_scanned_date
                        ELSE chat_state.last_scanned_date
                    END,
                    title      = COALESCE(excluded.title, chat_state.title),
                    updated_at = excluded.updated_at
                """,
                (chat_id, title, last_message_id, to_db(scanned_until), _now()),
            )

    def set_last_message_id(self, chat_id: int, last_message_id: int, title: str | None) -> None:
        """Backwards-compatible helper (advances the id cursor only)."""
        self.set_checkpoint(
            chat_id, title=title, scanned_until=None, last_message_id=last_message_id
        )

    def reset_checkpoints(self, chat_id: Optional[int] = None) -> int:
        """Forget scan progress (keeps the saved-message history)."""
        with self._cursor() as cursor:
            if chat_id is None:
                cursor.execute(
                    "DELETE FROM chat_state"
                )
            else:
                cursor.execute("DELETE FROM chat_state WHERE chat_id = ?", (chat_id,))
            return cursor.rowcount

    def list_checkpoints(self) -> list[sqlite3.Row]:
        return list(
            self._conn.execute(
                "SELECT * FROM chat_state ORDER BY COALESCE(last_scanned_date, '') DESC"
            ).fetchall()
        )

    # ------------------------------------------------------------------ #
    # Saved messages
    # ------------------------------------------------------------------ #
    def was_saved(self, chat_id: int, message_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM saved_messages WHERE chat_id = ? AND message_id = ? LIMIT 1",
            (chat_id, message_id),
        ).fetchone()
        return row is not None

    def record_saved(
        self,
        *,
        chat_id: int,
        chat_title: str | None,
        message_id: int,
        message_date: str | None,
        matched: list[str] | tuple[str, ...],
        mode: str,
        link: str | None,
        deadline: str | None = None,
        match_score: float | None = None,
        replace: bool = False,
    ) -> bool:
        """Insert one row. Returns False if it was already recorded (and not replaced).

        When ``replace`` is True, any existing row for this
        ``(chat_id, message_id)`` is deleted first so the new write gets a fresh
        ``saved_at`` timestamp.
        """
        with self._cursor() as cursor:
            if replace:
                cursor.execute(
                    "DELETE FROM saved_messages WHERE chat_id = ? AND message_id = ?",
                    (chat_id, message_id),
                )
            cursor.execute(
                """
                INSERT OR IGNORE INTO saved_messages
                    (chat_id, chat_title, message_id, message_date, matched, mode, link, deadline, match_score, saved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_id,
                    chat_title,
                    message_id,
                    message_date,
                    ", ".join(matched),
                    mode,
                    link,
                    deadline,
                    match_score,
                    _now(),
                ),
            )
            return cursor.rowcount > 0

    def count_saved(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM saved_messages "
            "WHERE deleted_at IS NULL AND (archived_at IS NOT NULL OR (score_hidden = 0 AND rules_hidden = 0))"
        ).fetchone()
        return int(row["n"]) if row else 0

    def delete_saved(self, chat_id: int, message_id: int) -> bool:
        """Move a saved post to Trash while retaining its full record."""
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET deleted_at = ? "
                "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                (_now(), chat_id, message_id),
            )
            return cursor.rowcount > 0

    def trash_overdue(self, cutoff_date: str) -> int:
        """Move visible, active jobs whose deadlines are old to Trash.

        Other opportunities and Skills roadmap posts are left alone: the
        user parks them to review later and does not want the overdue
        cleanup deleting them.
        """
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET deleted_at = ? "
                "WHERE deleted_at IS NULL AND archived_at IS NULL "
                "AND other_at IS NULL AND skills_at IS NULL "
                "AND score_hidden = 0 AND rules_hidden = 0 "
                "AND deadline IS NOT NULL AND substr(deadline, 1, 10) <= ?",
                (_now(), cutoff_date),
            )
            return cursor.rowcount

    def restore_deleted(self, chat_id: int, message_id: int) -> bool:
        """Restore a trashed post to its former active or archived state."""
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET deleted_at = NULL, rules_hidden = 0 "
                "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NOT NULL",
                (chat_id, message_id),
            )
            return cursor.rowcount > 0

    def update_deadline(self, chat_id: int, message_id: int, deadline: str | None) -> bool:
        """Set or clear a saved post's manually reviewed deadline."""
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET deadline = ? "
                "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                (deadline, chat_id, message_id),
            )
            return cursor.rowcount > 0

    def set_similarity_exempt(self, chat_id: int, message_id: int, exempt: bool) -> bool:
        """Keep a distinct job out of automatic similar-post grouping."""
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET similarity_exempt=? "
                "WHERE chat_id=? AND message_id=? AND deleted_at IS NULL",
                (int(exempt), chat_id, message_id),
            )
            return cursor.rowcount > 0

    def set_focus(self, chat_id: int, message_id: int, focused: bool) -> bool:
        """Add a saved job to or remove it from the user's Focus list."""
        with self._cursor() as cursor:
            if focused:
                cursor.execute(
                    "UPDATE saved_messages SET focus_at=COALESCE(focus_at, ?) "
                    "WHERE chat_id=? AND message_id=? AND deleted_at IS NULL",
                    (_now(), chat_id, message_id),
                )
            else:
                cursor.execute(
                    "UPDATE saved_messages SET focus_at=NULL, remind_on=NULL "
                    "WHERE chat_id=? AND message_id=? AND deleted_at IS NULL",
                    (chat_id, message_id),
                )
            return cursor.rowcount > 0

    def set_focus_reminder(self, chat_id: int, message_id: int, remind_on: str | None) -> bool:
        """Set a reminder date and ensure the job is on the Focus list."""
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET focus_at=COALESCE(focus_at, ?), remind_on=? "
                "WHERE chat_id=? AND message_id=? AND deleted_at IS NULL",
                (_now(), remind_on, chat_id, message_id),
            )
            return cursor.rowcount > 0

    def clear_focus(self, chat_id: int, message_id: int) -> bool:
        """Clear the Focus flag and reminder after the user completes an action."""
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET focus_at=NULL, remind_on=NULL "
                "WHERE chat_id=? AND message_id=?",
                (chat_id, message_id),
            )
            return cursor.rowcount > 0

    def focus_jobs(self) -> list[sqlite3.Row]:
        """Return focused jobs, with dated reminders first."""
        return list(self._conn.execute(
            "SELECT saved_messages.*, scan_audit.text AS post_text "
            "FROM saved_messages LEFT JOIN scan_audit "
            "ON scan_audit.chat_id=saved_messages.chat_id "
            "AND scan_audit.message_id=saved_messages.message_id "
            "WHERE saved_messages.focus_at IS NOT NULL "
            "AND saved_messages.archived_at IS NULL AND saved_messages.deleted_at IS NULL "
            "ORDER BY CASE WHEN saved_messages.remind_on IS NULL THEN 1 ELSE 0 END, "
            "saved_messages.remind_on, saved_messages.focus_at DESC, saved_messages.id DESC"
        ))

    def count_focus(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM saved_messages WHERE focus_at IS NOT NULL "
            "AND archived_at IS NULL AND deleted_at IS NULL"
        ).fetchone()
        return int(row["n"]) if row else 0

    def count_focus_due(self, through_date: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM saved_messages WHERE focus_at IS NOT NULL "
            "AND archived_at IS NULL AND deleted_at IS NULL AND remind_on IS NOT NULL AND remind_on<=?",
            (through_date,),
        ).fetchone()
        return int(row["n"]) if row else 0

    def set_other(self, chat_id: int, message_id: int, other: bool = True) -> bool:
        """Move a saved post into (or out of) the Other opportunities group.

        Other opportunities are not jobs (scholarships, events, meeting calls)
        but are kept visible in their own tab with the same tailoring,
        in-person, online and open actions as active jobs.
        """
        with self._cursor() as cursor:
            if other:
                cursor.execute(
                    "UPDATE saved_messages "
                    "SET other_at = COALESCE(other_at, ?), skills_at = NULL "
                    "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                    (_now(), chat_id, message_id),
                )
            else:
                cursor.execute(
                    "UPDATE saved_messages SET other_at = NULL "
                    "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                    (chat_id, message_id),
                )
            return cursor.rowcount > 0

    def set_skills(self, chat_id: int, message_id: int, skills: bool = True) -> bool:
        """Save a post to (or remove it from) the Skills roadmap group.

        Skills roadmap posts are kept for studying market skills and planning
        a learning roadmap, not for applying.  They live in their own tab and
        are left out of Active, Ready to apply and In person.
        """
        with self._cursor() as cursor:
            if skills:
                cursor.execute(
                    "UPDATE saved_messages "
                    "SET skills_at = COALESCE(skills_at, ?), other_at = NULL "
                    "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                    (_now(), chat_id, message_id),
                )
            else:
                cursor.execute(
                    "UPDATE saved_messages SET skills_at = NULL "
                    "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                    (chat_id, message_id),
                )
            return cursor.rowcount > 0

    def skills_jobs(self) -> list[sqlite3.Row]:
        """Posts saved for roadmap and skills-learning analysis."""
        return list(
            self._conn.execute(
                "SELECT saved_messages.*, scan_audit.text AS post_text "
                "FROM saved_messages LEFT JOIN scan_audit "
                "ON scan_audit.chat_id=saved_messages.chat_id "
                "AND scan_audit.message_id=saved_messages.message_id "
                "WHERE saved_messages.skills_at IS NOT NULL "
                "AND saved_messages.archived_at IS NULL AND saved_messages.deleted_at IS NULL "
                "AND saved_messages.score_hidden = 0 AND saved_messages.rules_hidden = 0 "
                "ORDER BY CASE WHEN saved_messages.deadline IS NULL "
                "OR saved_messages.deadline = '' THEN 1 ELSE 0 END, "
                "saved_messages.deadline, "
                f"{_MATCHED_COUNT} DESC, "
                "CASE WHEN saved_messages.match_score IS NULL THEN 1 ELSE 0 END, "
                "saved_messages.match_score DESC, "
                "saved_messages.message_date DESC, saved_messages.id DESC"
            )
        )

    def count_skills(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM saved_messages "
            "WHERE skills_at IS NOT NULL AND archived_at IS NULL AND deleted_at IS NULL"
        ).fetchone()
        return int(row["n"]) if row else 0

    def other_jobs(self, include_in_person: bool = False) -> list[sqlite3.Row]:
        """Posts grouped under Other opportunities, in review order."""
        in_person_exclusion = "" if include_in_person else (
            "AND (saved_messages.apply_mode IS NULL OR saved_messages.apply_mode <> 'in_person') "
        )
        return list(
            self._conn.execute(
                "SELECT saved_messages.*, scan_audit.text AS post_text "
                "FROM saved_messages LEFT JOIN scan_audit "
                "ON scan_audit.chat_id=saved_messages.chat_id "
                "AND scan_audit.message_id=saved_messages.message_id "
                "WHERE saved_messages.other_at IS NOT NULL "
                "AND saved_messages.skills_at IS NULL "
                "AND saved_messages.archived_at IS NULL AND saved_messages.deleted_at IS NULL "
                "AND saved_messages.score_hidden = 0 AND saved_messages.rules_hidden = 0 "
                + in_person_exclusion
                + "ORDER BY CASE WHEN saved_messages.deadline IS NULL "
                "OR saved_messages.deadline = '' THEN 1 ELSE 0 END, "
                "saved_messages.deadline, "
                f"{_MATCHED_COUNT} DESC, "
                "CASE WHEN saved_messages.match_score IS NULL THEN 1 ELSE 0 END, "
                "saved_messages.match_score DESC, "
                "saved_messages.message_date DESC, saved_messages.id DESC"
            )
        )

    def count_other(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM saved_messages "
            "WHERE other_at IS NOT NULL AND skills_at IS NULL "
            "AND archived_at IS NULL AND deleted_at IS NULL"
        ).fetchone()
        return int(row["n"]) if row else 0

    def archive_saved(self, chat_id: int, message_id: int, archived: bool = True) -> bool:
        """Hide a post from the normal review flow (or bring it back).

        Nothing is deleted: the row keeps its text, link and deadline, and
        ``--archive`` lists exactly the posts archived this way.
        """
        with self._cursor() as cursor:
            if archived:
                cursor.execute(
                    "UPDATE saved_messages SET archived_at = ? "
                    "WHERE chat_id = ? AND message_id = ?",
                    (_now(), chat_id, message_id),
                )
            else:
                # Restoring puts the job back in every flow it belongs to,
                # including the in-person window if it was done there.
                cursor.execute(
                    "UPDATE saved_messages SET archived_at = NULL, "
                    "in_person_applied_at = NULL "
                    "WHERE chat_id = ? AND message_id = ?",
                    (chat_id, message_id),
                )
            return cursor.rowcount > 0

    def set_apply_mode(self, chat_id: int, message_id: int, mode: str | None) -> bool:
        """Record how this job should be applied.

        Accepted modes: ``email``, ``link``, ``button``, ``telegram``,
        ``others``, ``in_person``. Anything else (or ``None``) is stored as
        ``online`` so the default is always an online application until the
        user marks it explicitly.
        """
        raw = str(mode or "").strip().lower().replace("-", "_").replace(" ", "_")
        valid = {"email", "link", "button", "telegram", "others", "in_person"}
        normalized = raw if raw in valid else "online"
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET apply_mode = ? "
                "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                (normalized, chat_id, message_id),
            )
            return cursor.rowcount > 0

    def set_apply_details(
        self,
        chat_id: int,
        message_id: int,
        mode: str | None,
        note: str | None = None,
        email: str | None = None,
        subject: str | None = None,
        link: str | None = None,
        phone: str | None = None,
        credentials: bool = False,
        single_pdf: bool = False,
    ) -> bool:
        """Record how this job should be applied, plus the model's notes.

        Stores the application type in ``apply_mode`` and the model's
        human-readable message (and any extracted email/subject/link/phone)
        in the dedicated columns so the job page can show them back to the user.
        ``credentials``/``single_pdf`` record whether the posting asks for
        credential documents or a single combined PDF.
        """
        raw = str(mode or "").strip().lower().replace("-", "_").replace(" ", "_")
        valid = {"email", "link", "button", "telegram", "others", "in_person"}
        normalized = raw if raw in valid else "online"
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET apply_mode = ?, apply_note = ?, "
                "apply_email = ?, apply_subject = ?, apply_link = ?, apply_phone = ?, "
                "apply_credentials = ?, apply_single_pdf = ?, "
                "in_person = CASE WHEN apply_mode = 'in_person' AND ? <> 'in_person' "
                "THEN 1 ELSE in_person END "
                "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                (
                    normalized,
                    note or "",
                    email or "",
                    subject or "",
                    link or "",
                    phone or "",
                    1 if credentials else 0,
                    1 if single_pdf else 0,
                    normalized,
                    chat_id,
                    message_id,
                ),
            )
            return cursor.rowcount > 0

    def set_in_person_flag(
        self, chat_id: int, message_id: int, enabled: bool = True
    ) -> bool:
        """Mark a job as also available in person (or clear that flag).

        ``apply_mode`` stays the online application method, so a job with
        ``in_person=1`` and an online ``apply_mode`` appears in both the
        Ready to apply and In person windows.
        """
        with self._cursor() as cursor:
            if enabled:
                cursor.execute(
                    "UPDATE saved_messages SET in_person = 1 "
                    "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                    (chat_id, message_id),
                )
            else:
                # An in-person-only row (apply_mode='in_person') becomes an
                # online row when the in-person listing is removed; a dual
                # row keeps its online application method.
                cursor.execute(
                    "UPDATE saved_messages SET in_person = 0, "
                    "apply_mode = CASE WHEN apply_mode = 'in_person' THEN 'online' "
                    "ELSE apply_mode END "
                    "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                    (chat_id, message_id),
                )
            return cursor.rowcount > 0

    def mark_in_person_applied(self, chat_id: int, message_id: int) -> bool:
        """Finish the in-person application: hide it from In person and archive it."""
        now = _now()
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET in_person_applied_at = ?, "
                "archived_at = COALESCE(archived_at, ?), focus_at = NULL, remind_on = NULL "
                "WHERE chat_id = ? AND message_id = ? AND deleted_at IS NULL",
                (now, now, chat_id, message_id),
            )
            return cursor.rowcount > 0

    def in_person_jobs(self) -> list[sqlite3.Row]:
        """Jobs available for an in-person application (in person only or both).

        Marking an applied note/online application archives the job; that must
        not remove a dual (online + in person) job from this window.  Only the
        explicit in-person applied action sets ``in_person_applied_at`` and
        hides it here.
        """
        return list(
            self._conn.execute(
                "SELECT saved_messages.*, scan_audit.text AS post_text "
                "FROM saved_messages LEFT JOIN scan_audit "
                "ON scan_audit.chat_id=saved_messages.chat_id "
                "AND scan_audit.message_id=saved_messages.message_id "
                "WHERE (saved_messages.apply_mode = 'in_person' "
                "OR saved_messages.in_person = 1) "
                "AND saved_messages.in_person_applied_at IS NULL "
                "AND saved_messages.skills_at IS NULL "
                "AND saved_messages.deleted_at IS NULL "
                "ORDER BY CASE WHEN saved_messages.archived_at IS NULL THEN 0 ELSE 1 END, "
                "CASE WHEN saved_messages.deadline IS NULL THEN 1 ELSE 0 END, "
                "saved_messages.deadline, saved_messages.id DESC"
            )
        )

    def count_in_person(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM saved_messages "
            "WHERE (apply_mode = 'in_person' OR in_person = 1) "
            "AND in_person_applied_at IS NULL AND skills_at IS NULL AND deleted_at IS NULL"
        ).fetchone()
        return int(row["n"]) if row else 0

    def ready_to_apply_jobs(self) -> list[sqlite3.Row]:
        """Active jobs (not archived, not trashed, not in-person) that still
        exist in the review flow.  Tailored-artifact filtering is applied by
        the caller using ``pipeline`` state, since artifacts live in the state
        file rather than the database.
        """
        return list(
            self._conn.execute(
                "SELECT saved_messages.*, scan_audit.text AS post_text "
                "FROM saved_messages LEFT JOIN scan_audit "
                "ON scan_audit.chat_id=saved_messages.chat_id "
                "AND scan_audit.message_id=saved_messages.message_id "
                "WHERE saved_messages.archived_at IS NULL "
                "AND saved_messages.deleted_at IS NULL "
                "AND saved_messages.skills_at IS NULL "
                "AND saved_messages.score_hidden = 0 AND saved_messages.rules_hidden = 0 "
                "AND (saved_messages.apply_mode IS NULL OR saved_messages.apply_mode <> 'in_person') "
                "ORDER BY CASE WHEN saved_messages.deadline IS NULL "
                "OR saved_messages.deadline = '' THEN 1 ELSE 0 END, "
                "saved_messages.deadline, "
                f"{_MATCHED_COUNT} DESC, "
                "CASE WHEN saved_messages.match_score IS NULL THEN 1 ELSE 0 END, "
                "saved_messages.match_score DESC, "
                "saved_messages.message_date DESC, saved_messages.id DESC"
            )
        )

    def count_ready_to_apply(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM saved_messages "
            "WHERE archived_at IS NULL AND deleted_at IS NULL "
            "AND skills_at IS NULL "
            "AND score_hidden = 0 AND rules_hidden = 0 "
            "AND (apply_mode IS NULL OR apply_mode <> 'in_person')"
        ).fetchone()
        return int(row["n"]) if row else 0

    def saved_rows_by_ids(self, ids: list[int] | tuple[int, ...]) -> list[sqlite3.Row]:
        """Look up several saved posts by database id (for similar groups)."""
        clean: list[int] = []
        for item in ids:
            try:
                clean.append(int(item))
            except (TypeError, ValueError):
                continue
        if not clean:
            return []
        placeholders = ",".join("?" for _ in clean)
        return list(
            self._conn.execute(
                f"SELECT * FROM saved_messages WHERE id IN ({placeholders})", clean
            )
        )

    def count_archived(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM saved_messages "
            "WHERE archived_at IS NOT NULL AND deleted_at IS NULL"
        ).fetchone()
        return int(row["n"]) if row else 0

    def count_trashed(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM saved_messages WHERE deleted_at IS NOT NULL"
        ).fetchone()
        return int(row["n"]) if row else 0

    def trash_jobs(
        self, limit: int | None = None, offset: int | None = None
    ) -> list[sqlite3.Row]:
        """Trashed posts, newest deletion first, with their original metadata.

        When ``limit`` is given, only that many rows are returned, starting at
        ``offset``.  This keeps large trash queues from loading every row at
        once.
        """
        query = (
            "SELECT saved_messages.*, scan_audit.text AS post_text "
            "FROM saved_messages LEFT JOIN scan_audit "
            "ON scan_audit.chat_id=saved_messages.chat_id "
            "AND scan_audit.message_id=saved_messages.message_id "
            "WHERE saved_messages.deleted_at IS NOT NULL "
            "ORDER BY saved_messages.deleted_at DESC, saved_messages.id DESC"
        )
        params: list[Any] = []
        if limit is not None:
            query += " LIMIT ?"
            params.append(int(limit))
        if offset is not None:
            query += " OFFSET ?"
            params.append(int(offset))
        return list(self._conn.execute(query, params))

    def review_jobs(
        self,
        null_first: bool = False,
        archived: bool = False,
        include_in_person: bool = False,
        include_other: bool = False,
    ) -> list[sqlite3.Row]:
        """Saved posts in review order.

        Default: soonest deadline first; posts with no deadline come last.  A
        deadline tie is broken by the number of matched keywords, so a post
        that matched five rules ranks above one that matched one.  Remaining
        ties use match score, then the newest posting.

        With ``null_first``: posts without a deadline come first (oldest
        posting first) instead of last; dated posts still sort by deadline and
        then by matched-keyword count.

        With ``archived``: the posts hidden from the normal flow instead, most
        recently archived first. Archived posts never appear in the default
        review.
        """
        in_person_exclusion = "" if include_in_person else (
            "AND (saved_messages.apply_mode IS NULL OR saved_messages.apply_mode <> 'in_person')"
        )
        other_exclusion = "" if include_other else (
            "AND saved_messages.other_at IS NULL"
        )
        skills_exclusion = "AND saved_messages.skills_at IS NULL"
        where = (
            " WHERE saved_messages.archived_at IS NOT NULL AND saved_messages.deleted_at IS NULL"
            if archived
            else " WHERE saved_messages.archived_at IS NULL AND saved_messages.deleted_at IS NULL "
                 + other_exclusion + " " + skills_exclusion + " "
                 "AND saved_messages.score_hidden = 0 AND saved_messages.rules_hidden = 0 "
                 + in_person_exclusion
        )
        if archived:
            order = " ORDER BY saved_messages.archived_at DESC, saved_messages.id DESC"
        elif null_first:
            order = f"""
                ORDER BY CASE WHEN saved_messages.deadline IS NULL
                              OR saved_messages.deadline = '' THEN 0 ELSE 1 END,
                         saved_messages.deadline,
                         {_MATCHED_COUNT} DESC,
                         CASE WHEN saved_messages.deadline IS NULL
                              THEN saved_messages.message_date END ASC,
                         CASE WHEN saved_messages.match_score IS NULL THEN 1 ELSE 0 END,
                         saved_messages.match_score DESC,
                         saved_messages.message_date DESC,
                         saved_messages.id
            """
        else:
            order = f"""
                ORDER BY CASE WHEN saved_messages.deadline IS NULL
                              OR saved_messages.deadline = '' THEN 1 ELSE 0 END,
                         saved_messages.deadline,
                         {_MATCHED_COUNT} DESC,
                         CASE WHEN saved_messages.match_score IS NULL THEN 1 ELSE 0 END,
                         saved_messages.match_score DESC,
                         saved_messages.message_date DESC,
                         saved_messages.id
            """
        return list(
            self._conn.execute(
                "SELECT saved_messages.*, scan_audit.text AS post_text "
                "FROM saved_messages LEFT JOIN scan_audit "
                "ON scan_audit.chat_id=saved_messages.chat_id "
                "AND scan_audit.message_id=saved_messages.message_id "
                + where + order
            )
        )

    def recent_saved(self, limit: int = 10) -> list[sqlite3.Row]:
        return list(
            self._conn.execute(
                "SELECT * FROM saved_messages WHERE deleted_at IS NULL ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        )

    def all_saved_records(self) -> list[sqlite3.Row]:
        """Return all locally recorded Telegram posts, including archived/trash rows."""
        return list(self._conn.execute("SELECT chat_id, message_id, link FROM saved_messages"))

    def record_scan_audit(
        self, *, chat_id: int, chat_title: str, message_id: int,
        message_date: str | None, text: str, link: str | None,
        decision: str, reason: str, matched_rules: list[str] | tuple[str, ...],
        match_score: float | None = None,
    ) -> None:
        """Upsert the full text and rule explanation for an inspected Telegram post."""
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO scan_audit
                    (chat_id, chat_title, message_id, message_date, text, link,
                     decision, reason, matched_rules, match_score, evaluated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO UPDATE SET
                    chat_title=excluded.chat_title, message_date=excluded.message_date,
                    text=excluded.text, link=excluded.link, decision=excluded.decision,
                    reason=excluded.reason, matched_rules=excluded.matched_rules,
                    match_score=COALESCE(excluded.match_score, scan_audit.match_score),
                    evaluated_at=excluded.evaluated_at
                """,
                (chat_id, chat_title, message_id, message_date, text, link, decision,
                 reason, json.dumps(list(matched_rules), ensure_ascii=False), match_score, _now()),
            )
            if match_score is not None:
                cursor.execute(
                    "UPDATE saved_messages SET match_score = ? "
                    "WHERE chat_id = ? AND message_id = ?",
                    (match_score, chat_id, message_id),
                )
            cursor.execute(
                "UPDATE saved_messages SET matched = ? WHERE chat_id = ? AND message_id = ?",
                (", ".join(matched_rules), chat_id, message_id),
            )

    def scan_audit_counts(self) -> dict[str, int]:
        counts = {"INCLUDE": 0, "EXCLUDE": 0, "UNMATCHED": 0}
        for row in self._conn.execute(
            "SELECT decision, COUNT(*) AS n FROM scan_audit GROUP BY decision"
        ):
            counts[str(row["decision"])] = int(row["n"])
        return counts

    def scan_audit_jobs(
        self, *, decision: str = "", query: str = "", limit: int = 25, offset: int = 0,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if decision in {"INCLUDE", "EXCLUDE", "UNMATCHED"}:
            clauses.append("decision = ?")
            params.append(decision)
        if query.strip():
            clauses.append("(chat_title LIKE ? OR text LIKE ? OR reason LIKE ? OR matched_rules LIKE ?)")
            needle = f"%{query.strip()}%"
            params.extend([needle] * 4)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.extend([max(1, min(int(limit), 1000)), max(0, int(offset))])
        return list(self._conn.execute(
            "SELECT * FROM scan_audit" + where + " ORDER BY message_date DESC, id DESC LIMIT ? OFFSET ?",
            params,
        ))

    def count_scan_audit(self, *, decision: str = "", query: str = "") -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if decision in {"INCLUDE", "EXCLUDE", "UNMATCHED"}:
            clauses.append("decision = ?")
            params.append(decision)
        if query.strip():
            clauses.append("(chat_title LIKE ? OR text LIKE ? OR reason LIKE ? OR matched_rules LIKE ?)")
            needle = f"%{query.strip()}%"
            params.extend([needle] * 4)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        row = self._conn.execute("SELECT COUNT(*) AS n FROM scan_audit" + where, params).fetchone()
        return int(row["n"]) if row else 0

    def get_scan_audit(self, audit_id: int) -> Optional[sqlite3.Row]:
        return self._conn.execute("SELECT * FROM scan_audit WHERE id = ?", (audit_id,)).fetchone()

    def find_scan_audit_by_link(self, link: str) -> Optional[sqlite3.Row]:
        """Find one audited post by its Telegram link.

        Accepts links with or without ``https://``/``www.``, a trailing slash,
        or a ``?single``/``#fragment`` suffix, and matches posts whose stored
        link is missing via their ``chat_id``/``message_id`` coordinates.
        """
        raw = str(link or "").strip()
        if not raw:
            return None
        exact = self._conn.execute(
            "SELECT * FROM scan_audit WHERE link = ? ORDER BY id DESC LIMIT 1", (raw,)
        ).fetchone()
        if exact is not None:
            return exact
        channel, message_id = _parse_telegram_link(raw)
        if message_id is None:
            return None
        candidates = self._conn.execute(
            "SELECT * FROM scan_audit WHERE message_id = ? ORDER BY id DESC",
            (message_id,),
        ).fetchall()
        for row in candidates:
            stored = _parse_telegram_link(str(row["link"] or ""))
            if stored == (channel, message_id):
                return row
            if channel.startswith("c/") and str(row["chat_id"]).startswith("-100"):
                if str(row["chat_id"])[4:] == channel[2:]:
                    return row
        return None

    def reevaluate_scan_audit(self, matcher: Any) -> int:
        """Reclassify all retained texts with the supplied current matcher."""
        updated = 0
        offset = 0
        while True:
            batch = self._conn.execute(
                "SELECT id, chat_id, message_id, text FROM scan_audit ORDER BY id LIMIT 500 OFFSET ?", (offset,)
            ).fetchall()
            if not batch:
                break
            with self._cursor() as write:
                for row in batch:
                    result = matcher.match(row["text"])
                    rules = list(result.rule_hits)
                    if result.decision.value == "INCLUDE":
                        reason = "included by " + (result.matched_keyword or ", ".join(result.keywords))
                        if result.matched_tier == 1:
                            reason += "; direct Tier 1 match"
                        elif result.matched_tier:
                            reason += (
                                f"; Tier {result.matched_tier} positive threshold met "
                                f"({result.tier_match_count}/{matcher.tier_min_matches})"
                            )
                        if result.excluded_by:
                            reason += f"; included despite {result.excluded_by}"
                    elif result.decision.value == "EXCLUDE":
                        if getattr(matcher, "has_tier_markers", False):
                            threshold = 1 if result.matched_tier == 1 else matcher.tier_min_matches
                            reason = (
                                f"excluded by {result.excluded_by}; Tier {result.matched_tier} "
                                f"exclusion threshold met ({result.tier_match_count}/{threshold})"
                            )
                        else:
                            include_count = sum(1 for rule in rules if not rule.startswith(matcher.exclude_symbol))
                            reason = f"excluded by {result.excluded_by}; {include_count} positive rule(s) also matched"
                    elif result.excluded_by and result.excluded_by.startswith("missing:"):
                        reason = "unmatched: " + result.excluded_by
                    elif getattr(matcher, "has_tier_markers", False) and rules:
                        reason = (
                            "unmatched: no tier reached its required number of distinct matches"
                        )
                    else:
                        reason = "unmatched: no inclusion rule matched"
                    write.execute(
                        "UPDATE scan_audit SET decision=?, reason=?, matched_rules=?, evaluated_at=? WHERE id=?",
                        (result.decision.value, reason,
                         json.dumps(rules, ensure_ascii=False), _now(), row["id"]),
                    )
                    write.execute(
                        "UPDATE saved_messages SET matched=?, rules_hidden=?, score_hidden=0 "
                        "WHERE chat_id=? AND message_id=?",
                        (", ".join(result.keywords), int(result.decision.value != "INCLUDE"),
                         row["chat_id"], row["message_id"]),
                    )
                    updated += 1
            offset += len(batch)
        return updated

    def apply_score_threshold(self, minimum_score: float) -> dict[str, int]:
        """Reclassify stored model scores and reconcile the active review queue."""
        if not 0.0 <= float(minimum_score) <= 1.0:
            raise ValueError("minimum_score must be between 0.0 and 1.0")
        threshold = float(minimum_score)
        scored = list(self._conn.execute(
            "SELECT * FROM scan_audit WHERE match_score IS NOT NULL ORDER BY id"
        ))
        included = 0
        for row in scored:
            score = float(row["match_score"])
            is_included = score >= threshold
            decision = "INCLUDE" if is_included else "EXCLUDE"
            included += int(is_included)
            rules = json.loads(row["matched_rules"] or "[]")
            rules = [rule for rule in rules if not str(rule).startswith("agent_filter_jobs:")]
            rules.insert(0, f"agent_filter_jobs: {decision}")
            old_reason = str(row["reason"] or "")
            fallback = old_reason.split("; ", 1)[1] if "; " in old_reason else "keyword fallback not recorded"
            relation = "meets" if is_included else "is below"
            reason = f"score {score:.2f} {relation} minimum {threshold:.2f}; {fallback}"
            self._conn.execute(
                "UPDATE scan_audit SET decision=?, reason=?, matched_rules=? WHERE id=?",
                (decision, reason, json.dumps(rules, ensure_ascii=False), row["id"]),
            )

        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE saved_messages SET score_hidden = CASE "
                "WHEN match_score >= ? THEN 0 ELSE 1 END, rules_hidden=0 "
                "WHERE match_score IS NOT NULL AND archived_at IS NULL AND deleted_at IS NULL",
                (threshold,),
            )

        added = 0
        for row in scored:
            if float(row["match_score"]) < threshold:
                continue
            existing = self.find_saved(int(row["chat_id"]), int(row["message_id"]))
            if existing is not None:
                continue  # Preserve deliberate archive and Trash actions.
            if self.promote_scan_audit(int(row["id"])) is not None:
                added += 1

        active = self._conn.execute(
            "SELECT COUNT(*) FROM saved_messages WHERE archived_at IS NULL "
            "AND deleted_at IS NULL AND score_hidden = 0 AND rules_hidden = 0"
        ).fetchone()[0]
        hidden = self._conn.execute(
            "SELECT COUNT(*) FROM saved_messages WHERE archived_at IS NULL "
            "AND deleted_at IS NULL AND score_hidden = 1 AND rules_hidden = 0"
        ).fetchone()[0]
        return {"included": included, "added": added, "active": int(active), "hidden": int(hidden)}

    def promote_scan_audit(self, audit_id: int, exclude_symbol: str = "!") -> Optional[int]:
        """Add an audited post to the review queue, without sending to Telegram.

        Works for INCLUDE, EXCLUDE, and UNMATCHED decisions so a user can
        manually rescue an excluded or unmatched post into active review.
        """
        row = self.get_scan_audit(audit_id)
        if row is None:
            return None
        existing = self.find_saved(int(row["chat_id"]), int(row["message_id"]))
        if existing:
            self.restore_deleted(int(row["chat_id"]), int(row["message_id"]))
            self.archive_saved(int(row["chat_id"]), int(row["message_id"]), archived=False)
            with self._cursor() as cursor:
                cursor.execute(
                    "UPDATE saved_messages SET score_hidden=0, rules_hidden=0 WHERE chat_id=? AND message_id=?",
                    (int(row["chat_id"]), int(row["message_id"])),
                )
            return int(existing["id"])
        matched = [
            rule for rule in json.loads(row["matched_rules"] or "[]")
            if not (exclude_symbol and str(rule).startswith(exclude_symbol))
        ]
        deadline = extract_deadline(row["text"])
        self.record_saved(
            chat_id=int(row["chat_id"]), chat_title=str(row["chat_title"] or ""),
            message_id=int(row["message_id"]), message_date=row["message_date"],
            matched=matched, mode="audit", link=row["link"],
            deadline=deadline.isoformat() if deadline else None,
            match_score=row["match_score"],
        )
        added = self.find_saved(int(row["chat_id"]), int(row["message_id"]))
        return int(added["id"]) if added else None

    def trash_scan_audit_post(self, audit_id: int) -> bool:
        """Move a saved false positive to Trash while keeping its audit record."""
        row = self.get_scan_audit(audit_id)
        if row is None:
            return False
        return self.delete_saved(int(row["chat_id"]), int(row["message_id"]))

    def get_saved(self, row_id: int) -> Optional[sqlite3.Row]:
        """One reviewable post by database id, including active and archived rows."""
        return self._conn.execute(
            "SELECT * FROM saved_messages WHERE id = ? AND deleted_at IS NULL", (row_id,)
        ).fetchone()

    def get_retained(self, row_id: int) -> Optional[sqlite3.Row]:
        """One retained record by id, including a row currently in Trash."""
        return self._conn.execute(
            "SELECT * FROM saved_messages WHERE id = ?", (row_id,)
        ).fetchone()

    def find_saved(self, chat_id: int, message_id: int) -> Optional[sqlite3.Row]:
        """One saved post by its Telegram coordinates."""
        return self._conn.execute(
            "SELECT * FROM saved_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()

    def find_saved_by_link(self, link: str) -> Optional[sqlite3.Row]:
        """Find one saved post by its Telegram link.

        Accepts links with or without ``https://``/``www.``, a trailing slash,
        or a ``?single``/``#fragment`` suffix.  Matches by exact stored link
        first, then falls back to matching on ``message_id`` plus channel
        coordinates (including the ``c/`` private-channel prefix format).
        """
        raw = str(link or "").strip()
        if not raw:
            return None
        exact = self._conn.execute(
            "SELECT * FROM saved_messages WHERE link = ? ORDER BY id DESC LIMIT 1", (raw,)
        ).fetchone()
        if exact is not None:
            return exact
        channel, message_id = _parse_telegram_link(raw)
        if message_id is None:
            return None
        candidates = self._conn.execute(
            "SELECT * FROM saved_messages WHERE message_id = ? ORDER BY id DESC",
            (message_id,),
        ).fetchall()
        for row in candidates:
            stored = _parse_telegram_link(str(row["link"] or ""))
            if stored == (channel, message_id):
                return row
            if channel.startswith("c/") and str(row["chat_id"]).startswith("-100"):
                if str(row["chat_id"])[4:] == channel[2:]:
                    return row
        return None
