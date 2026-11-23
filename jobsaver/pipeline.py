"""Hand one reviewed post to the two local agents.

This module is a thin bridge, on purpose:

* the Telegram side already knows **which** post is interesting (``--review``);
* ``agent_tailer`` decides **what** the CV and cover letter look like;
* ``agent_jobnote`` decides **what** the vault note looks like.

Nothing here edits a CV, a letter or a note.  It writes the post text to a file
and calls the two one-shot entry points, streaming their output so you can see
the model work.  Both agents enforce their own write sandbox, so a bug here
cannot corrupt the vault.

Duplicate detection is the note agent's job too: ``find_existing()`` calls its
read-only ``--match`` mode (same fuzzy matcher the agent uses before writing),
and ``duplicate_path()`` reads back the verdict of a note run that wrote
nothing.

Layout, derived from this file (no absolute paths are hardcoded)::

    Obsidian Vault/
      15 - Career & Portfolio/agent_tailer/run.py
      25 - Opportunities Pipeline/agent_jobnote/run.py
      25 - Opportunities Pipeline/Ai_parser_telegram_jobs/jobsaver/pipeline.py

Repos can be moved/renamed by setting ``PIPELINE_TAILER_DIR`` and
``PIPELINE_JOBNOTE_DIR`` in the environment.  The interpreter used for the
agents is ``sys.executable`` unless ``PIPELINE_PYTHON`` is set.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

from .console import safe_print

# --------------------------------------------------------------------------- #
# Layout
# --------------------------------------------------------------------------- #
AGENT_DIR = Path(__file__).resolve().parents[1]          # .../Ai_parser_telegram_jobs
PIPELINE_DIR = AGENT_DIR.parent                          # 25 - Opportunities Pipeline
VAULT_ROOT = PIPELINE_DIR.parent                          # vault root

TAILER_DIR = Path(
    os.environ.get("PIPELINE_TAILER_DIR")
    or VAULT_ROOT / "15 - Career & Portfolio" / "agent_tailer"
)
JOBNOTE_DIR = Path(
    os.environ.get("PIPELINE_JOBNOTE_DIR") or PIPELINE_DIR / "agent_jobnote"
)

WORK_DIR = AGENT_DIR / "_pipeline"
INBOX_DIR = WORK_DIR / "inbox"
STATE_FILE = WORK_DIR / "state.json"

NOTES_DIR = PIPELINE_DIR / "Jobs & Internships"
CAREER_DIR = VAULT_ROOT / "15 - Career & Portfolio"
CV_PDF = CAREER_DIR / "documents" / "pdf" / "CV_Dawit_Berhan.pdf"
CV_TEX = CAREER_DIR / "documents" / "CV" / "CV_Dawit_Berhan.tex"
LETTER = CAREER_DIR / "documents" / "CoverLetters" / "cover_letter_Dawit_Berhan.md"
ARCHIVE_DIR = CAREER_DIR / "documents" / "archive"

DEFAULT_ENDPOINT = "http://127.0.0.1:1234/v1"

_EOF_LINES = {"EOF", ":END", "###END", "---END---"}


# --------------------------------------------------------------------------- #
# Environment / discovery
# --------------------------------------------------------------------------- #
def python_executable() -> str:
    """Interpreter used for the agents (they are stdlib-only, so this is safe)."""
    return os.environ.get("PIPELINE_PYTHON") or sys.executable


def agent_env() -> dict[str, str]:
    """UTF-8 for the children: postings contain em dashes and other non-ASCII."""
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def missing_paths() -> list[tuple[str, Path]]:
    """(label, path) for every piece the bridge needs but cannot find."""
    checks = [
        ("agent_tailer/run.py", TAILER_DIR / "run.py"),
        ("agent_jobnote/run.py", JOBNOTE_DIR / "run.py"),
        ("Jobs & Internships/", NOTES_DIR),
        ("Careers documents/", CAREER_DIR / "documents"),
    ]
    return [(label, path) for label, path in checks if not path.exists()]


def server_reachable(endpoint: str | None = None, timeout: float = 2.0) -> tuple[bool, str]:
    """Probe the OpenAI-compatible server once so we fail fast with a clear message."""
    base = (endpoint or os.environ.get("LLAMA_SERVER_URL") or DEFAULT_ENDPOINT).rstrip("/")
    try:
        with urllib.request.urlopen(base + "/models", timeout=timeout):
            return True, base
    except urllib.error.HTTPError as exc:  # a 401 still means "something is listening"
        return True, f"{base} (HTTP {exc.code})"
    except Exception as exc:  # noqa: BLE001 - any failure means "not usable"
        return False, f"{base} ({exc})"


# --------------------------------------------------------------------------- #
# Posting files
# --------------------------------------------------------------------------- #
def slugify(text: str, limit: int = 50) -> str:
    raw = re.sub(r"[^A-Za-z0-9]+", "-", text.lower()).strip("-")
    return (raw or "posting")[:limit].strip("-") or "posting"


def first_line(text: str) -> str:
    for line in text.splitlines():
        cleaned = line.strip().lstrip("#*-• ").strip()
        if cleaned:
            return cleaned
    return "posting"


def clean_posting(text: str) -> str:
    """Normalise line endings, drop trailing blank lines, keep everything else verbatim."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(text.split("\n")).strip("\n")


