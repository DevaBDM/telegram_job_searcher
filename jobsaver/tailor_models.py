"""Read/write the tailor agent's online-model settings and status.

The tailor agent owns the runtime routing (``tailor/online.py``); this module
is the small bridge the review UI needs so the same JSON file can be edited
from the browser and the last routing decision can be displayed.

Config file: ``15 - Career & Portfolio/agent_tailer/online.json``
Status file: ``15 - Career & Portfolio/agent_tailer/context/online_status.json``
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import pipeline

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "openrouter/auto"
VALID_MODES = ("auto", "online", "local")


def config_path() -> Path:
    override = os.environ.get("TAILOR_ONLINE_CONFIG")
    if override:
        return Path(override).expanduser()
    return pipeline.TAILER_DIR / "online.json"


def status_path() -> Path:
    return pipeline.TAILER_DIR / "context" / "online_status.json"


def mask_key(value: str) -> str:
    text = str(value or "").strip()
    if len(text) <= 10:
        return "••••" if text else ""
    return f"{text[:6]}…{text[-4:]}"


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_float(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _as_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def split_lines(value: Any) -> list[str]:
    """One item per line (or comma-separated) for form textareas."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(split_lines(item))
        return out
    text = str(value).replace("\r", "\n")
    parts: list[str] = []
    for line in text.split("\n"):
        parts.extend(part.strip() for part in line.split(",") if part.strip())
    return parts


def _parse_keys(raw: Any) -> list[dict[str, str]]:
    items = raw if isinstance(raw, (list, tuple)) else split_lines(raw)
    out: list[dict[str, str]] = []
    for item in items:
        if isinstance(item, str):
            key = item.strip()
            if key:
                out.append({"key": key})
            continue
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or item.get("api_key") or "").strip()
        if not key:
            continue
        entry = {"key": key}
        label = str(item.get("label") or item.get("name") or "").strip()
        model = str(item.get("model") or "").strip()
        base_url = str(item.get("base_url") or "").strip()
        if label:
            entry["label"] = label
        if model:
            entry["model"] = model
        if base_url:
            entry["base_url"] = base_url
        out.append(entry)
    return out


def load() -> dict[str, Any]:
    """The config as a plain dict, with defaults filled in."""
    path = config_path()
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw = data
        except (OSError, json.JSONDecodeError):
            raw = {}

    mode = str(raw.get("mode") or "auto").strip().lower()
    if mode not in VALID_MODES:
        mode = "auto"
    models = split_lines(raw.get("models") or raw.get("model"))
    keys = _parse_keys(raw.get("keys") or raw.get("api_keys"))
    return {
        "enabled": _as_bool(raw.get("enabled"), False),
        "mode": mode,
        "base_url": str(raw.get("base_url") or DEFAULT_BASE_URL).strip(),
        "models": models,
        "keys": keys,
        "timeout": _as_float(raw.get("timeout"), 600.0),
        "max_tokens": _as_int(raw.get("max_tokens"), 4096),
        "referer": str(raw.get("referer") or raw.get("http_referer") or "").strip(),
        "title": str(raw.get("title") or "agent_tailer").strip() or "agent_tailer",
    }


