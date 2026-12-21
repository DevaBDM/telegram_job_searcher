"""Hand one reviewed post to the two local agents.

This module is a thin bridge, on purpose:

* the Telegram side already knows **which** post is interesting (``--review``);
* ``agent_tailer`` decides **what** the CV and cover letter look like;
* ``agent_jobnote`` decides **what** the vault note looks like.

The agents own document content and note creation. This bridge writes the post
text, calls their one-shot entry points, streams their output, and files a
finished tailored set under its job identity so the next task can reuse the
agent's working paths without replacing the previous application files.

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
import shutil
import subprocess
import sys
import threading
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

# Guard shared files written while a tailor run and a note run overlap.
_STATE_LOCK = threading.RLock()
_INBOX_LOCK = threading.Lock()
CV_PDF = CAREER_DIR / "documents" / "pdf" / "CV_Dawit_Berhan.pdf"
CV_TEX = CAREER_DIR / "documents" / "CV" / "CV_Dawit_Berhan.tex"
LETTER = CAREER_DIR / "documents" / "CoverLetters" / "cover_letter_Dawit_Berhan.md"
LETTER_TEX = CAREER_DIR / "documents" / "CoverLetters" / "cover_letter_Dawit_Berhan.tex"
LETTER_PDF = CAREER_DIR / "documents" / "pdf" / "cover_letter_Dawit_Berhan.pdf"
ARCHIVE_DIR = CAREER_DIR / "documents" / "archive"
SPECIFIC_CV_DIR = CAREER_DIR / "documents" / "CV" / "specific"
SPECIFIC_LETTER_DIR = CAREER_DIR / "documents" / "CoverLetters" / "specific"
SPECIFIC_PDF_DIR = CAREER_DIR / "documents" / "pdf" / "specific"

DEFAULT_ENDPOINT = "http://127.0.0.1:1234/v1"
GENERIC_ROLE_NAMES = {
    "job summary", "job description", "job vacancy", "vacancy announcement",
    "job opening", "job category", "career opportunity", "position summary", "role summary",
    "engineering", "electrical engineering", "computer science", "information technology",
    "unknown role",
}
GENERIC_ORGANIZATION_NAMES = {
    "unknown", "unknown organization", "unknown employer", "not specified",
    "n/a", "none", "organization", "company", "private client", "confidential",
    "hiring manager", "the company", "your company",
}
_GENERIC_TITLE = re.compile(
    r"^(?:job|job vacancy|vacancy|career opportunity|we are hiring|hiring|"
    r"now hiring|multiple positions|various positions|job announcement|"
    r"job summary|job description|vacancy announcement)$",
    re.IGNORECASE,
)
_COMPANY_SUFFIX_WORDS = {"plc", "ltd", "llc", "inc", "co", "corp", "the", "and", "of"}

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
    env["PYTHONUNBUFFERED"] = "1"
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
    with _INBOX_LOCK:
        path = INBOX_DIR / f"{base}.md"
        counter = 2
        while True:
            try:
                with path.open("x", encoding="utf-8") as handle:
                    handle.write(body)
                return path
            except FileExistsError:
                path = INBOX_DIR / f"{base}-{counter}.md"
                counter += 1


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


def snapshot_artifacts(scope: str = "all") -> dict[Path, float]:
    """Modification times of what agents can produce.

    ``scope`` keeps concurrent agents from seeing each other's files:
    ``"tailor"`` watches letters and CVs, ``"note"`` watches vault notes, and
    ``"all"`` watches everything.
    """
    seen: dict[Path, float] = {}
    if scope in {"all", "tailor"}:
        for path in (LETTER, LETTER_TEX, LETTER_PDF, CV_TEX, CV_PDF):
            try:
                seen[path] = path.stat().st_mtime
            except OSError:
                continue
    if scope in {"all", "note"} and NOTES_DIR.is_dir():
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


def _posting_without_provenance(posting: str) -> str:
    return "\n".join(
        line for line in posting.splitlines()
        if not re.match(r"(?i)^\s*(?:Posting|Channel|Posted):\s*", line)
    ).strip()


def _fallback_application_identity(posting: str) -> tuple[str, str]:
    text = _posting_without_provenance(posting)
    role = ""
    organization = ""
    for line in text.splitlines()[:30]:
        cleaned = line.strip().lstrip("#*-• ").strip()
        if not cleaned:
            continue
        if re.match(
            r"(?i)^(?:job\s+category|education\s+level|field\s+of\s+study|"
            r"minimum\s+experience|minimum\s+gpa|coc\s+required|employment\s+type|"
            r"grade|salary\s+range|quantity|opening\s+date|closing\s+date|"
            r"description|competency)\s*:?",
            cleaned,
        ):
            continue
        title = re.match(
            r"(?i)^(?:job\s+title|position\s+title|vacancy\s+title|position|role|vacancy|title)\s*[:\-]\s*(.+)$",
            cleaned,
        )
        employer = re.match(
            r"(?i)^(?:organization|organisation|company(?:\s+name)?|employer(?:\s+name)?|"
            r"hiring\s+(?:organization|organisation|company))\s*[:\-]\s*(.+)$",
            cleaned,
        )
        if title and not role:
            role = title.group(1).strip()
        elif employer and not organization:
            organization = employer.group(1).strip()
    if not role:
        # Many sources prepend a generic heading such as "Job Summary" and
        # put the actual role in the first sentence instead of a title field.
        intro = re.search(
            r"\b(?:seeking|hiring|recruiting|looking for)\b[^.\n]{0,140}?"
            r"\b([A-Z][A-Za-z0-9/&()+'.-]*(?:\s+[A-Z][A-Za-z0-9/&()+'.-]*){0,5})"
            r"\s+to\s+(?:join|work|fill|support)\b",
            text,
        )
        if intro:
            role = intro.group(1).strip()
    if not organization:
        # Distinguish the actual hiring subsidiary from a parent or posting
        # company, e.g. "Our sister company, Asku PLC, is seeking...".
        employer = re.search(
            r"(?i)\b(?:sister\s+company|subsidiary|affiliate)\s*[, :]\s*"
            r"([A-Z][A-Za-z0-9&.'’-]*(?:\s+[A-Z][A-Za-z0-9&.'’-]*){0,5})\s*[, ]+"
            r"(?:is|are)\s+(?:seeking|hiring|recruiting|looking\s+for)\b",
            text,
        )
        if employer:
            organization = employer.group(1).strip(" ,")
    if not organization:
        # Company names are often mentioned as the employer's app or service
        # even when a scraped post has no explicit Company: label.
        brand = re.search(
            r"\b(?:the\s+)?([A-Z][A-Za-z0-9&.'’-]{1,40})\s+mobile\s+app\b|"
            r"\b([A-Z][A-Za-z0-9&.'’-]{1,40})(?:'s|’s)\s+"
            r"(?:mobile\s+)?(?:app|brand|service|operations)\b",
            text,
        )
        if brand:
            organization = next((part for part in brand.groups() if part), "")
    if not organization:
        # Some job channels identify the employer only with a descriptive
        # hashtag, such as #ethiopian_construction_works_corporation.
        for hashtag in re.findall(r"#([A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+)", text):
            words = hashtag.replace("_", " ").split()
            if words[-1].casefold() in {
                "corporation", "corp", "plc", "company", "enterprise", "foundation",
                "bank", "university", "hospital", "agency", "institute", "group",
                "trading", "manufacturing", "industries", "industry", "authority",
            }:
                organization = " ".join(word.capitalize() for word in words)
                break
    if not role:
        role = next(
            (
                line.strip().lstrip("#*-• ").strip()
                for line in text.splitlines()
                if line.strip()
                and line.strip().casefold() not in GENERIC_ROLE_NAMES
                and not _is_generic_heading(line)
            ),
            "Unknown role",
        )
    return role, organization or "Unknown organization"


def _is_generic_heading(line: str) -> bool:
    """True if a line is a generic boilerplate heading, not a real job title."""
    cleaned = line.strip().strip(" -*_#\t").strip()
    if not cleaned or len(cleaned) > 120:
        return True
    if _GENERIC_TITLE.fullmatch(cleaned):
        return True
    # Things like "Job Summary", "Vacancy Announcement", "About the Organization"
    if re.search(
        r"\b(?:job\s+summary|vacancy\s+announcement|about\s+the\s+organization|"
        r"job\s+description|position\s+summary|role\s+summary|career\s+opportunity|"
        r"job\s+opening|job\s+category|employment\s+type|minimum\s+experience|"
        r"minimum\s+gpa|coc\s+required|grade|salary\s+range|quantity|opening\s+date|"
        r"closing\s+date|description|competency|educational\s+level|field\s+of\s+study)\b",
        cleaned, re.IGNORECASE,
    ):
        return True
    return False


def local_chat_completion(
    messages: Sequence[Mapping[str, str]],
    *,
    max_tokens: int = 400,
    timeout: float = 60.0,
) -> str:
    """Ask the local OpenAI-compatible server and return the message content.

    Reasoning models such as Qwen3 spend their token budget on hidden reasoning
    before writing the answer.  With a small ``max_tokens`` the visible content
    is empty or a truncated JSON object, so thinking is disabled for these
    short structured tasks.  If a model ignores that setting and the response
    is cut off, retry once with a larger budget.
    """
    endpoint = (os.environ.get("LLAMA_SERVER_URL") or DEFAULT_ENDPOINT).rstrip("/")
    model = os.environ.get("LLAMA_SERVER_MODEL", "local")
    api_key = os.environ.get("LLAMA_SERVER_API_KEY", "")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    last_content = ""
    for budget in (max_tokens, max(max_tokens * 4, 1600)):
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": budget,
            "reasoning_effort": "none",
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": list(messages),
        }
        request = urllib.request.Request(
            endpoint + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8", errors="replace"))
            choice = result["choices"][0]
            content = str(choice["message"]["content"])
        except (OSError, ValueError, KeyError, IndexError, TypeError, urllib.error.URLError):
            return last_content
        last_content = content
        if content.strip() and choice.get("finish_reason") != "length":
            return content
    return last_content


def identify_application(
    posting: str, *, identity_context: str = "", timeout: float = 25.0
) -> tuple[str, str, str]:
    """Extract an exact role and employer for filing tailored outputs.

    The local model (llama-server) is tried first because it understands context
    and consistently gets the role/organization right.  Heuristic labelling is
    only the fallback when the model is unavailable or returns empty/generic
    values.  The result is used to name files under the ``specific`` folders.
    """
    clean = _posting_without_provenance(posting)
    context = _posting_without_provenance(identity_context) if identity_context.strip() else ""

    # ---- 1. Try the local model first (most accurate) ----
    model_role, model_org = "", ""
    messages = [
        {
            "role": "system",
            "content": (
                "Extract the exact job title and hiring organization from the job posting. "
                "Return only a JSON object with string fields role and organization. "
                "Use empty strings when the posting does not state a value. Do not use a "
                "Telegram channel, staffing agency, or source name as the employer unless "
                "the posting identifies it as the hiring organization. Never invent details."
            ),
        },
        {
            "role": "user",
            "content": (
                clean[:16000]
                + ("\n\nOriginal saved Telegram post for title/employer identification:\n" + context[:8000]
                   if context else "")
            ),
        },
    ]
    valid_model_role = False
    valid_model_org = False
    try:
        content = local_chat_completion(messages, max_tokens=300, timeout=timeout)
        start = content.find("{")
        if start >= 0:
            extracted, _end = json.JSONDecoder().raw_decode(content[start:])
            model_role = str(extracted.get("role") or "").strip()
            model_org = str(extracted.get("organization") or "").strip()

        def normalize_token(token: str) -> str:
            token = token.casefold()
            if len(token) > 4 and token.endswith("ies"):
                return token[:-3] + "y"
            if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
                return token[:-1]
            return token

        posting_words = {
            normalize_token(word)
            for word in re.findall(r"\w+", clean, flags=re.UNICODE)
        }
        if context:
            posting_words.update(
                normalize_token(word)
                for word in re.findall(r"\w+", context, flags=re.UNICODE)
            )

        def supported(value: str) -> bool:
            words = {
                normalize_token(word)
                for word in re.findall(r"\w+", value, flags=re.UNICODE)
            }
            if not words:
                return False
            extra = words - posting_words - _COMPANY_SUFFIX_WORDS
            if not extra:
                return True
            overlap = words & posting_words
            return bool(overlap) and len(overlap) >= max(1, int(len(words) * 0.6))

        valid_model_role = (
            bool(model_role)
            and supported(model_role)
            and model_role.casefold().strip(" .:-") not in GENERIC_ROLE_NAMES
            and not _is_generic_heading(model_role)
        )
        valid_model_org = (
            bool(model_org)
            and supported(model_org)
            and model_org.casefold().strip(" .:-") not in GENERIC_ORGANIZATION_NAMES
        )
    except (OSError, ValueError, KeyError, IndexError, TypeError, urllib.error.URLError):
        valid_model_role = False
        valid_model_org = False

    # ---- 2. Fallback heuristics (labelled lines, then first useful line) ----
    fallback_role, fallback_org = _fallback_application_identity(clean)
    ctx_role, ctx_org = _fallback_application_identity(context) if context else ("", "")
    if (
        not fallback_role
        or fallback_role.casefold().strip(" .:-") in GENERIC_ROLE_NAMES
        or _is_generic_heading(fallback_role)
    ) and ctx_role:
        fallback_role = ctx_role
    if (
        not fallback_org
        or fallback_org.casefold().strip(" .:-") in GENERIC_ORGANIZATION_NAMES
    ) and ctx_org:
        fallback_org = ctx_org

    # ---- 3. Combine field-by-field: model wins when valid, otherwise fallback ----
    role = model_role if valid_model_role else fallback_role
    organization = model_org if valid_model_org else fallback_org
    if valid_model_role and valid_model_org:
        source = "local model"
    elif valid_model_role or valid_model_org:
        source = "local model + posting fallback"
    else:
        source = "posting fallback"

    if role or organization:
        return role or "Unknown role", organization or "Unknown organization", source

    return "Unknown role", "Unknown organization", "posting fallback"


def _filename_part(value: str, *, limit: int = 100) -> str:
    value = value.replace("&", " and ")
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    value = value[:limit].strip(" .")
    return value or "Unknown"


def _is_unknown_role(value: str) -> bool:
    cleaned = (value or "").casefold().strip(" .:-")
    return not cleaned or cleaned in GENERIC_ROLE_NAMES or _is_generic_heading(value)


def _is_unknown_org(value: str) -> bool:
    cleaned = (value or "").casefold().strip(" .:-")
    return not cleaned or cleaned in GENERIC_ORGANIZATION_NAMES


def _identity_from_generated_text(text: str) -> tuple[str, str]:
    """Pull role/employer from a tailored CV TARGET line or cover-letter opening."""
    role, organization = "", ""
    target = re.search(r"(?im)^%%\s*TARGET:\s*(.+)$", text)
    if target:
        value = re.sub(r"\s+", " ", target.group(1)).strip()
        if " - " in value:
            left, right = value.rsplit(" - ", 1)
            role, organization = left.strip(), right.strip()
        elif value:
            role = value
    if not organization:
        opening = text[:2000]
        match = re.search(
            r"(?is)\b(?:applying for|application for)\b.{0,160}?\b"
            r"(?:role|position|vacancy|opening)\s+at\s+"
            r"((?:the\s+)?[A-Z][^\n.,]{1,80})",
            opening,
        )
        if match:
            organization = match.group(1).strip()
    organization = re.sub(r"^the\s+", "", organization, flags=re.IGNORECASE).strip(" .")
    if _is_unknown_org(organization) or len(organization) > 80:
        organization = ""
    if role and _is_unknown_role(role):
        role = ""
    return role, organization


def _identity_from_generated_files(paths: Sequence[Path]) -> tuple[str, str]:
    role, organization = "", ""
    for path in paths:
        if not path.is_file() or path.suffix.lower() not in {".md", ".tex", ".txt"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        found_role, found_org = _identity_from_generated_text(text)
        if found_role and not role:
            role = found_role
        if found_org and not organization:
            organization = found_org
        if role and organization:
            break
    return role, organization


def application_identity(artifacts: Sequence[str], posting: str = "") -> tuple[str, str]:
    """Best role and organization for naming a job's application files.

    Prefers the tailored generated documents (their TARGET line or
    cover-letter opening), falling back to the saved posting's heuristic
    identity when the documents don't reveal both values.  Never calls a model
    and never raises.
    """
    resolved: list[Path] = []
    for item in artifacts:
        source = Path(str(item)).expanduser()
        if not source.is_absolute():
            source = VAULT_ROOT / source
        resolved.append(source)
    role, organization = _identity_from_generated_files(resolved)
    if (not role or _is_unknown_role(role) or not organization or _is_unknown_org(organization)) and posting.strip():
        fallback_role, fallback_org = _fallback_application_identity(posting)
        if (not role or _is_unknown_role(role)) and not _is_unknown_role(fallback_role):
            role = fallback_role
        if (not organization or _is_unknown_org(organization)) and not _is_unknown_org(fallback_org):
            organization = fallback_org
    return role or "Unknown role", organization or "Unknown organization"


_TAILORED_NAME = re.compile(
    r"^(?P<stem>.+?)(?: \((?P<number>\d+)\))?(?: \(PDF letter\))?\.[^.]+$"
)


def find_tailored_files(
    posting: str, artifacts: Sequence[str] = ()
) -> tuple[list[str], str, str]:
    """Find tailored files that already exist for this job.

    Checks the artifacts recorded for the job plus the per-application
    ``specific`` folders for files named after the job identity (including
    numbered sets such as ``Role — Org (2).pdf``).  Read-only: never writes,
    never calls a model.
    """
    role, organization = application_identity(artifacts, posting)
    found: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        try:
            resolved = path.resolve()
        except OSError:
            return
        if resolved in seen or not resolved.is_file():
            return
        seen.add(resolved)
        found.append(resolved)

    for item in artifacts:
        candidate = Path(str(item)).expanduser()
        if not candidate.is_absolute():
            candidate = VAULT_ROOT / candidate
        add(candidate)

    if not _is_unknown_role(role) and not _is_unknown_org(organization):
        stem = f"{_filename_part(role)} — {_filename_part(organization)}"
        wanted = stem.casefold()
        for directory in (SPECIFIC_CV_DIR, SPECIFIC_LETTER_DIR, SPECIFIC_PDF_DIR):
            if not directory.is_dir():
                continue
            for path in sorted(directory.iterdir(), key=lambda item: item.name.casefold()):
                if not path.is_file():
                    continue
                match = _TAILORED_NAME.match(path.name)
                if match and match.group("stem").casefold() == wanted:
                    add(path)

    found.sort(key=lambda item: (rel(item.parent), item.name.casefold()))
    return [rel(path) for path in found], role, organization


def delete_tailored_files(paths: Sequence[str]) -> list[str]:
    """Delete the tailored files chosen for replacement.

    Only files inside the per-application ``specific`` folders are removed;
    anything else is ignored.  Returns the vault-relative paths deleted.
    """
    allowed = [SPECIFIC_CV_DIR.resolve(), SPECIFIC_LETTER_DIR.resolve(), SPECIFIC_PDF_DIR.resolve()]
    deleted: list[str] = []
    for item in paths:
        candidate = Path(str(item)).expanduser()
        if not candidate.is_absolute():
            candidate = VAULT_ROOT / candidate
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not resolved.is_file():
            continue
        if not any(resolved.parent == directory for directory in allowed):
            continue
        try:
            resolved.unlink()
        except OSError:
            continue
        deleted.append(rel(resolved))
    return deleted


def archive_tailored_outputs(
    posting: str,
    changed: Sequence[str],
    *,
    letter_only: bool = False,
    identity_context: str = "",
    gen_email_letter: bool = True,
    gen_pdf_letter: bool = True,
    gen_cv: bool = True,
) -> tuple[list[str], str, str, str]:
    """Move this run's generated files into per-application ``specific`` folders.

    The tailoring agent continues to write its normal working files. This bridge
    moves only files changed by the just-finished run and rolls back if a move
    fails, so the next queued run can safely reuse the working paths.
    """
    specs = []
    if gen_email_letter:
        specs.append((LETTER, SPECIFIC_LETTER_DIR, ""))
    if gen_pdf_letter:
        specs.extend([
            (LETTER_TEX, SPECIFIC_LETTER_DIR, " (PDF letter)"),
            (LETTER_PDF, SPECIFIC_PDF_DIR, " (PDF letter)"),
        ])
    if gen_cv:
        specs.extend([
            (CV_TEX, SPECIFIC_CV_DIR, ""),
            (CV_PDF, SPECIFIC_PDF_DIR, ""),
        ])

    changed_paths: set[Path] = set()
    generated_files: list[Path] = []
    for item in changed:
        source = Path(item).expanduser()
        if not source.is_absolute():
            source = VAULT_ROOT / source
        resolved = source.resolve()
        changed_paths.add(resolved)
        if resolved.is_file():
            generated_files.append(resolved)

    # The tailer model already read the posting and wrote the cover letter,
    # which names the role and hiring organization in its opening/TARGET line.
    # Prefer that over a separate guess; fall back to identify_application only
    # when the generated files don't reveal it.
    gen_role, gen_org = _identity_from_generated_files(generated_files)
    role, organization, identity_source = "", "", ""
    used_generated = bool(gen_role or gen_org)
    if gen_role:
        role = gen_role
    if gen_org:
        organization = gen_org
    if not role or not organization:
        fallback_role, fallback_org, fallback_source = identify_application(
            posting, identity_context=identity_context
        )
        if not role:
            role = fallback_role
        if not organization:
            organization = fallback_org
        if not identity_source:
            identity_source = fallback_source
    if used_generated:
        identity_source = (
            "generated documents"
            if not identity_source or identity_source in {"posting fallback", "heuristics"}
            else f"{identity_source} + generated documents"
        )
    if _is_unknown_org(organization) and gen_org:
        organization = gen_org
    if _is_unknown_role(role) and gen_role:
        role = gen_role

    stem = f"{_filename_part(role)} — {_filename_part(organization)}"
    selected = [
        (source, directory, extra)
        for source, directory, extra in specs
        if source.resolve() in changed_paths and source.is_file()
    ]
    if not selected:
        raise RuntimeError("Tailoring finished without any changed CV or cover-letter files to file.")

    suffix = 1
    while True:
        candidate = stem if suffix == 1 else f"{stem} ({suffix})"
        destinations = [
            directory / f"{candidate}{extra}{source.suffix}"
            for source, directory, extra in selected
        ]
        if not any(path.exists() for path in destinations):
            break
        suffix += 1

    moved: list[tuple[Path, Path]] = []
    try:
        for (source, _directory, _extra), destination in zip(selected, destinations):
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(destination))
            moved.append((source, destination))
    except OSError as exc:
        for source, destination in reversed(moved):
            try:
                source.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(destination), str(source))
            except OSError:
                pass
        raise RuntimeError(f"Could not file the tailored outputs: {exc}") from exc

    return [rel(destination) for _source, destination in moved], role, organization, identity_source


def rel(path: Path) -> str:
    """Path relative to the vault root, or the absolute path when outside it."""
    try:
        return path.relative_to(VAULT_ROOT).as_posix()
    except ValueError:
        return str(path)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# Cleaning the specific folders
# --------------------------------------------------------------------------- #
def clean_specific_folders() -> list[str]:
    """Delete every file under CV/specific, CoverLetters/specific and pdf/specific.

    Returns the vault-relative paths of deleted files. Safe to call repeatedly.
    """
    deleted: list[str] = []
    for directory in (SPECIFIC_CV_DIR, SPECIFIC_LETTER_DIR, SPECIFIC_PDF_DIR):
        if not directory.is_dir():
            continue
        for item in sorted(directory.iterdir()):
            if item.is_file() or item.is_symlink():
                try:
                    item.unlink()
                    deleted.append(rel(item))
                except OSError:
                    pass
    return deleted


def clean_artifact(relative_path: str) -> bool:
    """Delete a single artifact file (must be inside the vault)."""
    candidate = Path(relative_path).expanduser()
    if not candidate.is_absolute():
        candidate = VAULT_ROOT / candidate
    try:
        target = candidate.resolve(strict=True)
    except OSError:
        return False
    vault_root = VAULT_ROOT.resolve()
    if vault_root not in target.parents or not target.is_file():
        return False
    try:
        target.unlink()
        return True
    except OSError:
        return False


def _vault_file(value: Any) -> Path | None:
    """Resolve a stored path to an existing file inside the vault, or None."""
    if not value:
        return None
    candidate = Path(str(value)).expanduser()
    if not candidate.is_absolute():
        candidate = VAULT_ROOT / candidate
    try:
        target = candidate.resolve(strict=True)
    except OSError:
        return None
    try:
        target.relative_to(VAULT_ROOT.resolve())
    except ValueError:
        return None
    return target if target.is_file() else None


def _delete_vault_files(candidates: Sequence[Any]) -> list[str]:
    """Unlink existing vault files, ignoring duplicates and outside paths."""
    deleted: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        value = str(item)
        if not value or value in seen:
            continue
        seen.add(value)
        target = _vault_file(value)
        if target is None:
            continue
        try:
            target.unlink()
            deleted.append(rel(target))
        except OSError:
            pass
    return deleted


def clean_generated_for_entry(entry: Mapping[str, Any]) -> list[str]:
    """Delete every file generated for one saved job.

    That covers the tailored documents (``artifacts``), the job note and the
    stored posting text. ``duplicate`` is left alone because it points at an
    existing note that belongs to another post. Paths outside the vault are
    ignored. Returns the vault-relative paths that were deleted.
    """
    candidates: list[str] = []
    artifacts = entry.get("artifacts") or []
    if isinstance(artifacts, (list, tuple)):
        candidates.extend(str(item) for item in artifacts)
    for field in ("note", "posting"):
        value = entry.get(field)
        if value:
            candidates.append(str(value))
    return _delete_vault_files(candidates)


def clean_artifacts_for_entry(entry: Mapping[str, Any]) -> list[str]:
    """Delete only the tailored documents recorded for one saved job.

    This is the per-job version of :func:`clean_specific_folders`: it removes
    the CV, cover-letter and PDF files that the last tailoring run filed for
    this job and keeps the job note and posting text.  Returns the deleted
    vault-relative paths.
    """
    artifacts = entry.get("artifacts") or []
    if not isinstance(artifacts, (list, tuple)):
        return []
    return _delete_vault_files(str(item) for item in artifacts)


# --------------------------------------------------------------------------- #
# Move already-tailored outputs to Desktop/tailored
# --------------------------------------------------------------------------- #
def _resolve_artifact(item: str) -> Path:
    source = Path(item).expanduser()
    if not source.is_absolute():
        source = VAULT_ROOT / source
    return source


def _copy_tailored_pdfs(
    items: Sequence[str], target_dir: Path, *, cv_name: str, letter_name: str
) -> list[str]:
    """Copy the CV PDF and cover-letter PDF in ``items`` into ``target_dir``.

    The agent names the PDFs after the job title (``<Title>.pdf`` for the CV,
    ``<Title> (PDF letter).pdf`` for the letter), so the filename alone cannot
    tell them apart reliably — a title like "Newsletter Editor" would defeat a
    name check.  Instead each PDF is matched by name-stem to its source .tex:
    a source under a ``CV`` folder makes its PDF the CV, one under
    ``CoverLetters`` makes its PDF the letter.  The name/folder heuristic is
    kept only as a fallback for a PDF passed in without its source.  Only PDFs
    are copied (the email .md and .tex sources are ignored), renamed to
    ``cv_name`` / ``letter_name``.  Returns destinations written, de-duplicated.
    """
    resolved = [_resolve_artifact(item) for item in items]

    # stem -> "cv" | "letter", from the .tex sources in the list.
    stem_kind: dict[str, str] = {}
    for source in resolved:
        if source.suffix.casefold() != ".tex":
            continue
        folders = {part.casefold() for part in source.parts}
        if "coverletters" in folders:
            stem_kind[source.stem.casefold()] = "letter"
        elif "cv" in folders:
            stem_kind[source.stem.casefold()] = "cv"

    copied: list[str] = []
    seen: set[str] = set()
    for source in resolved:
        if not source.is_file() or source.suffix.casefold() != ".pdf":
            continue
        kind = stem_kind.get(source.stem.casefold())
        if kind is None:
            name = source.name.casefold()
            if "template" in name:
                continue
            if "letter" in name or "cover" in name:
                kind = "letter"
            elif (
                "cv" in name
                or "curriculum" in name
                or "resume" in name
                or source.parent.name.casefold() == "specific"
            ):
                kind = "cv"
            else:
                continue
        dest = target_dir / (cv_name if kind == "cv" else letter_name)
        shutil.copy2(str(source), str(dest))
        if str(dest) not in seen:
            seen.add(str(dest))
            copied.append(str(dest))
    return copied


def move_to_desktop_tailored(changed: Sequence[str]) -> tuple[list[str], str]:
    """Copy the CV PDF and cover-letter PDF from ``changed`` to Desktop/tailored.

    Only the two PDFs are copied (the email .md is ignored). Files are renamed to
    ``cv_dawit_berhan.pdf`` and ``cover_letter_dawit_berhan.pdf`` and replace any
    existing file with the same name. Returns (copied_paths, target_dir).
    """
    desktop = Path.home() / "Desktop"
    target_dir = desktop / "tailored"
    target_dir.mkdir(parents=True, exist_ok=True)
    copied = _copy_tailored_pdfs(
        changed, target_dir,
        cv_name="cv_dawit_berhan.pdf", letter_name="cover_letter_dawit_berhan.pdf",
    )
    return copied, str(target_dir)


def copy_job_pdfs_to_desktop(artifacts: Sequence[str]) -> tuple[list[str], str]:
    """Copy one job's CV PDF and cover-letter PDF into ``Desktop/tailored``.

    The files land in the ``tailored`` folder on the Desktop, named
    ``cv_dawit_berhan.pdf`` and ``cover_letter_dawit_berhan.pdf`` so they are
    ready to send and match the names used from the run page. Only those two
    PDFs are copied; the originals stay in the vault. Returns
    (copied_paths, target_dir).
    """
    target_dir = Path.home() / "Desktop" / "tailored"
    target_dir.mkdir(parents=True, exist_ok=True)
    copied = _copy_tailored_pdfs(
        artifacts, target_dir,
        cv_name="cv_dawit_berhan.pdf", letter_name="cover_letter_dawit_berhan.pdf",
    )
    return copied, str(target_dir)


def _run(
    agent: str,
    command: Sequence[str],
    cwd: Path,
    *,
    title: str,
    process_hook: Any = None,
    scope: str = "all",
) -> tuple[int, float, list[str], list[str]]:
    """Run one agent, streaming its output.

    Returns (exit code, seconds, changed files, output lines).  The lines are
    kept so the caller can read the agent's own ``EXISTS``/``DUPLICATE`` verdict
    after a stream that has already scrolled past.
    """
    before = snapshot_artifacts(scope)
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

    # Give the caller a handle on the live process so it can be cancelled
    # (for example from the review UI while a tailor run is in progress).
    if process_hook is not None:
        try:
            process_hook(process)
        except Exception:  # noqa: BLE001 - a hook failure must not kill the agent
            pass

    assert process.stdout is not None
    for line in process.stdout:
        safe_print(line.rstrip("\n"))
        lines.append(line.rstrip("\n"))
    process.stdout.close()
    code = process.wait()
    seconds = time.monotonic() - started

    after = snapshot_artifacts(scope)
    changed = _changed(before, after)

    safe_print("─" * 72)
    safe_print(f"■ {agent} exited {code} in {seconds:.0f}s")
    for path in changed:
        safe_print(f"  ↳ {path}")
    safe_print("─" * 72)
    return code, seconds, changed, lines


def _ensure_agent_context(
    agent: str, directory: Path, *, refresh: bool = False, scope: str = "all"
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
        scope=scope,
    )
    return RunOutcome(agent, command, code, seconds, changed, output=output)


def tailor(
    posting: Path,
    *,
    letter_only: bool = False,
    letter_structure: str = "",
    extra: Sequence[str] = (),
    process_hook: Any = None,
    gen_email_letter: bool = True,
    gen_pdf_letter: bool = True,
    gen_cv: bool = True,
) -> RunOutcome:
    """Run ``agent_tailer/run.py`` on one posting file (documents are its call)."""
    preparation = _ensure_agent_context("agent_tailer", TAILER_DIR, scope="tailor")
    if preparation is not None and not preparation.ok:
        return preparation
    command = [python_executable(), "run.py", "--posting", str(posting)]
    if letter_only:
        command.append("--letter-only")
    if not gen_cv:
        command.append("--no-gen-cv")
    if not gen_email_letter:
        command.append("--no-gen-email-letter")
    if not gen_pdf_letter:
        command.append("--no-gen-pdf-letter")
    if letter_structure:
        command.extend(["--letter-structure", letter_structure])
    command.extend(extra)
    wanted = [name for name, on in (("CV", gen_cv), ("email letter", gen_email_letter), ("PDF letter", gen_pdf_letter)) if on]
    title = "agent_tailer — " + (" + ".join(wanted) if wanted else "nothing selected")
    code, seconds, changed, output = _run(
        "agent_tailer",
        command,
        TAILER_DIR,
        title=title,
        process_hook=process_hook,
        scope="tailor",
    )
    return RunOutcome("agent_tailer", list(command), code, seconds, changed, output=output)


def note(
    posting: Path,
    *,
    applied: bool = False,
    cover_letter_file: str = "",
    today: str | None = None,
    update: bool = False,
    update_if_exists: bool = False,
    status: str = "",
    applied_date: str = "",
    extra: Sequence[str] = (),
    process_hook: Any = None,
) -> RunOutcome:
    """Run ``agent_jobnote/run.py``.

    ``applied=True`` passes ``--cover-letter``: the agent copies the selected
    letter into the note and records ``status: applied`` with the submission date.
    Only use it when the letter was actually sent.

    ``update=True`` passes ``--update``: the agent may rewrite the note that
    already covers this posting instead of refusing with ``EXISTS``.
    """
    preparation = _ensure_agent_context("agent_jobnote", JOBNOTE_DIR, scope="note")
    if preparation is not None and not preparation.ok:
        return preparation
    command = [python_executable(), "run.py", "--posting", str(posting)]
    if applied:
        command.append("--cover-letter")
        if cover_letter_file:
            command.extend(["--cover-letter-file", cover_letter_file])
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
        process_hook=process_hook,
        scope="note",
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
POSITION_SEP = "#pos-"


def state_key(row: Mapping[str, Any]) -> str:
    return f"{row['chat_id']}:{row['message_id']}"


def base_state_key(key: str) -> str:
    """Return the parent job key for either a parent or a position key."""
    return str(key).split(POSITION_SEP, 1)[0]


def position_number(key: str) -> int:
    """Position number encoded in a state key (1 for the parent key)."""
    text = str(key)
    if POSITION_SEP not in text:
        return 1
    try:
        return max(1, int(text.split(POSITION_SEP, 1)[1]))
    except (TypeError, ValueError):
        return 1


def position_state_key(key: str, position: int = 1) -> str:
    """State key for one position of a job post.

    Position 1 keeps the legacy parent key (``chat_id:message_id``) so all
    existing state files and single-position flows remain compatible.
    """
    base = base_state_key(key)
    try:
        number = max(1, int(position or 1))
    except (TypeError, ValueError):
        number = 1
    return base if number == 1 else f"{base}{POSITION_SEP}{number}"


def position_entries(
    key: str,
    *,
    base_entry: Mapping[str, Any] | None = None,
    state: Mapping[str, dict[str, Any]] | None = None,
) -> list[tuple[int, str, dict[str, Any]]]:
    """Ordered ``(number, state_key, entry)`` for every position of a post."""
    base = base_state_key(key)
    if state is None:
        state = load_state()
    first = (
        dict(base_entry)
        if base_entry is not None
        else dict(state.get(base) or {})
    )
    numbers = {1}
    for item_key in state:
        if item_key != base and base_state_key(item_key) == base:
            number = position_number(item_key)
            if number > 1:
                numbers.add(number)
    try:
        declared = int(first.get("position_count") or 1)
    except (TypeError, ValueError):
        declared = 1
    for number in range(2, max(1, declared) + 1):
        numbers.add(number)
    entries: list[tuple[int, str, dict[str, Any]]] = []
    for number in sorted(numbers):
        item_key = position_state_key(base, number)
        if number == 1:
            entry = first
        else:
            entry = dict(state.get(item_key) or {})
        entries.append((number, item_key, entry))
    return entries


def add_position(key: str) -> tuple[str, int]:
    """Register another position under one post without copying saved rows."""
    base = base_state_key(key)
    with _STATE_LOCK:
        state = load_state()
        existing = [
            position_number(item_key)
            for item_key in state
            if base_state_key(item_key) == base
        ]
        try:
            declared = int((state.get(base) or {}).get("position_count") or 1)
        except (TypeError, ValueError):
            declared = 1
        number = max([1, declared, *existing]) + 1
        parent = dict(state.get(base) or {})
        parent["position_count"] = number
        parent["updated_at"] = now_iso()
        state[base] = parent
        child_key = position_state_key(base, number)
        child = dict(state.get(child_key) or {})
        child.setdefault("artifacts", [])
        child.setdefault("created_at", now_iso())
        child["updated_at"] = now_iso()
        state[child_key] = child
        save_state(state)
    return child_key, number


def load_state() -> dict[str, dict[str, Any]]:
    with _STATE_LOCK:
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    return data if isinstance(data, dict) else {}


def save_state(state: Mapping[str, dict[str, Any]]) -> None:
    """Write the state file atomically so concurrent runs never see half of it."""
    payload = json.dumps(state, indent=2, sort_keys=True)
    with _STATE_LOCK:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        temporary = STATE_FILE.with_name(
            f"{STATE_FILE.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            temporary.write_text(payload, encoding="utf-8")
            os.replace(temporary, STATE_FILE)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def record(key: str, **fields: Any) -> dict[str, dict[str, Any]]:
    # Read-modify-write under one lock: a tailor run and a note run may record
    # for different keys at the same moment.
    with _STATE_LOCK:
        state = load_state()
        entry = dict(state.get(key) or {})
        entry.update(fields)
        entry["updated_at"] = datetime.now().isoformat(timespec="seconds")
        state[key] = entry
        save_state(state)
        return state


def entry_for(key: str) -> dict[str, Any]:
    return load_state().get(key) or {}


def application_cover_letter(entry: Mapping[str, Any]) -> str | None:
    """Return this job's filed Markdown cover letter, never another job's letter."""
    for artifact in entry.get("artifacts", []) or []:
        candidate = Path(str(artifact)).expanduser()
        if candidate.suffix.casefold() != ".md":
            continue
        normalized = candidate.as_posix().replace("\\", "/").casefold()
        if "/documents/coverletters/specific/" not in f"/{normalized.strip('/')}".replace("\\", "/"):
            continue
        if not candidate.is_absolute():
            candidate = VAULT_ROOT / candidate
        try:
            candidate.resolve().relative_to(VAULT_ROOT.resolve())
        except ValueError:
            continue
        if candidate.is_file():
            return rel(candidate)
    return None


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

    # The tailor can run on an online model, so a stopped local server is not
    # necessarily a problem.  Its last routing decision lives in its context.
    online_active = False
    status_file = TAILER_DIR / "context" / "online_status.json"
    if status_file.is_file():
        try:
            payload = json.loads(status_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        if isinstance(payload, dict) and payload:
            online_active = payload.get("active") == "online"
            reason = str(payload.get("reason") or "").strip()
            safe_print(
                "tailor model  "
                + f"{payload.get('active') or '?'} · {payload.get('model') or '?'}"
                + (f"  ({reason})" if reason else "")
            )

    if not ok and not online_active:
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