def write_posting(
    text: str,
    *,
    link: str | None = None,
    channel: str | None = None,
    posted: str | None = None,
) -> Path:
    """Write one posting into ``_pipeline/inbox/`` and return the file.

    The body is copied verbatim.  Provenance is appended as plain lines (never a
    Markdown heading) so ``agent_jobnote`` can quote the source in the note's
    Links section without breaking its description checks.
    """
    body = clean_posting(text)
    if not body.strip():
        raise ValueError("the posting is empty")

    extras: list[str] = []
    if link:
        extras.append(f"Posting: {link}")
    if channel:
        extras.append(f"Channel: {channel}")
    if posted:
        extras.append(f"Posted: {posted[:10]}")
    if extras:
        body = body.rstrip() + "\n\n" + "\n".join(extras) + "\n"
    else:
        body = body.rstrip() + "\n"

    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    base = f"{stamp}-{slugify(first_line(body))}"
    path = INBOX_DIR / f"{base}.md"
    counter = 2
    while path.exists():
        path = INBOX_DIR / f"{base}-{counter}.md"
        counter += 1
    path.write_text(body, encoding="utf-8")
    return path


def read_posting(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


# --------------------------------------------------------------------------- #
# Running the agents
# --------------------------------------------------------------------------- #
@dataclass
class RunOutcome:
    """What one agent run did, in a form the review loop can print and record."""

    agent: str
    command: list[str]
    exit_code: int
    seconds: float
    changed: list[str] = field(default_factory=list)
    started_at: float = 0.0
    output: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        # exit 1 means "produced, but validation found something to read"
        return self.exit_code in (0, 1)

    def summary(self) -> str:
        state = "ok" if self.exit_code == 0 else (
            "produced with warnings" if self.exit_code == 1 else f"failed (exit {self.exit_code})"
        )
        return f"{self.agent}: {state} in {self.seconds:.0f}s"


def snapshot_artifacts() -> dict[Path, float]:
    """Modification times of everything the agents can produce."""
    seen: dict[Path, float] = {}
    for path in (LETTER, CV_TEX, CV_PDF):
        try:
            seen[path] = path.stat().st_mtime
        except OSError:
            continue
    if NOTES_DIR.is_dir():
        for note in NOTES_DIR.glob("*.md"):
            try:
                seen[note] = note.stat().st_mtime
            except OSError:
                continue
    return seen


def _changed(before: Mapping[Path, float], after: Mapping[Path, float]) -> list[str]:
    """Vault-relative paths of files created or modified, newest first."""
    changed = [
        (path, mtime)
        for path, mtime in after.items()
        if before.get(path) != mtime
    ]
    changed.sort(key=lambda item: item[1], reverse=True)
    return [rel(path) for path, _mtime in changed]


def rel(path: Path) -> str:
    """Path relative to the vault root, or the absolute path when outside it."""
    try:
        return path.relative_to(VAULT_ROOT).as_posix()
    except ValueError:
        return str(path)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _run(
    agent: str,
    command: Sequence[str],
    cwd: Path,
    *,
    title: str,
) -> tuple[int, float, list[str], list[str]]:
    """Run one agent, streaming its output.

    Returns (exit code, seconds, changed files, output lines).  The lines are
    kept so the caller can read the agent's own ``EXISTS``/``DUPLICATE`` verdict
    after a stream that has already scrolled past.
    """
    before = snapshot_artifacts()
    started = time.monotonic()
    lines: list[str] = []

    safe_print("")
    safe_print("─" * 72)
    safe_print(f"▶ {title}")
    safe_print(f"  {cwd.name}$ {' '.join(command)}")
    safe_print("─" * 72)

    try:
        process = subprocess.Popen(
            list(command),
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=agent_env(),
        )
    except OSError as exc:
        safe_print(f"[!!] could not start {agent}: {exc}")
        return 2, 0.0, [], []

    assert process.stdout is not None
    for line in process.stdout:
        safe_print(line.rstrip("\n"))
        lines.append(line.rstrip("\n"))
    process.stdout.close()
    code = process.wait()
    seconds = time.monotonic() - started

    after = snapshot_artifacts()
    changed = _changed(before, after)

    safe_print("─" * 72)
    safe_print(f"■ {agent} exited {code} in {seconds:.0f}s")
    for path in changed:
        safe_print(f"  ↳ {path}")
    safe_print("─" * 72)
    return code, seconds, changed, lines


def _ensure_agent_context(
    agent: str, directory: Path, *, refresh: bool = False
) -> RunOutcome | None:
    """Report preparation status and rebuild a stale agent context if needed."""
    chat = directory / "chat.py"
    if not chat.is_file():
        if (directory / "run.py").is_file():
            safe_print(
                f"[prep] {agent} has no interactive preparation entry point; "
                "continuing with its standalone run.py"
            )
            return None
        safe_print(f"[!!] {agent} entry point not found: {directory}")
        return RunOutcome(agent, [], 2, 0.0)
    status_command = [python_executable(), "-X", "utf8", str(chat), "--prep-status"]
    try:
        status = subprocess.run(
            status_command,
            cwd=str(directory),
            env=agent_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        safe_print(f"[!!] could not check {agent} preparation: {exc}")
        return RunOutcome(agent, status_command, 2, 0.0)

    try:
        payload = json.loads(status.stdout.strip() or "{}")
    except json.JSONDecodeError:
        payload = {}
    if status.returncode not in (0, 1) or payload.get("error"):
        detail = payload.get("error") or status.stderr.strip() or status.stdout.strip()
        safe_print(f"[!!] could not check {agent} preparation: {detail}")
        return RunOutcome(agent, status_command, status.returncode or 2, 0.0)

    reasons = payload.get("reasons") or []
    if payload.get("ready") and not refresh:
        safe_print(
            f"[ready] {agent} preparation is current "
            f"(prepared {payload.get('prepared_at') or 'previously'})"
        )
        return None

    if refresh and payload.get("ready"):
        safe_print(f"[refresh] {agent}: forced preparation requested")
    else:
        safe_print(f"[outdated] {agent}: " + "; ".join(map(str, reasons)))
    command = [python_executable(), "-X", "utf8", "chat.py", "--prep-only"]
    if refresh:
        command.append("--refresh")
    code, seconds, changed, output = _run(
        agent,
        command,
        directory,
        title=f"{agent} — refresh preparation",
    )
    return RunOutcome(agent, command, code, seconds, changed, output=output)


def tailor(
    posting: Path,
    *,
    letter_only: bool = False,
    extra: Sequence[str] = (),
) -> RunOutcome:
    """Run ``agent_tailer/run.py`` on one posting file (documents are its call)."""
    preparation = _ensure_agent_context("agent_tailer", TAILER_DIR)
    if preparation is not None and not preparation.ok:
        return preparation
    command = [python_executable(), "run.py", "--posting", str(posting)]
    if letter_only:
        command.append("--letter-only")
    command.extend(extra)
    code, seconds, changed, output = _run(
        "agent_tailer",
        command,
        TAILER_DIR,
        title="agent_tailer — CV + cover letter" if not letter_only else "agent_tailer — cover letter only",
    )
    return RunOutcome("agent_tailer", list(command), code, seconds, changed, output=output)


def note(
    posting: Path,
    *,
    applied: bool = False,
    today: str | None = None,
    update: bool = False,
    update_if_exists: bool = False,
    status: str = "",
    applied_date: str = "",
    extra: Sequence[str] = (),
) -> RunOutcome:
    """Run ``agent_jobnote/run.py``.

    ``applied=True`` passes ``--cover-letter``: the agent copies the current
    master letter into the note and records ``status: applied`` with the
    submission date.  Only use it when the letter was actually sent.

    ``update=True`` passes ``--update``: the agent may rewrite the note that
    already covers this posting instead of refusing with ``EXISTS``.
    """
    preparation = _ensure_agent_context("agent_jobnote", JOBNOTE_DIR)
    if preparation is not None and not preparation.ok:
        return preparation
    command = [python_executable(), "run.py", "--posting", str(posting)]
    if applied:
        command.append("--cover-letter")
    if update:
        command.append("--update")
    if update_if_exists:
        command.append("--update-if-exists")
    if status:
        command.extend(["--status", status])
    if applied_date:
        command.extend(["--applied-date", applied_date])
    if today:
        command.extend(["--today", today])
    command.extend(extra)
    code, seconds, changed, output = _run(
        "agent_jobnote",
        command,
        JOBNOTE_DIR,
        title=(
            "agent_jobnote — vault note"
            + (" (applied)" if applied else "")
            + (" (update)" if update else "")
            + (" (update if exists)" if update_if_exists else "")
        ),
    )
    return RunOutcome("agent_jobnote", list(command), code, seconds, changed, output=output)


def note_status_options() -> tuple[str, ...]:
    """Read the status choices from the job-note template itself."""
    template_path = (
        VAULT_ROOT
        / "00 - System"
        / "Templates"
        / "Opportunity - Job or Internship.md"
    )
    try:
        content = template_path.read_text(encoding="utf-8")
    except OSError:
        return (
            "researching", "preparing", "applied", "waiting", "interview",
            "offer", "rejected", "expired", "closed", "withdrawn",
        )
    match = re.search(r"(?m)^status:\s*\{\{VALUE:([^}|]+)", content)
    if not match:
        return ()
    return tuple(item.strip() for item in match.group(1).split(",") if item.strip())


# --------------------------------------------------------------------------- #
# Duplicate check: ask agent_jobnote, do not re-implement its matcher
# --------------------------------------------------------------------------- #
def find_existing(posting: str, *, timeout: float = 20.0) -> dict[str, Any] | None:
    """The note that already covers this posting, according to agent_jobnote.

    Calls ``run.py --match - --json`` (read-only, no model, no writes) and
    returns the *strong* match payload, or ``None``.  Any failure returns
    ``None``: a broken probe must never block the review.
    """
    try:
        payload = check_existing(posting, timeout=timeout)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return None
    match = payload.get("match") if payload.get("strong") else None
    return match if isinstance(match, dict) else None


def check_existing(posting: str, *, timeout: float = 20.0) -> dict[str, Any]:
    """Run jobnote's read-only matcher and return its full JSON result.

    Raises on probe failures so the web check never confuses an unavailable
    matcher with a confirmed "not documented" result.
    """
    if not posting.strip():
        raise ValueError("The posting text is empty.")
    command = [python_executable(), "run.py", "--match", "-", "--json"]
    try:
        completed = subprocess.run(
            command,
            cwd=str(JOBNOTE_DIR),
            input=posting,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=agent_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not run the jobnote matcher: {exc}") from exc

    text = (completed.stdout or "").strip()
    start = text.find("{")
    if start < 0:
        detail = (completed.stderr or completed.stdout or "No JSON result returned.").strip()
        raise RuntimeError(f"Jobnote check failed: {detail}")
    try:
        payload, _end = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        raise RuntimeError("Jobnote check returned invalid JSON.")
    if not isinstance(payload, dict):
        raise RuntimeError("Jobnote check returned an invalid result.")
    if completed.returncode not in {0, 3}:
        detail = (completed.stderr or completed.stdout or "Unknown matcher error.").strip()
        raise RuntimeError(f"Jobnote check failed (exit {completed.returncode}): {detail}")
    if bool(payload.get("strong")) != (completed.returncode == 3):
        raise RuntimeError("Jobnote check returned an inconsistent match result.")
    return payload


_EXISTS_LINE = re.compile(r"^(?:EXISTS\s*-\s*|DUPLICATE:\s*)(.+?)\s*$")


def duplicate_path(outcome: RunOutcome) -> str | None:
    """The path agent_jobnote reported as an existing note, if it did.

    A run that wrote a note has a changed file; callers should only consult this
    when nothing was written.  ``DUPLICATE: NONE`` is not a path.
    """
    for line in outcome.output:
        match = _EXISTS_LINE.match(line.strip())
        if not match:
            continue
        path = match.group(1).strip()
        if path and path.upper() != "NONE":
            return path
    return None


# --------------------------------------------------------------------------- #
# Small state file: what has already been handed to the agents
# --------------------------------------------------------------------------- #
def state_key(row: Mapping[str, Any]) -> str:
    return f"{row['chat_id']}:{row['message_id']}"


def load_state() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: Mapping[str, dict[str, Any]]) -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def record(key: str, **fields: Any) -> dict[str, dict[str, Any]]:
    state = load_state()
    entry = dict(state.get(key) or {})
    entry.update(fields)
    entry["updated_at"] = datetime.now().isoformat(timespec="seconds")
    state[key] = entry
    save_state(state)
    return state


def entry_for(key: str) -> dict[str, Any]:
    return load_state().get(key) or {}


def badge(entry: Mapping[str, Any]) -> str:
    """Short marker for the review line."""
    if not entry:
        return ""
    parts: list[str] = []
    if entry.get("note"):
        parts.append("noted")
    if entry.get("duplicate"):
        parts.append("in vault")
    if entry.get("applied"):
        parts.append("applied")
    if entry.get("tailored"):
        parts.append("tailored")
    return ("  [" + ", ".join(parts) + "]") if parts else ""


# --------------------------------------------------------------------------- #
# Interactive helpers shared by --review and the one-shot commands
# --------------------------------------------------------------------------- #
def describe_health(config: AppConfig | None = None) -> None:
    safe_print(f"vault        {VAULT_ROOT}")
    safe_print(f"agent_tailer {TAILER_DIR}  {'ok' if (TAILER_DIR / 'run.py').is_file() else 'MISSING'}")
    safe_print(f"agent_jobnote {JOBNOTE_DIR}  {'ok' if (JOBNOTE_DIR / 'run.py').is_file() else 'MISSING'}")
    safe_print(f"python       {python_executable()}")
    safe_print(f"inbox        {INBOX_DIR}")
    safe_print(f"state        {STATE_FILE}  ({len(load_state())} job(s))")
    endpoint = os.environ.get("LLAMA_SERVER_URL") or DEFAULT_ENDPOINT
    ok, detail = server_reachable(endpoint)
    safe_print(("llama-server  " if ok else "llama-server  [!!] ") + detail)
    if not ok:
        port = urlparse(endpoint).port or 1234
        safe_print(
            "  start it with: llama-server -m models/<model>.gguf "
            f"-c <context-size> --port {port} --jinja"
        )
    if config is not None and config.ai_filter.enabled:
        ai_endpoint = config.ai_filter.endpoint
        ai_ok, ai_detail = server_reachable(ai_endpoint)
        safe_print(("AI classifier " if ai_ok else "AI classifier [!!] ") + ai_detail)
        if not ai_ok:
            port = urlparse(ai_endpoint).port or 1235
            safe_print(
                "  start it with: llama-server -m models/<model>.gguf "
                f"-c <context-from-prepare> --port {port} --jinja"
            )


def prepare_agents(config: AppConfig, *, refresh: bool = False) -> int:
    """Prepare the classifier, tailor agent, and note agent before job work."""
    from .ai_filter import inspect_filter

    safe_print("Preparing agent_filter_jobs profile and current matching rules...")
    failures = 0
    try:
        flt, old, reasons = inspect_filter(
            config.ai_filter, config.filters, config.config_path
        )
        if refresh or reasons:
            if refresh and not reasons:
                reasons = ["forced by --refresh-agents"]
            safe_print("[outdated] agent_filter_jobs: " + "; ".join(reasons))
            snapshot = flt.prepare(force=refresh)
            safe_print("[ready] agent_filter_jobs profile refreshed with current rules")
        else:
            snapshot = old
            flt.snapshot = old
            safe_print("[ready] agent_filter_jobs preparation is current")
        assert snapshot is not None
        try:
            system_tokens = flt.client.tokenize_count(snapshot.system_prompt)
            count_source = "llama-server tokenizer"
        except Exception as exc:  # noqa: BLE001 - profile prep works offline
            system_tokens = snapshot.approx_tokens
            count_source = f"estimate; tokenizer unavailable ({exc})"
        posting_tokens = flt.settings.posting_chars
        request_tokens = system_tokens + posting_tokens + flt.settings.max_tokens
        recommended = int(-(-(request_tokens * 1.25) // 256) * 256)
        safe_print(
            f"  {len(snapshot.sources)} profile files; "
            f"system prompt ~{system_tokens} tokens ({count_source}); "
            f"recommended server context -c {recommended}"
        )
        if config.ai_filter.enabled:
            ok, detail = flt.client.health()
            if not ok:
                port = urlparse(config.ai_filter.endpoint).port or 1235
                safe_print(
                    f"[!!] AI classification server is not reachable at "
                    f"{config.ai_filter.endpoint}: {detail}"
                )
                safe_print(
                    "     start it with: llama-server -m models/<model>.gguf "
                    f"-c {recommended} --port {port} --jinja"
                )
    except Exception as exc:  # noqa: BLE001 - report preparation failures cleanly
        safe_print(f"[!!] agent_filter_jobs preparation failed: {exc}")
        failures += 1

    for name, directory in (
        ("agent_tailer", TAILER_DIR),
        ("agent_jobnote", JOBNOTE_DIR),
    ):
        result = _ensure_agent_context(name, directory, refresh=refresh)
        if result is not None and not result.ok:
            failures += 1

    if failures:
        safe_print(f"[!!] preparation check completed with {failures} failure(s).")
        return 2
    safe_print("All three agent preparations are current.")
    return 0


def read_pasted(first_line: str = "") -> str:
    """Read a multi-line posting from stdin until an EOF marker."""
    safe_print("  paste the posting, then a line containing only  EOF")
    lines: list[str] = [first_line] if first_line else []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip().upper() in _EOF_LINES:
            break
        lines.append(line)
    return clean_posting("\n".join(lines))


def confirm(prompt: str, *, default: bool = True) -> bool:
    suffix = " [Y/n] " if default else " [y/N] "
    answer = input(prompt + suffix).strip().lower()
    if not answer:
        return default
    return answer in {"y", "yes"}


def choose_note_mode(default: str = "research") -> str:
    """Ask what to do in the vault. Returns ``applied`` / ``research`` / ``skip``."""
    safe_print("")
    safe_print("  Job note:  [a] applied (letter copied, status=applied)")
    safe_print("             [r] research only (empty letter, status=researching)")
    safe_print("             [s] skip")
    answer = input(f"  choice [{default[0]}] ").strip().lower()
    if not answer:
        return default
    if answer in {"a", "applied", "y", "yes"}:
        return "applied"
    if answer in {"s", "skip", "n", "no"}:
        return "skip"
    return "research"