def save(config: dict[str, Any]) -> Path:
    """Write the config atomically and return the path."""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = str(config.get("mode") or "auto").strip().lower()
    if mode not in VALID_MODES:
        mode = "auto"
    payload = {
        "enabled": _as_bool(config.get("enabled"), False),
        "mode": mode,
        "base_url": str(config.get("base_url") or DEFAULT_BASE_URL).strip(),
        "models": split_lines(config.get("models")),
        "keys": _parse_keys(config.get("keys")),
        "timeout": _as_float(config.get("timeout"), 600.0),
        "max_tokens": _as_int(config.get("max_tokens"), 4096),
        "referer": str(config.get("referer") or "").strip(),
        "title": str(config.get("title") or "agent_tailer").strip() or "agent_tailer",
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def public(config: dict[str, Any] | None = None, *, mask: bool = True) -> dict[str, Any]:
    data = dict(config or load())
    keys = []
    for entry in data.get("keys") or []:
        shown = dict(entry)
        shown["key"] = mask_key(str(entry.get("key") or "")) if mask else str(entry.get("key") or "")
        keys.append(shown)
    data["keys"] = keys
    return data


def status_payload() -> dict[str, Any]:
    path = status_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    _refresh_activity_seconds(data)
    return data


def _refresh_activity_seconds(data: dict[str, Any]) -> None:
    """Compute live "waiting" seconds in the reader, not only in the writer.

    The agent stores ``started_at`` when it sends a request and rewrites the
    file on a heartbeat.  Between heartbeats the run page would otherwise show
    a stale number, so the UI derives the age from the timestamp.
    """
    activity = data.get("activity")
    if not isinstance(activity, dict) or activity.get("phase") != "waiting":
        return
    started = activity.get("started_at")
    if not isinstance(started, str) or not started:
        return
    try:
        began = datetime.fromisoformat(started)
    except ValueError:
        return
    if began.tzinfo is None:
        began = began.replace(tzinfo=timezone.utc)
    seconds = (datetime.now(timezone.utc) - began.astimezone(timezone.utc)).total_seconds()
    if seconds >= 0:
        activity["seconds"] = round(seconds, 1)


def clear_status() -> None:
    try:
        status_path().unlink()
    except OSError:
        pass


def status_summary(payload: dict[str, Any] | None = None) -> str:
    """One short line for the header/runs page."""
    data = payload if payload is not None else status_payload()
    if not data:
        config = load()
        if config.get("enabled") and config.get("keys"):
            model = (config.get("models") or [DEFAULT_MODEL])[0]
            return f"Tailor: online ready · {model}"
        return "Tailor: local model"
    active = str(data.get("active") or "")
    model = str(data.get("model") or "local")
    if active == "online":
        return f"Tailor: online · {model}{_waiting_suffix(data)}"
    if data.get("online_exhausted"):
        return f"Tailor: online quota exhausted — using local · {model}"
    if data.get("online_configured"):
        reason = str(data.get("reason") or "online unavailable").strip()
        return f"Tailor: {reason} · {model}"
    if model in {"", "local"}:
        return "Tailor: local model"
    return f"Tailor: local · {model}"


def _waiting_suffix(data: dict[str, Any]) -> str:
    activity = data.get("activity")
    if not isinstance(activity, dict) or activity.get("phase") != "waiting":
        return ""
    seconds = activity.get("seconds")
    if isinstance(seconds, (int, float)):
        return f" · waiting {seconds:.0f}s"
    return " · waiting"


def activity_summary(payload: dict[str, Any] | None = None) -> str:
    """A readable live line: target, phase, elapsed, chars moved."""
    data = payload if payload is not None else status_payload()
    activity = data.get("activity") if isinstance(data, dict) else None
    if not isinstance(activity, dict) or not activity:
        return ""
    phase = str(activity.get("phase") or "")
    target = str(activity.get("target") or data.get("model") or "")
    parts: list[str] = []
    if target:
        parts.append(target)
    parts.append(
        {
            "waiting": "sent the request; waiting for the reply",
            "answered": "reply received",
            "failed": "request failed",
        }.get(phase, phase or "unknown")
    )
    seconds = activity.get("seconds")
    if isinstance(seconds, (int, float)) and seconds >= 0:
        parts.append(f"{seconds:.0f}s")
    chars = activity.get("chars")
    if isinstance(chars, int) and chars:
        parts.append(f"{chars:,} chars sent")
    received = activity.get("content_chars")
    if isinstance(received, int) and received:
        parts.append(f"{received:,} chars received")
    return " · ".join(parts)


def status_class(payload: dict[str, Any] | None = None) -> str:
    data = payload if payload is not None else status_payload()
    if not data:
        return ""
    if data.get("active") == "online":
        return "ok"
    if data.get("online_exhausted") or data.get("online_state") == "error":
        return "warn"
    return ""


def probe(config: dict[str, Any] | None = None, *, timeout: float = 30.0) -> list[dict[str, Any]]:
    """Test each configured key with a one-token chat request."""
    data = config or load()
    keys = data.get("keys") or []
    models = data.get("models") or [DEFAULT_MODEL]
    if not keys:
        return [{"ok": False, "error": "No online keys are configured."}]

    base = str(data.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
    if not base.endswith("/v1") and "/v1/" not in base:
        base += "/v1"
    limit = _as_float(data.get("timeout"), 600.0)
    results: list[dict[str, Any]] = []
    for index, entry in enumerate(keys, 1):
        if isinstance(entry, str):
            key, label, model = entry, "", models[0]
        else:
            key = str(entry.get("key") or "")
            label = str(entry.get("label") or "")
            model = str(entry.get("model") or models[0])
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_tokens": 1,
            "temperature": 0,
            "stream": False,
        }
        request = urllib.request.Request(
            base + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
                "X-Title": "jobsaver",
            },
            method="POST",
        )
        item: dict[str, Any] = {
            "index": index,
            "label": label or f"key {index}",
            "model": model,
            "ok": False,
        }
        try:
            with urllib.request.urlopen(request, timeout=min(timeout, limit)) as response:
                body = response.read().decode("utf-8", "replace")
                parsed = json.loads(body) if body.strip() else {}
                item["status"] = getattr(response, "status", 200)
                item["ok"] = bool(parsed.get("choices"))
                if not item["ok"]:
                    item["error"] = "reply contained no choices"
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            item["status"] = exc.code
            item["error"] = detail or str(exc)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            item["error"] = str(getattr(exc, "reason", exc))
        except (ValueError, KeyError) as exc:
            item["error"] = f"invalid reply: {exc}"
        results.append(item)
    return results
