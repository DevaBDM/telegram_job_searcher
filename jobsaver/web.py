"""Local web UI for the saved jobs (standard library only).

Start it with ``python main.py --web``. It binds to 0.0.0.0 by default so
devices on the local network can connect; pass ``--web-private`` to bind only
to 127.0.0.1. It prints URLs carrying a random token, and every request must
present that token: no FastAPI, no build step, no JavaScript framework, no extra
dependency.

What the pages do
-----------------
    * ``/``            one-at-a-time review, same walk as
                       ``python main.py --review --null-first``
    * ``/job/<id>``    the same review card for that saved post
    * ``/run/<id>``    live output of an agent_tailer / agent_jobnote run

The queue is the same data the CLI uses (``jobsaver.sqlite3``).  Each CLI key
is a button (and the same key still works on the page, outside a text field):

    o/Enter = open in Telegram
    n       = skip + open the next post
    -       = previous post
    +       = next (do not open)
    x       = delete + open next
    d       = delete, then next
    z       = archive + open next  (restore, when walking the archive)
    a       = tailor CV + letter
    j       = note only
    l       = letter only
    s       = show stored posting text
    p       = jump to the shared posting text box
    q       = pause the review
"""

from __future__ import annotations

import html
import asyncio
from dataclasses import replace
import ipaddress
import json
import logging
import re
import secrets
import socket
import threading
import time
import webbrowser
from datetime import date, datetime, time as dt_time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import parse_qs, quote, urlencode, urlparse, urlsplit

from . import pipeline
from .config import AppConfig
from .configfile import ConfigFileError, write_list, write_scalar
from .links import telegram_deep_link
from .matcher import KeywordMatcher
from . import runner as runner_module
from .runner import JobSaver
from .store import Store, from_db

MAX_BODY_BYTES = 2_000_000
NOTES_PREFIX = "25 - Opportunities Pipeline/Jobs & Internships/"
SHOW_LINES = 60
SUBMITTED_STATUSES = {"applied", "waiting", "interview", "offer", "rejected"}

CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; background: #14161a; color: #e6e8ea;
       font: 15px/1.5 ui-sans-serif, system-ui, "Segoe UI", Roboto, sans-serif; }
a { color: #7cc4ff; text-decoration: none; }
a:hover { text-decoration: underline; }
header { position: sticky; top: 0; z-index: 2; background: #1b1e23;
         border-bottom: 1px solid #2a2f36; padding: 10px 24px;
         display: flex; gap: 18px; align-items: center; flex-wrap: wrap; }
header h1 { font-size: 17px; margin: 0; font-weight: 600; letter-spacing: .2px; }
header .counts { color: #9aa4af; font-size: 13px; }
main { max-width: 980px; margin: 0 auto; padding: 18px 24px 60px; }
.review-layout { display: grid; grid-template-columns: minmax(0, 1fr) 310px; gap: 18px; align-items: start; }
.job-list { position: sticky; top: 66px; max-height: calc(100vh - 86px); overflow: auto; }
.job-list .queue { margin-top: 10px; }
.job-list li { padding: 8px 7px; }
.job-list li.current { background: #223042; border-radius: 6px; }
.job-list a { display: block; }
@media (max-width: 850px) { .review-layout { grid-template-columns: 1fr; } .job-list { position: static; max-height: 340px; } }
form.search { display: flex; gap: 8px; flex-wrap: wrap; margin: 4px 0 16px; }
input[type=search], select, textarea {
  background: #1b1e23; color: #e6e8ea; border: 1px solid #333941;
  border-radius: 6px; padding: 7px 10px; font: inherit; }
select { min-height: 42px; }
input[type=search] { min-width: 220px; }
input[type=range] { width: min(420px, 65vw); accent-color: #1f6feb; }
input[type=date] { background: #1b1e23; color: #e6e8ea; border: 1px solid #333941;
  border-radius: 6px; padding: 7px 10px; font: inherit; min-height: 42px; }
textarea { width: 100%; min-height: 220px; font-family: ui-monospace, Consolas, monospace;
           font-size: 13px; }
button, .btn { background: #262b33; color: #e6e8ea; border: 1px solid #39414b;
  border-radius: 6px; padding: 6px 11px; font: inherit; cursor: pointer;
  display: inline-block; line-height: 1.2; }
button:hover, .btn:hover { background: #303743; text-decoration: none; }
button.primary, a.btn.primary { background: #1f6feb; border-color: #1f6feb; color: #fff; }
button.primary:hover, a.btn.primary:hover { background: #2a7cf5; }
button.danger { border-color: #6b2b2b; color: #ffb4b4; }
button.danger:hover { background: #4a2020; }
.channel { font-weight: 600; font-size: 18px; }
.sub { color: #8f99a4; font-size: 12.5px; }
.chip { display: inline-block; font-size: 11.5px; padding: 1px 7px; margin-left: 6px;
        border-radius: 999px; background: #223042; color: #9fc7f5; border: 1px solid #2c435c; }
.chip.ok { background: #1e3a2a; color: #a6e3b8; border-color: #2c5a3f; }
.chip.warn { background: #3a2f1e; color: #e6cf9a; border-color: #5a4a2c; }
.expired { color: #ff9b9b; }
.soon { color: #ffd28a; }
.none { color: #7d8792; }
.empty { padding: 40px; text-align: center; color: #8f99a4; border: 1px dashed #2f353d;
         border-radius: 10px; }
.card { background: #191d22; border: 1px solid #262c33; border-radius: 10px;
        padding: 16px 18px; margin-bottom: 16px; }
dl.meta { display: grid; grid-template-columns: 130px 1fr; gap: 6px 14px; margin: 0; }
dl.meta dt { color: #8f99a4; font-size: 13px; }
dl.meta dd { margin: 0; overflow-wrap: anywhere; }
.row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.row form { display: inline; margin: 0; }
.note-status-controls { margin: 12px 0; padding: 12px; border: 1px solid #303741; border-radius: 8px; }
.danger-actions { margin-left: 10px !important; padding-left: 12px; border-left: 2px solid #6b2b2b; }
.telegram-text { background: #0f1216; border: 1px solid #262c33; border-radius: 8px;
  padding: 14px; white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; margin: 8px 0 0; }
.telegram-text a { overflow-wrap: anywhere; }
pre.log, pre.show { background: #0f1216; border: 1px solid #262c33; border-radius: 8px;
          padding: 12px; max-height: 40vh; overflow: auto; white-space: pre-wrap;
          font: 12.5px/1.45 ui-monospace, Consolas, monospace; margin: 0; }
.muted { color: #8f99a4; }
kbd { font: 11px/1.2 ui-monospace, Consolas, monospace; border: 1px solid #39414b;
      border-bottom-width: 2px; border-radius: 4px; padding: 0 5px; color: #c5ccd4; }
.hint { font-size: 12.5px; color: #8f99a4; margin: 10px 0 0; }
.queue { list-style: none; padding: 0; margin: 8px 0 0; }
.queue li { padding: 4px 0; border-bottom: 1px solid #22262c; }
.queue li.current { color: #e6e8ea; }
.keys { font-size: 12.5px; color: #8f99a4; }
@media (max-width: 650px) {
  header { padding: 10px 14px; gap: 10px; }
  header form { margin-left: 0 !important; width: 100%; }
  header form button { width: 100%; }
  main { padding: 12px 12px 40px; }
  .card { padding: 14px; }
  .row { gap: 10px; }
  .row > form { display: flex; }
  button, .btn, select { min-height: 46px; padding: 11px 14px; }
  .row button, .row .btn { flex: 1 1 auto; text-align: center; }
  .danger-actions { margin-left: 0 !important; padding: 10px 0 0; border-left: 0; border-top: 2px solid #6b2b2b; flex-basis: 100%; }
  .danger-actions button { width: 100%; }
  input[type=search] { min-width: 0; width: 100%; }
  dl.meta { grid-template-columns: 1fr; gap: 2px; }
  dl.meta dd { margin-bottom: 8px; }
  textarea { min-height: 180px; }
}
"""

SCRIPT = r"""
(function () {
  history.scrollRestoration = "manual";
  var scrollKey = "jobsaver-review-scroll";
  var savedScroll = null;
  try {
    savedScroll = JSON.parse(sessionStorage.getItem(scrollKey) || "null");
    sessionStorage.removeItem(scrollKey);
  } catch (err) {}
  var restoreScroll = function (y) {
    var restore = function () {
      var max = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
      window.scrollTo(0, Math.min(y, max));
    };
    [0, 100, 300, 750, 1400].forEach(function (delay) {
      window.setTimeout(restore, delay);
    });
  };
  if (savedScroll && Date.now() - savedScroll.at < 15000) restoreScroll(savedScroll.y);
  var rememberScroll = function () {
    try { sessionStorage.setItem(scrollKey, JSON.stringify({y: window.scrollY, at: Date.now()})); }
    catch (err) {}
  };
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form || !form.method || form.method.toLowerCase() !== "post") return;
    var path = "";
    try { path = new URL(form.action, location.href).pathname; } catch (err) {}
    if (!path.endsWith("/action") || e.defaultPrevented) {
      rememberScroll();
      return;
    }
    e.preventDefault();
    var y = window.scrollY;
    // ReviewHandler._body parses application/x-www-form-urlencoded. Sending
    // FormData here makes fetch use multipart/form-data, which the handler
    // cannot decode (so token/rules arrive empty and the action appears inert).
    var data = new URLSearchParams(new FormData(form));
    if (e.submitter && e.submitter.name) data.append(e.submitter.name, e.submitter.value);
    if (e.submitter) {
      e.submitter.disabled = true;
      e.submitter.textContent = "Working…";
    }
    var replacePage = function (markup, url, restoreY, push) {
      var parsed = new DOMParser().parseFromString(markup, "text/html");
      if (!parsed.body || !parsed.querySelector("main")) return false;
      if (push) {
        history.replaceState(Object.assign({}, history.state || {}, {scrollY: y}), "", location.href);
        history.pushState({scrollY: restoreY}, "", url);
      }
      document.title = parsed.title;
      document.body.setAttribute("data-open", parsed.body.getAttribute("data-open") || "0");
      document.body.innerHTML = parsed.body.innerHTML;
      initReviewPage();
      restoreScroll(restoreY);
      return true;
    };
    fetch(form.action, {method: "POST", body: data, redirect: "follow", cache: "no-store"})
      .then(function (response) {
        return response.text().then(function (markup) {
          if (!response.ok) {
            replacePage(markup, location.href, y, false);
          } else if (!replacePage(markup, response.url, y, true)) {
            location.href = response.url;
          }
        });
      })
      .catch(function () {
        try { sessionStorage.setItem(scrollKey, JSON.stringify({y: y, at: Date.now()})); }
        catch (err) {}
        location.reload();
      });
  });
  document.addEventListener("click", function (e) {
    var link = e.target && e.target.closest ? e.target.closest("a[href]") : null;
    if (!link || link.target === "_blank" || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    try { if (new URL(link.href, location.href).origin === location.origin) rememberScroll(); } catch (err) {}
  });
  var initReviewPage = function () {
    var auto = document.body.getAttribute("data-open") === "1";
    var open = document.getElementById("act-open");
    if (auto && open) {
      open.click();
      try {
        var u = new URL(location.href);
        u.searchParams.delete("open");
        history.replaceState(history.state || {}, "", u);
      } catch (err) {}
    }
    var postText = document.getElementById("telegram-post-text");
    if (postText && postText.dataset.status === "loading") {
      var pollPostText = function () {
        fetch(postText.dataset.statusUrl, {cache: "no-store"})
          .then(function (response) { return response.json(); })
          .then(function (result) {
            if (result.status === "ready" || result.status === "error") {
              postText.innerHTML = result.html;
              postText.dataset.status = result.status;
            } else {
              window.setTimeout(pollPostText, 900);
            }
          })
          .catch(function () { window.setTimeout(pollPostText, 1500); });
      };
      pollPostText();
    }
    var show = document.getElementById("act-s");
    var block = document.getElementById("show-text");
    if (show && block) show.onclick = function () {
      var on = block.hasAttribute("hidden");
      if (on) block.removeAttribute("hidden");
      else block.setAttribute("hidden", "");
      show.textContent = on ? "Hide text (s)" : "Show text (s)";
    };
    var jump = document.getElementById("act-p");
    var paste = document.getElementById("posting-input");
    if (jump && paste) jump.onclick = function () {
      paste.scrollIntoView({behavior: "smooth", block: "center"});
      paste.focus();
    };

    var statusSelect = document.getElementById("note-status");
    var appliedDate = document.getElementById("applied-date");
    if (statusSelect && appliedDate) {
      var submittedStatuses = ["applied", "waiting", "interview", "offer", "rejected"];
      var updateAppliedDate = function () {
        var required = submittedStatuses.indexOf(statusSelect.value) !== -1;
        appliedDate.disabled = !required;
        appliedDate.required = false;
        if (required && !appliedDate.value) {
          var now = new Date();
          now.setMinutes(now.getMinutes() - now.getTimezoneOffset());
          appliedDate.value = now.toISOString().slice(0, 10);
        }
      };
      statusSelect.onchange = updateAppliedDate;
      updateAppliedDate();
      var coverLetterButton = document.querySelector('button[name="action"][value="note_applied"]');
      if (coverLetterButton) coverLetterButton.onclick = function () {
        statusSelect.value = "applied";
        updateAppliedDate();
      };
    }
  };
  window.jobSaverInitReview = initReviewPage;
  initReviewPage();

  window.addEventListener("popstate", function (e) {
    fetch(location.href, {cache: "no-store"})
      .then(function (response) { return response.text(); })
      .then(function (markup) {
        var y = e.state && typeof e.state.scrollY === "number" ? e.state.scrollY : 0;
        var parsed = new DOMParser().parseFromString(markup, "text/html");
        if (!parsed.body || !parsed.querySelector("main")) return location.reload();
        document.title = parsed.title;
        document.body.setAttribute("data-open", parsed.body.getAttribute("data-open") || "0");
        document.body.innerHTML = parsed.body.innerHTML;
        initReviewPage();
        restoreScroll(y);
      })
      .catch(function () { location.reload(); });
  });
  document.addEventListener("keydown", function (e) {
    if (e.altKey || e.ctrlKey || e.metaKey) return;
    var tag = (e.target && e.target.tagName) || "";
    if (tag === "TEXTAREA" || tag === "INPUT" || tag === "SELECT") return;
    var map = {
      o: "act-open", O: "act-open", Enter: "act-open",
      n: "act-n", N: "act-n",
      "-": "act-prev",
      "+": "act-gt",
      x: "act-x", X: "act-x",
      d: "act-d", D: "act-d",
      z: "act-z", Z: "act-z",
      a: "act-a", A: "act-a",
      j: "act-j", J: "act-j",
      l: "act-l", L: "act-l",
      s: "act-s", S: "act-s",
      p: "act-p", P: "act-p",
      q: "act-q", Q: "act-q"
    };
    var id = map[e.key];
    if (!id) return;
    var el = document.getElementById(id);
    if (!el) return;
    e.preventDefault();
    el.click();
  });
})();
"""


# --------------------------------------------------------------------------- #
# Small rendering helpers
# --------------------------------------------------------------------------- #
def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _value(row: Mapping[str, Any], key: str, default: Any = "") -> Any:
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def _day(value: Any) -> str:
    moment = from_db(value) if isinstance(value, str) else None
    if moment is None:
        return ""
    return moment.astimezone().date().isoformat()


def _link(row: Mapping[str, Any]) -> Optional[str]:
    link = _value(row, "link")
    if link:
        return str(link)
    raw = str(_value(row, "chat_id"))
    if raw.startswith("-100"):
        return f"https://t.me/c/{raw[4:]}/{_value(row, 'message_id')}"
    return None


def _deadline_cell(value: Any) -> str:
    if not value:
        return '<span class="none">unknown</span>'
    text = str(value)
    try:
        when = date.fromisoformat(text[:10])
    except ValueError:
        return _e(text)
    today = date.today()
    if when < today:
        return f'<span class="expired">{_e(text)}</span>'
    if (when - today).days <= 3:
        return f'<span class="soon">{_e(text)}</span>'
    return _e(text)


def _score_cell(value: Any) -> str:
    if value is None:
        return '<span class="none">—</span>'
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return '<span class="none">—</span>'


def _badges(entry: Mapping[str, Any]) -> str:
    chips = []
    if entry.get("tailored"):
        chips.append('<span class="chip ok">tailored</span>')
    if entry.get("note"):
        chips.append('<span class="chip ok">noted</span>')
    if entry.get("applied"):
        chips.append('<span class="chip ok">applied</span>')
    if entry.get("duplicate"):
        chips.append('<span class="chip warn">in vault</span>')
    return "".join(chips)


def _layout(title: str, body: str, *, token: str, counts: str = "", auto_open: bool = False) -> bytes:
    document = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)}</title><style>{CSS}</style></head>
<body data-open="{'1' if auto_open else '0'}">
<header>
  <h1><a href="/?{urlencode({'t': token})}">JobSaver review</a></h1>
  <a class="btn" href="/analysis?{urlencode({'t': token})}">Rule analysis</a>
  <span class="counts">{counts}</span>
  <span class="keys">null-first · same keys as <code>--review</code></span>
  <form method="post" action="/fetch" style="margin-left:auto">
    {_token_input(token)}
    <button class="primary" type="submit">Fetch new jobs</button>
  </form>
</header>
<main>{body}</main>
<script>{SCRIPT}</script>
</body></html>
"""
    return document.encode("utf-8")


def _token_input(token: str) -> str:
    return f'<input type="hidden" name="t" value="{_e(token)}">'


def _filter_rows(rows: list[Any], *, query: str, channel: str) -> list[Any]:
    filtered = list(rows)
    if channel:
        filtered = [r for r in filtered if str(_value(r, "chat_title")) == channel]
    if query:
        deadline_date = _deadline_search_date(query)
        if deadline_date is not None:
            filtered = [
                r for r in filtered
                if str(_value(r, "deadline", ""))[:10] == deadline_date.isoformat()
            ]
        else:
            needle = query.casefold()
            filtered = [
                r
                for r in filtered
                if needle
                in " ".join(
                    str(_value(r, key))
                    for key in ("chat_title", "matched", "deadline", "message_date", "link")
                ).casefold()
            ]
    return filtered


def _deadline_search_date(query: str) -> Optional[date]:
    """Recognize common date searches, including natural 'today deadline'."""
    value = " ".join(query.casefold().strip().split())
    for prefix in ("deadline:", "deadline=", "deadline "):
        if value.startswith(prefix):
            value = value[len(prefix):].strip()
            break
    if value in {"today", "today deadline", "deadline today"}:
        return date.today()
    if value in {"tomorrow", "tomorrow deadline"}:
        return date.today() + timedelta(days=1)
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _next_id(rows: list[Any], current_id: int) -> Optional[int]:
    ids = [int(_value(r, "id", 0)) for r in rows]
    try:
        index = ids.index(current_id)
    except ValueError:
        return ids[0] if ids else None
    if index + 1 < len(ids):
        return ids[index + 1]
    return None


def _previous_id(rows: list[Any], current_id: int) -> Optional[int]:
    ids = [int(_value(r, "id", 0)) for r in rows]
    try:
        index = ids.index(current_id)
    except ValueError:
        return None
    return ids[index - 1] if index > 0 else None


def _linkified_text(text: str) -> str:
    """Escape Telegram text and make plain HTTP(S) links clickable."""
    parts = re.split(r"(https?://[^\s<>]+)", text)
    rendered = []
    for part in parts:
        escaped = _e(part)
        if part.startswith(("http://", "https://")):
            rendered.append(
                f'<a href="{escaped}" target="_blank" rel="noreferrer">{escaped}</a>'
            )
        else:
            rendered.append(escaped)
    return "".join(rendered)


def _post_text_markup(text: str, status: str) -> str:
    if status == "ready":
        return f'<pre class="telegram-text">{_linkified_text(text)}</pre>'
    if status == "error":
        return f'<div class="muted">{_e(text)}</div>'
    return '<div class="muted">Loading Telegram post text…</div>'


def _review_query(
    token: str,
    *,
    view: str,
    query: str = "",
    channel: str = "",
    row_id: Any = None,
    open_next: bool = False,
    done: bool = False,
) -> str:
    params: dict[str, Any] = {"t": token, "view": view}
    if query:
        params["q"] = query
    if channel:
        params["channel"] = channel
    if row_id is not None:
        params["id"] = row_id
    if open_next:
        params["open"] = "1"
    if done:
        params["done"] = "1"
    return "/?" + urlencode(params)


def _posting_preview(text: str) -> str:
    if not text.strip():
        return "(no stored posting text — open the Telegram post and paste the full listing below)"
    lines = text.splitlines()
    body = "\n".join(lines[:SHOW_LINES])
    if len(lines) > SHOW_LINES:
        body += "\n… (truncated)"
    return body


def _posting_text(row: Mapping[str, Any], entry: Mapping[str, Any], last: str) -> str:
    """Best text for the textarea: what was pasted, else the recorded file."""
    if last:
        return last
    recorded = entry.get("posting")
    if recorded:
        path = Path(recorded)
        if not path.is_absolute():
            path = pipeline.VAULT_ROOT / recorded
        try:
            return pipeline.read_posting(path)
        except OSError:
            return ""
    return ""


def _hidden_filters(token: str, view: str, query: str, channel: str) -> str:
    extra = ""
    if query:
        extra += f'<input type="hidden" name="q" value="{_e(query)}">'
    if channel:
        extra += f'<input type="hidden" name="channel" value="{_e(channel)}">'
    return (
        f"{_token_input(token)}"
        f'<input type="hidden" name="view" value="{_e(view)}">'
        f"{extra}"
    )


def _action_form(
    row_id: Any,
    token: str,
    view: str,
    query: str,
    channel: str,
    *,
    action: str,
    label: str,
    button_id: str,
    kind: str = "",
    confirm: str = "",
) -> str:
    classes = kind.split()
    form_classes = [name for name in classes if name.endswith("-actions")]
    button_classes = [name for name in classes if name not in form_classes]
    form_attrs = f' class="{" ".join(form_classes)}"' if form_classes else ""
    button_attrs = f' class="{" ".join(button_classes)}"' if button_classes else ""
    onsubmit = f' onsubmit="return confirm(\'{_e(confirm)}\')"' if confirm else ""
    return f"""
<form method="post" action="/job/{_e(row_id)}/action"{form_attrs}{onsubmit}>
  {_hidden_filters(token, view, query, channel)}
  <button{button_attrs} id="{_e(button_id)}" name="action" value="{_e(action)}">{_e(label)}</button>
</form>"""


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #
def render_review(
    row: Optional[Mapping[str, Any]],
    *,
    token: str,
    view: str,
    query: str,
    channel: str,
    index: int,
    total: int,
    upcoming: list[Any],
    previous_id: Optional[int],
    jobs: list[Any],
    entry: Mapping[str, Any],
    posting: str,
    telegram_text: str,
    telegram_text_status: str,
    telegram_text_url: str,
    auto_open: bool,
    channels: list[str],
    total_saved: int,
    total_archived: int,
    total_trashed: int,
    message: str = "",
    undo_id: str = "",
    error: str = "",
    paused: bool = False,
) -> bytes:
    counts = f"{total_saved} saved · {total_archived} archived · {total_trashed} in Trash"
    base_active = _review_query(token, view="active", query=query, channel=channel)
    base_archive = _review_query(token, view="archive", query=query, channel=channel)
    base_trash = _review_query(token, view="trash", query=query, channel=channel)
    tabs = (
        f'<a class="btn" href="{_e(base_active)}">Active</a> '
        f'<a class="btn" href="{_e(base_archive)}">Archive ({total_archived})</a> '
        f'<a class="btn" href="{_e(base_trash)}">Trash ({total_trashed})</a>'
    )
    undo_control = (
        _action_form(
            int(undo_id), token, "active", query, channel,
            action="undo_trash", label="Undo trash", button_id="act-undo",
        )
        if undo_id.isdigit() else ""
    )
    search = f"""
<form class="search" method="get" action="/">
  {_token_input(token)}
  <input type="hidden" name="view" value="{_e(view)}">
  <input type="search" name="q" value="{_e(query)}" placeholder="channel, rule, deadline, today, or YYYY-MM-DD…">
  <select name="channel">
    <option value="">all channels</option>
    {''.join(f'<option value="{_e(c)}"{" selected" if c == channel else ""}>{_e(c)}</option>' for c in channels)}
  </select>
  <button class="primary" type="submit">Filter queue</button>
</form>
"""

    if paused:
        resume = _review_query(token, view=view, query=query, channel=channel)
        note = message or "Review paused (q)."
        body = (
            f'<div class="row" style="margin-bottom:14px">{tabs}</div>{search}'
            f'<div class="empty"><p>{_e(note)}</p>'
            f'<p>{undo_control}<a class="btn primary" href="{_e(resume)}">Resume from the start of the queue</a></p></div>'
        )
        return _layout("JobSaver review", body, token=token, counts=counts)

    if row is None:
        empty = (
            "Archive is empty — press Archive + open next (z) on a post in the active queue."
            if view == "archive"
            else "Trash is empty — deleted jobs will be kept here so you can restore them."
            if view == "trash"
            else "Nothing to review — run <code>python main.py --once</code>, or open Archive."
        )
        body = (
            f'<div class="row" style="margin-bottom:14px">{tabs}</div>{search}'
            f'<div class="empty">{empty}{undo_control}</div>'
        )
        return _layout("JobSaver review", body, token=token, counts=counts)

    notice = ""
    if error:
        notice = f'<div class="card" style="border-color:#6b2b2b;color:#ffb4b4">{_e(error)}</div>'
    elif message:
        notice = f'<div class="card" style="border-color:#2c5a3f;color:#a6e3b8">{_e(message)}</div>'
    if undo_control:
        notice += f'<div class="card">{undo_control}</div>'

    row_id = _value(row, "id")
    link = _link(row)
    deep = telegram_deep_link(link, int(_value(row, "chat_id", 0)), int(_value(row, "message_id", 0)))
    archived = view == "archive"
    trashed = view == "trash"
    archive_action = "restore_open" if archived else "archive_open"
    archive_label = "Restore + open next (z)" if archived else "Archive + open next (z)"
    open_href = deep or link or "#"
    web_btn = (
        f' <a class="btn" href="{_e(link)}" target="_blank" rel="noreferrer">t.me link</a>'
        if link and deep
        else ""
    )
    previous_href = (
        _review_query(token, view=view, query=query, channel=channel, row_id=previous_id)
        if previous_id is not None
        else "#"
    )
    previous_button = (
        f'<a class="btn" id="act-prev" href="{_e(previous_href)}">← Previous (-)</a>'
        if previous_id is not None
        else '<span class="btn" aria-disabled="true" style="opacity:.5;cursor:default">← Previous (-)</span>'
    )
    if trashed:
        delete_controls = (
            _action_form(row_id, token, view, query, channel, action="restore_trash_open", label="Restore + open next", button_id="act-x")
            + _action_form(row_id, token, view, query, channel, action="restore_trash", label="Restore", button_id="act-d")
        )
        archive_control = ""
    else:
        delete_controls = (
            _action_form(row_id, token, view, query, channel, action="delete_open", label="Trash + open next (x)", button_id="act-x", kind="danger danger-actions")
            + _action_form(row_id, token, view, query, channel, action="delete", label="Trash (d)", button_id="act-d", kind="danger danger-actions")
        )
        archive_control = _action_form(row_id, token, view, query, channel, action=archive_action, label=archive_label, button_id="act-z")

    actions = f"""
<div class="row">
  <a class="btn primary" id="act-open" href="{_e(open_href)}">Open (o / Enter)</a>
  {web_btn}
  {_action_form(row_id, token, view, query, channel, action="next_open", label="Skip + open next (n)", button_id="act-n")}
  {previous_button}
  {_action_form(row_id, token, view, query, channel, action="next", label="Next (+)", button_id="act-gt")}
  {delete_controls}
  {archive_control}
  <button type="button" id="act-s">Show text (s)</button>
  <button type="button" id="act-p">Paste a post (p)</button>
  <a class="btn" id="act-q" href="{_e(_review_query(token, view=view, query=query, channel=channel, done=True))}">Quit (q)</a>
</div>
<p class="hint">
  Same walk as <code>--review --null-first</code>: posts with no deadline first
  (oldest posted first), then dated posts by deadline, within descending match
  score groups. Higher scores are reviewed first; deadline breaks score ties.
  Keys work anywhere except inside a text field.
</p>
"""

    preview = _posting_preview(posting)
    show_block = f'<pre class="show" id="show-text" hidden>{_e(preview)}</pre>'
    status_options = pipeline.note_status_options()
    selected_status = str(entry.get("status") or "researching")
    if selected_status not in status_options:
        selected_status = status_options[0] if status_options else "researching"
    applied_date_value = str(entry.get("applied_date") or "")
    if selected_status in SUBMITTED_STATUSES and not applied_date_value:
        applied_date_value = date.today().isoformat()
    status_choices = "".join(
        f'<option value="{_e(status)}"{" selected" if status == selected_status else ""}>{_e(status.title())}</option>'
        for status in status_options
    )
    note_status_controls = f'''
    <div class="row note-status-controls">
      <label for="note-status">Job note status</label>
      <select id="note-status" name="status">{status_choices}</select>
      <label for="applied-date">Applied date</label>
      <input id="applied-date" type="date" name="applied_date" value="{_e(applied_date_value)}">
      <span class="sub">Applied jobs move to Archive and leave the active list.</span>
    </div>
'''
    telegram_content = f"""
<div class="card">
  <div class="row"><strong>Telegram post text</strong><span class="sub">text only · media is not loaded</span></div>
  <div id="telegram-post-text" data-status="{_e(telegram_text_status)}" data-status-url="{_e(telegram_text_url)}">
    {_post_text_markup(telegram_text, telegram_text_status)}
  </div>
</div>
"""

    upcoming_html = ""
    if upcoming:
        items = []
        for item in upcoming[:8]:
            item_id = _value(item, "id")
            href = _review_query(
                token, view=view, query=query, channel=channel, row_id=item_id
            )
            items.append(
                f'<li><a href="{_e(href)}">{_e(_value(item, "chat_title"))}</a>'
                f' <span class="sub">score={_score_cell(_value(item, "match_score"))} · '
                f'deadline={_e(_value(item, "deadline") or "unknown")} · '
                f"id={_e(item_id)}</span></li>"
            )
        upcoming_html = (
            '<div class="card"><strong>Up next</strong>'
            f'<ul class="queue">{"".join(items)}</ul></div>'
        )

    artifacts = ""
    if entry.get("artifacts"):
        items = "".join(f"<li><code>{_e(item)}</code></li>" for item in entry["artifacts"])
        artifacts = f'<div class="card"><strong>Last run produced</strong><ul>{items}</ul></div>'

    posted = _day(_value(row, "message_date")) or "unknown"
    deadline_value = str(_value(row, "deadline", "") or "")[:10]
    score_value = _value(row, "match_score")
    score_display = _score_cell(score_value) + (" / 1.00" if score_value is not None else "")
    deadline_editor = "" if trashed else f"""
  <form method="post" action="/job/{_e(row_id)}/action" class="row" style="margin-top:12px">
    {_hidden_filters(token, view, query, channel)}
    <label for="deadline-edit">Edit deadline</label>
    <input id="deadline-edit" type="date" name="deadline" value="{_e(deadline_value)}">
    <button name="action" value="set_deadline">Save deadline</button>
    <span class="sub">Leave blank and save to clear it.</span>
  </form>
"""
    trashed_at = (
        f'<dt>moved to Trash</dt><dd>{_e(_value(row, "deleted_at"))}</dd>'
        if trashed
        else ""
    )
    job_items = []
    for item in jobs:
        item_id = _value(item, "id")
        href = _review_query(token, view=view, query=query, channel=channel, row_id=item_id)
        current = " current" if str(item_id) == str(row_id) else ""
        title = _value(item, "matched") or _value(item, "chat_title") or f"Job {item_id}"
        job_items.append(
            f'<li class="{current.strip()}"><a href="{_e(href)}">{_e(title)}</a>'
            f'<span class="sub">{_e(_value(item, "chat_title"))} · '
            f'score={_score_cell(_value(item, "match_score"))} · '
            f'deadline={_e(_value(item, "deadline") or "unknown")}</span></li>'
        )
    sidebar = (
        '<aside class="card job-list"><strong>Jobs in this view</strong>'
        f'<span class="sub"> {len(jobs)} jobs · select one to review</span>'
        f'<ul class="queue">{"".join(job_items)}</ul></aside>'
    )
    body = f"""
<div class="review-layout"><section>
<div class="row" style="margin-bottom:14px">{tabs}
  <span class="muted">[{index}/{total}] · id={_e(row_id)}</span>
</div>
{search}
{notice}
<div class="card">
  <div class="row">
    <span class="channel">{_e(_value(row, "chat_title"))}</span>
    {_badges(entry)}
  </div>
  <dl class="meta" style="margin-top:12px">
    <dt>matched rules</dt><dd>{_e(_value(row, "matched"))}</dd>
    <dt>match score</dt><dd>{score_display} <span class="sub">profile fit, not hiring odds</span></dd>
    <dt>deadline</dt><dd>{_deadline_cell(_value(row, "deadline", None))}</dd>
    <dt>posted</dt><dd>{_e(posted)}</dd>
    {trashed_at}
    <dt>telegram</dt><dd>{f'<a href="{_e(link)}" target="_blank" rel="noreferrer">{_e(link)}</a>' if link else '(no stored link)'}</dd>
    <dt>row id</dt><dd><code>{_e(row_id)}</code> · message #{_e(_value(row, "message_id"))}</dd>
  </dl>
  {deadline_editor}
  <div style="margin-top:14px">{actions}</div>
  {show_block}
</div>
{telegram_content}

<div class="card">
  <strong>Posting text — one box for every action</strong>
  <p class="muted" style="margin:6px 0 10px">
    Telegram is usually only the teaser. Open (o), copy the listing, paste it
    here. Choose the note status and application date below. Note only never
    includes a cover letter; adding one is a separate explicit action.
  </p>
  <form method="post" action="/job/{_e(row_id)}/run">
    {_hidden_filters(token, view, query, channel)}
    <textarea id="posting-input" name="posting" placeholder="paste the full posting here">{_e(posting)}</textarea>
    {note_status_controls}
    <div class="row" style="margin-top:10px">
      <button class="primary" id="act-a" name="action" value="tailor">Apply — CV + letter (a)</button>
      <button id="act-l" name="action" value="letter">Letter only (l)</button>
      <button id="act-j" name="action" value="note">Note only (j)</button>
      <button name="action" value="check_existing">Check documented (read-only)</button>
      <button name="action" value="note_applied">Note as applied + include cover letter</button>
      <button name="action" value="note_update">Update existing note (no letter)</button>
    </div>
  </form>
</div>

{artifacts}
{upcoming_html}
</section>{sidebar}</div>
"""
    return _layout(
        f"[{index}/{total}] {_value(row, 'chat_title')} · JobSaver",
        body,
        token=token,
        counts=counts,
        auto_open=auto_open and bool(deep or link),
    )


def render_analysis(
    *, token: str, rows: list[Mapping[str, Any]], counts: Mapping[str, int],
    rules: list[str], decision: str = "", query: str = "", message: str = "",
    undo_id: int = 0,
    from_date: str = "", to_date: str = "", total: int = 0,
    page: int = 1, page_size: int = 100,
    minimum_score: float = 0.70,
) -> bytes:
    nav = []
    for key, label in (("", "All"), ("INCLUDE", "Included"), ("EXCLUDE", "Excluded"), ("UNMATCHED", "Unmatched")):
        qs = urlencode({"t": token, "decision": key, "q": query})
        nav.append(f'<a class="btn" href="/analysis?{_e(qs)}">{label} ({sum(counts.values()) if not key else counts.get(key, 0)})</a>')

    cards: list[str] = []
    analysis_context = (
        f'<input type="hidden" name="decision" value="{_e(decision)}">'
        f'<input type="hidden" name="q" value="{_e(query)}">'
        f'<input type="hidden" name="page" value="{int(page)}">'
    )
    for row in rows:
        result = str(row.get("decision") or "UNMATCHED")
        matched = json.loads(str(row.get("matched_rules") or "[]"))
        saved_id = row.get("_saved_row_id")
        saved_deleted = bool(row.get("_saved_deleted"))
        saved_score_hidden = bool(row.get("_saved_score_hidden"))
        link = str(row.get("link") or "")
        match_score = row.get("match_score")
        local_action = ""
        if result == "INCLUDE" and (not saved_id or saved_deleted or row.get("_saved_archived")):
            local_action = f'''<form method="post" action="/analysis/item/{int(row['id'])}/action">
              {_token_input(token)}{analysis_context}<input type="hidden" name="action" value="promote">
              <button class="primary" type="submit">Add / restore to active review</button></form>'''
        elif saved_id and not saved_deleted:
            local_action = f'<a class="btn" href="/job/{int(saved_id)}?t={quote(token)}">Open review job</a> '
            if result != "INCLUDE":
                local_action += f'''<form method="post" action="/analysis/item/{int(row['id'])}/action">
                  {_token_input(token)}{analysis_context}<input type="hidden" name="action" value="trash">
                  <button class="danger" type="submit">Trash false positive</button></form>'''
        elif saved_deleted:
            local_action = (
                f'''<form method="post" action="/analysis/item/{int(row['id'])}/action">
                  {_token_input(token)}{analysis_context}<input type="hidden" name="action" value="undo_trash">
                  <button type="submit">Undo trash</button></form>'''
                if undo_id == int(row["id"])
                else '<span class="muted">Already in Trash</span>'
            )
        if saved_score_hidden:
            local_action = (
                '<span class="muted">Below cutoff · hidden from active jobs</span> '
                + local_action
            )
        text = str(row.get("text") or "")
        cards.append(f'''
<article class="card audit-card">
  <div class="row"><strong class="channel">{_e(row.get('chat_title') or 'Unknown channel')}</strong>
    <span class="chip {'ok' if result == 'INCLUDE' else 'warn' if result == 'EXCLUDE' else ''}">{_e(result)}</span>
    <span class="chip">score {_score_cell(match_score)}</span>
    <span class="sub">#{_e(row.get('message_id'))} · {_e(row.get('message_date') or '')}</span></div>
  <p><strong>Why:</strong> {_e(row.get('reason') or '')}</p>
  <p><strong>Rules that matched:</strong> {_e(', '.join(matched) if matched else 'none')}</p>
  <details><summary>Full post text ({len(text)} characters)</summary><pre class="show">{_e(text)}</pre></details>
  <div class="row" style="margin-top:10px">{f'<a class="btn" href="{_e(link)}" target="_blank" rel="noreferrer">Open Telegram post</a>' if link else ''}{local_action}</div>
</article>''')
    content = "".join(cards) if cards else '<div class="empty">No scanned posts match this view yet. Run a historical audit below or scan jobs normally; future scans are recorded automatically.</div>'
    notice = f'<div class="card">{_e(message)}</div>' if message else ""
    pages = max(1, (total + page_size - 1) // page_size)
    pager = ""
    if total:
        prev_link = urlencode({"t": token, "decision": decision, "q": query, "page": max(1, page - 1)})
        next_link = urlencode({"t": token, "decision": decision, "q": query, "page": min(pages, page + 1)})
        pager = f'<div class="row" style="margin:10px 0"><span class="muted">Showing {(page-1)*page_size+1}–{min(page*page_size,total)} of {total}</span> <a class="btn" href="/analysis?{_e(prev_link)}">Previous</a> <span>Page {page} of {pages}</span> <a class="btn" href="/analysis?{_e(next_link)}">Next</a></div>'
    body = f'''
{notice}
<section class="card">
  <h2>Rule analysis</h2>
  <p>Posts examined: {sum(counts.values())} · Included: {counts.get('INCLUDE', 0)} · Excluded: {counts.get('EXCLUDE', 0)} · Unmatched: {counts.get('UNMATCHED', 0)}</p>
  <p class="hint">The AI classifier is primary during scans. This editor controls fallback rules; reevaluating here uses the keyword matcher only. Use @tier:1–@tier:4 lines to start each group. Tier 1 decides on one hit; Tiers 2–4 need the configured number of distinct positive or negative hits within that tier.</p>
  <form method="post" action="/analysis/rules/action">
    {_token_input(token)}
    <label for="analysis-rules"><strong>Tiered rules</strong> (one per line; use @tier:1–@tier:4 markers and prefix exclusions with !)</label>
    <textarea id="analysis-rules" name="rules" spellcheck="false">{_e(chr(10).join(rules))}</textarea>
    <div class="row"><button class="primary" type="submit">Save rules and reevaluate with fallback</button></div>
  </form>
  <form method="post" action="/analysis/recheck/action" style="margin-top:8px">
    {_token_input(token)}<button type="submit">Reevaluate all audited posts with fallback rules</button>
  </form>
</section>
<section class="card">
  <h2>Match score cutoff</h2>
  <p>Scores are profile-fit estimates from 0 to 1. Python includes scored posts at or above the cutoff. Moving it updates the audit decisions and active review list from scores already stored; it does not call the model again.</p>
  <form method="post" action="/analysis/score/action" class="row">
    {_token_input(token)}
    <label for="minimum-score">Minimum score</label>
    <input id="minimum-score" type="range" name="minimum_score" min="0" max="1" step="0.01" value="{minimum_score:.2f}"
      oninput="document.getElementById('minimum-score-value').textContent=Number(this.value).toFixed(2)">
    <output id="minimum-score-value">{minimum_score:.2f}</output>
    <button class="primary" type="submit">Apply and refresh active jobs</button>
  </form>
</section>
<section class="card">
  <h2>Audit older Telegram posts</h2>
  <p>Fetch posts from your configured channels and classify them with agent_filter_jobs when enabled; the keyword rules are the fallback. This does not change the review list or scan checkpoints. Results are saved locally and can be rerun safely.</p>
  <form method="post" action="/analysis/rescan/action" class="search">
    {_token_input(token)}
    <label>From <input type="date" name="from" value="{_e(from_date)}" required></label>
    <label>To <input type="date" name="to" value="{_e(to_date)}" required></label>
    <button class="primary" type="submit">Audit this date range</button>
  </form>
</section>
<form class="search" method="get" action="/analysis">
  {_token_input(token)}<input type="search" name="q" value="{_e(query)}" placeholder="Search post text, rules, or channel">
  <button type="submit">Search audit</button>
</form>
<div class="row" style="margin-bottom:12px">{''.join(nav)}</div>
{pager}
{content}
{pager}
'''
    return _layout("JobSaver rule analysis", body, token=token, counts="Scan decisions")


def render_run(
    run: Mapping[str, Any], *, token: str, row_id: Any,
    view: str = "active", query: str = "", channel: str = "",
) -> bytes:
    status = run["status"]
    lines = "\n".join(run["lines"][-400:])
    elapsed = run.get("seconds")
    if status == "running":
        refresh = '<meta http-equiv="refresh" content="2">'
        heading = f"Running {_e(run['kind'])}… ({elapsed:.0f}s)" if elapsed else f"Running {_e(run['kind'])}…"
        result = ""
    else:
        refresh = ""
        heading = f"Finished — {_e(run['kind'])}"
        color = "#a6e3b8" if run.get("ok") else "#ffb4b4"
        summary = run.get("summary") or ""
        changed = run.get("changed") or []
        items = "".join(f"<li><code>{_e(item)}</code></li>" for item in changed)
        result = (
            f'<div class="card" style="border-color:{color};color:{color}">{_e(summary)}</div>'
            + (f'<div class="card"><strong>Files written or changed</strong><ul>{items}</ul></div>' if items else "")
        )

    back = (
        _review_query(token, view=view, query=query, channel=channel, row_id=row_id)
        if row_id else _review_query(token, view=view, query=query, channel=channel)
    )
    body = f"""
{refresh}
<p class="muted"><a href="{back}">← back to the review</a></p>
<h2 style="font-size:16px;margin:8px 0 12px">{heading}</h2>
{result}
<pre class="log">{_e(lines) or '(no output yet)'}</pre>
<div class="row" style="margin-top:14px"><a class="btn" href="{back}">Back to the review</a></div>
"""
    return _layout("Agent run · JobSaver", body, token=token)


def render_message(title: str, text: str, *, token: str, status: str = "ok") -> bytes:
    body = (
        f'<div class="card"><strong>{_e(title)}</strong>'
        f'<p class="muted">{_e(text)}</p>'
        f'<p><a class="btn" href="/?{urlencode({"t": token})}">Back to the review</a></p></div>'
    )
    return _layout(title, body, token=token)


# --------------------------------------------------------------------------- #
# Agent runs
# --------------------------------------------------------------------------- #
class _Run:
    """One agent run: its output lines, its status, and what it produced."""

    def __init__(self, kind: str, row_id: Any):
        self.id = secrets.token_urlsafe(8)
        self.kind = kind
        self.row_id = row_id
        self.view = "active"
        self.query = ""
        self.channel = ""
        self.status = "running"
        self.started = time.monotonic()
        self.lines: list[str] = []
        self.summary = ""
        self.changed: list[str] = []
        self.ok = False
        self.error = ""
        self.lock = threading.Lock()

    def add(self, text: str) -> None:
        with self.lock:
            self.lines.append(text)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "id": self.id,
                "kind": self.kind,
                "row_id": self.row_id,
                "view": self.view,
                "query": self.query,
                "channel": self.channel,
                "status": self.status,
                "lines": list(self.lines),
                "summary": self.summary,
                "changed": list(self.changed),
                "ok": self.ok,
                "error": self.error,
                "seconds": time.monotonic() - self.started,
            }


AGENT_LOCK = threading.Lock()
TELEGRAM_SESSION_LOCK = threading.Lock()
FETCH_LOCK = TELEGRAM_SESSION_LOCK


def _capture_into(run: _Run, original: Any) -> Any:
    """Wrap pipeline.safe_print so the browser sees the agent's output too."""

    def capture(*args: Any, **kwargs: Any) -> None:
        run.add(" ".join(str(arg) for arg in args))
        try:
            original(*args, **kwargs)
        except Exception:  # noqa: BLE001 - a console problem must not kill the run
            pass

    return capture


def _resolve_posting(
    row: Mapping[str, Any] | None, entry: Mapping[str, Any], body: str
) -> tuple[Optional[Path], str]:
    """Return (posting file, error). Reuse the recorded file when nothing was pasted."""
    text = (body or "").strip()
    if not text:
        recorded = entry.get("posting")
        if recorded:
            path = Path(recorded)
            if not path.is_absolute():
                path = pipeline.VAULT_ROOT / recorded
            if path.is_file():
                return path, ""
        return None, "Paste the full posting first (or tailor it once so the text is kept)."

    path = pipeline.write_posting(
        text,
        link=_value(row, "link") if row is not None else None,
        channel=_value(row, "chat_title") if row is not None else None,
        posted=_value(row, "message_date") if row is not None else None,
    )
    return path, ""


def _run_agent(
    config: AppConfig,
    run: _Run,
    row: Mapping[str, Any] | None,
    body: str,
    action: str,
    status: str = "",
    applied_date: str = "",
) -> None:
    with AGENT_LOCK:
        _run_agent_locked(config, run, row, body, action, status, applied_date)


def _note_outcome_succeeded(outcome: pipeline.RunOutcome) -> bool:
    """Only treat a note run as successful when the agent confirms a write/update."""
    if outcome.exit_code != 0:
        return False
    wrote_note = any(item.startswith(NOTES_PREFIX) for item in outcome.changed)
    reported_write = any(
        re.match(r"^\s*ACTION:\s*(?:created|updated)\b", line, re.IGNORECASE)
        for line in outcome.output
    )
    return wrote_note or reported_write


def _run_existing_check(run: _Run, posting: str) -> None:
    """Check the vault with jobnote's matcher, without invoking a model or writing."""
    with AGENT_LOCK:
        run.add("Read-only jobnote match check; no model or note writes.")
        try:
            result = pipeline.check_existing(posting)
        except Exception as exc:  # noqa: BLE001 - distinguish a failed probe from no match
            run.error = str(exc)
            run.summary = f"Could not check whether this job is documented: {exc}"
            run.status = "failed"
            run.add(run.summary)
            return

        match = result.get("match") if result.get("strong") else None
        if isinstance(match, dict):
            path = str(match.get("path") or "(matched note path unavailable)")
            details = " · ".join(
                value for value in (
                    str(match.get("role") or ""),
                    str(match.get("org") or ""),
                    f"status: {match.get('status')}" if match.get("status") else "",
                ) if value
            )
            run.summary = f"Already documented: {path}" + (f" ({details})" if details else "")
            run.add(run.summary)
            for reason in match.get("reasons", []):
                run.add(f"Match reason: {reason}")
        else:
            run.summary = "No strong match found; this job is not currently documented according to jobnote."
            run.add(run.summary)
            for candidate in result.get("matches", []):
                if isinstance(candidate, dict):
                    run.add(
                        "Possible match: "
                        + str(candidate.get("path") or "(unknown note)")
                        + " — "
                        + "; ".join(str(reason) for reason in candidate.get("reasons", []))
                    )
        run.ok = True
        run.status = "done"


class _RunLogHandler(logging.Handler):
    def __init__(self, run: _Run):
        super().__init__(level=logging.INFO)
        self.run = run
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(("jobsaver", "telethon")):
            self.run.add(self.format(record))


def _run_fetch(config: AppConfig, run: _Run) -> None:
    """Run the same checkpoint-aware scan as the CLI, for one pass."""
    with FETCH_LOCK:
        handler = _RunLogHandler(run)
        root = logging.getLogger()
        original_print = runner_module.safe_print
        root.addHandler(handler)
        runner_module.safe_print = _capture_into(run, original_print)
        run.add("Starting one scan pass for new jobs…")
        try:
            asyncio.run(JobSaver(config).run(once=True))
            run.ok = True
            run.status = "done"
            run.summary = "Fetch completed. Return to the review to see the refreshed job list."
        except Exception as exc:  # noqa: BLE001 - keep the review server alive
            run.error = str(exc)
            run.status = "failed"
            run.summary = f"Fetch failed: {exc}"
            run.add(f"ERROR: {exc}")
        finally:
            runner_module.safe_print = original_print
            root.removeHandler(handler)


def _run_audit_range(config: AppConfig, run: _Run, start: datetime, end: datetime) -> None:
    """Read a historical window from Telegram and record local rule decisions."""
    with FETCH_LOCK:
        handler = _RunLogHandler(run)
        root = logging.getLogger()
        original_print = runner_module.safe_print
        root.addHandler(handler)
        runner_module.safe_print = _capture_into(run, original_print)
        saver = JobSaver(config)
        try:
            run.add(f"Auditing Telegram posts from {start.date()} through {end.date()}…")
            total = asyncio.run(saver.audit_history(start, end))
            run.ok = True
            run.status = "done"
            run.summary = f"Audited {total} posts. Review the Include, Exclude, and Unmatched lists in Rule analysis."
        except Exception as exc:  # noqa: BLE001 - report failure in the browser run page
            run.error = str(exc)
            run.status = "failed"
            run.summary = f"Historical audit failed: {exc}"
            run.add(f"ERROR: {exc}")
        finally:
            try:
                saver.store.close()
            except Exception:  # noqa: BLE001
                pass
            runner_module.safe_print = original_print
            root.removeHandler(handler)


async def _fetch_telegram_text(config: AppConfig, row: Mapping[str, Any]) -> str:
    """Fetch only message text; Telethon does not download attached media here."""
    saver = JobSaver(config)
    try:
        await saver.client.connect()
        await saver.ensure_authorized()
        entity = await saver.resolve(str(_value(row, "chat_id")))
        message = await saver.client.get_messages(
            entity, ids=int(_value(row, "message_id", 0))
        )
        if not message:
            raise RuntimeError("The Telegram post is no longer available.")
        # `Message.text` applies Telethon's default Markdown parse mode and
        # injects `**` / markdown link syntax. `Message.message` is the raw text
        # Telegram stored, with the original URLs and line breaks intact.
        body = (getattr(message, "message", None) or "").strip()
        if not body:
            body = (getattr(message, "text", None) or "").strip()
        if not body:
            raise RuntimeError("This post has no text content; media is not loaded.")
        entity_links = [
            str(url)
            for entity in (getattr(message, "entities", None) or [])
            if (url := getattr(entity, "url", None))
        ]
        missing_links = [url for url in entity_links if url not in body]
        if missing_links:
            body += "\n\n" + "\n".join(missing_links)
        return body
    finally:
        try:
            if saver.client.is_connected():
                await saver.disconnect()
        finally:
            saver.store.close()


def _fetch_telegram_text_worker(server: "ReviewServer", row: Mapping[str, Any]) -> None:
    row_id = int(_value(row, "id", 0))
    try:
        with TELEGRAM_SESSION_LOCK:
            body = asyncio.run(_fetch_telegram_text(server.config, row))
        status, text = "ready", body
    except Exception as exc:  # noqa: BLE001 - show the reason in the review card
        status, text = "error", str(exc)
    with server.telegram_text_lock:
        server.telegram_text_status[row_id] = status
        server.telegram_texts[row_id] = text


def _run_agent_locked(
    config: AppConfig,
    run: _Run,
    row: Mapping[str, Any] | None,
    body: str,
    action: str,
    status: str = "",
    applied_date: str = "",
) -> None:
    original = pipeline.safe_print
    pipeline.safe_print = _capture_into(run, original)
    title = _value(row, "chat_title") if row is not None else "pasted post"
    msg_id = _value(row, "message_id") if row is not None else "-"
    pipeline.safe_print("─" * 60)
    pipeline.safe_print(f"▶ {action} · {title} #{msg_id}")
    try:
        key = pipeline.state_key(row) if row is not None else None
        entry = pipeline.entry_for(key) if key else {}
        path, error = _resolve_posting(row, entry, body)
        if path is None:
            run.error = error
            pipeline.safe_print(f"[!!] {error}")
            run.status = "failed"
            run.summary = error
            return

        pipeline.safe_print(f"  posting: {pipeline.first_line(pipeline.read_posting(path))}")
        pipeline.safe_print(f"  file:    {pipeline.rel(path)}")

        is_note_action = action not in {"tailor", "letter"}
        letter_only = action == "letter"
        if action in ("tailor", "letter"):
            if key:
                pipeline.record(
                    key,
                    posting=pipeline.rel(path),
                    tailored_at=pipeline.now_iso(),
                )
            outcome = pipeline.tailor(path, letter_only=letter_only)
            if outcome.ok and key:
                pipeline.record(key, artifacts=outcome.changed)
        else:
            applied = action == "note_applied"
            outcome = pipeline.note(
                path,
                applied=applied,
                update=(action == "note_update"),
                update_if_exists=action in {"note", "note_applied"},
                status=status,
                applied_date=applied_date,
            )
            note_success = _note_outcome_succeeded(outcome)
            if note_success and key:
                notes = [
                    item for item in outcome.changed if item.startswith(NOTES_PREFIX)
                ]
                pipeline.record(
                    key,
                    note=notes[0] if notes else str(entry.get("note") or ""),
                    applied=status == "applied",
                    status=status,
                    applied_date=applied_date,
                    note_at=pipeline.now_iso(),
                )
            if note_success and status == "applied" and row is not None:
                with Store(config.database) as store:
                    store.archive_saved(row["chat_id"], row["message_id"], archived=True)
                pipeline.safe_print("  archived: applied jobs are removed from the active review list")

        operation_ok = note_success if is_note_action else outcome.ok
        run.ok = operation_ok
        run.summary = outcome.summary()
        if is_note_action and not operation_ok:
            run.summary = (
                f"{outcome.agent}: failed (exit {outcome.exit_code}) in {outcome.seconds:.0f}s"
                if outcome.exit_code != 0
                else f"{outcome.agent}: no note was created or updated in {outcome.seconds:.0f}s"
            )
        if operation_ok and status == "applied" and is_note_action and row is not None:
            run.summary += " · moved to Archive; removed from the active list"
        run.changed = outcome.changed
        if operation_ok:
            run.status = "done"
        else:
            run.status = "failed"
            duplicate = pipeline.duplicate_path(outcome)
            if duplicate and key:
                run.summary += f" · existing note: {duplicate}"
                pipeline.record(key, duplicate=duplicate)
    except Exception as exc:  # noqa: BLE001 - report it in the page, keep serving
        run.error = str(exc)
        run.status = "failed"
        run.summary = f"failed: {exc}"
    finally:
        pipeline.safe_print = original
        pipeline.safe_print("─" * 60)


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #
class ReviewServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], config: AppConfig, token: str):
        super().__init__(address, ReviewHandler)
        self.config = config
        self.token = token
        self.runs: dict[str, _Run] = {}
        self.last_postings: dict[int, str] = {}
        self.runs_lock = threading.Lock()
        self.analysis_lock = threading.Lock()
        self.fetch_run_id: str | None = None
        self.telegram_texts: dict[int, str] = {}
        self.telegram_text_status: dict[int, str] = {}
        self.telegram_text_lock = threading.Lock()


class ReviewHandler(BaseHTTPRequestHandler):
    server: ReviewServer
    protocol_version = "HTTP/1.1"
    server_version = "JobSaverUI/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def handle(self) -> None:
        # Browsers may close a connection after navigating away or refreshing.
        # Treat that as a normal disconnect instead of dumping a traceback.
        try:
            super().handle()
        except ConnectionError:
            self.close_connection = True

    def _send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _error_page(self, status: int, message: str, token: str = "") -> None:
        if token:
            body = render_message("Not found" if status == 404 else "Error", message, token=token)
        else:
            body = f"<h1>{status}</h1><p>{_e(message)}</p>".encode("utf-8")
        self._send(status, body)

    def _store(self) -> Store:
        return Store(self.server.config.database)

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        name = (urlsplit(f"//{host}").hostname or "").lower()
        if name in {"127.0.0.1", "localhost", "::1", ""}:
            return True

        bind_host = str(self.server.server_address[0]).lower()
        if name == bind_host:
            return True
        if bind_host in {"0.0.0.0", "::"}:
            try:
                address = ipaddress.ip_address(name.split("%", 1)[0])
            except ValueError:
                return False
            return address.is_private or address.is_link_local
        return False

    def _body(self) -> dict[str, str]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > MAX_BODY_BYTES:
            return {}
        raw = self.rfile.read(length)
        try:
            text = raw.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return {}
        parsed = parse_qs(text, keep_blank_values=True)
        return {key: values[0] for key, values in parsed.items() if values}

    def do_GET(self) -> None:  # noqa: N802
        self._route("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._route("POST")

    def _route(self, method: str) -> None:
        if not self._host_ok():
            self._error_page(403, "This UI only answers on 127.0.0.1.")
            return

        parsed = urlparse(self.path)
        params = {key: values[0] for key, values in parse_qs(parsed.query).items() if values}
        form = self._body() if method == "POST" else {}
        token = str(form.get("t") or params.get("t") or "")

        if not secrets.compare_digest(token, self.server.token):
            self._error_page(
                403, "Missing or wrong token. Use the URL that --web printed."
            )
            return

        path = parsed.path.rstrip("/") or "/"
        try:
            if method == "GET" and path == "/":
                self._review(params, token)
            elif method == "GET" and path == "/analysis":
                self._analysis(params, token)
            elif method == "POST" and path == "/analysis/rules/action":
                self._save_analysis_rules(form, token)
            elif method == "POST" and path == "/analysis/recheck/action":
                self._reevaluate_analysis(token)
            elif method == "POST" and path == "/analysis/score/action":
                self._save_score_threshold(form, token)
            elif method == "POST" and path == "/analysis/rescan/action":
                self._rescan_analysis(form, token)
            elif method == "POST" and path.startswith("/analysis/item/") and path.endswith("/action"):
                self._analysis_item_action(path, form, token)
            elif method == "GET" and path.startswith("/job/") and path.endswith("/text"):
                self._post_text_status(path, token)
            elif method == "GET" and path.startswith("/job/"):
                self._show(path, params, token)
            elif method == "POST" and path.startswith("/job/") and path.endswith("/action"):
                self._action(path, form, token)
            elif method == "POST" and path.startswith("/job/") and path.endswith("/run"):
                self._start_run(path, form, token)
            elif method == "POST" and path == "/paste/run":
                self._start_paste(form, token)
            elif method == "POST" and path == "/fetch":
                self._start_fetch(token)
            elif method == "GET" and path.startswith("/run/"):
                self._show_run(path, token)
            else:
                self._error_page(404, "No such page.", token)
        except ConnectionError:
            return
        except Exception as exc:  # noqa: BLE001 - never take the server down
            self._error_page(500, f"Something went wrong: {exc}", token)

    def _channels(self, rows: list[Any]) -> list[str]:
        return sorted({str(_value(row, "chat_title")) for row in rows if _value(row, "chat_title")})

    def _queue(self, view: str, query: str, channel: str) -> tuple[list[Any], int, int, int]:
        with self._store() as store:
            rows = list(store.trash_jobs() if view == "trash" else store.review_jobs(null_first=True, archived=(view == "archive")))
            total_saved = store.count_saved()
            total_archived = store.count_archived()
            total_trashed = store.count_trashed()
        return _filter_rows(rows, query=query, channel=channel), total_saved, total_archived, total_trashed

    def _pick(self, rows: list[Any], wanted: str) -> tuple[Optional[Any], int]:
        if not rows:
            return None, 0
        if wanted:
            try:
                key = int(wanted)
            except ValueError:
                key = None
            if key is not None:
                for index, row in enumerate(rows, 1):
                    if int(_value(row, "id", 0)) == key:
                        return row, index
        return rows[0], 1

    def _review_page(
        self,
        token: str,
        *,
        view: str,
        query: str,
        channel: str,
        wanted_id: str,
        auto_open: bool,
        message: str = "",
        undo_id: str = "",
        paused: bool = False,
    ) -> None:
        rows, total_saved, total_archived, total_trashed = self._queue(view, query, channel)
        row, index = (None, 0) if paused else self._pick(rows, wanted_id)
        entry: Mapping[str, Any] = {}
        posting = ""
        upcoming: list[Any] = []
        previous_id: Optional[int] = None
        telegram_text = ""
        telegram_text_status = "loading"
        telegram_text_url = ""
        if row is not None:
            key = pipeline.state_key(row)
            entry = pipeline.entry_for(key)
            posting = _posting_text(row, entry, self.server.last_postings.get(int(row["id"]), ""))
            upcoming = rows[index:]
            previous_id = _previous_id(rows, int(row["id"]))
            telegram_text, telegram_text_status = self._ensure_post_text(row)
            telegram_text_url = f"/job/{int(row['id'])}/text?{urlencode({'t': token})}"
            # Start fetching both neighbors while the current post is open.
            if index > 1:
                self._ensure_post_text(rows[index - 2])
            if index < len(rows):
                self._ensure_post_text(rows[index])
        body = render_review(
            row,
            token=token,
            view=view,
            query=query,
            channel=channel,
            index=index,
            total=len(rows),
            upcoming=upcoming,
            previous_id=previous_id,
            jobs=rows,
            entry=entry,
            posting=posting,
            telegram_text=telegram_text,
            telegram_text_status=telegram_text_status,
            telegram_text_url=telegram_text_url,
            auto_open=auto_open,
            channels=self._channels(rows),
            total_saved=total_saved,
            total_archived=total_archived,
            total_trashed=total_trashed,
            message=message,
            undo_id=undo_id,
            paused=paused,
        )
        self._send(200, body)

    def _ensure_post_text(self, row: Mapping[str, Any]) -> tuple[str, str]:
        row_id = int(_value(row, "id", 0))
        with self.server.telegram_text_lock:
            status = self.server.telegram_text_status.get(row_id)
            if status is None:
                status = "loading"
                self.server.telegram_text_status[row_id] = status
                thread = threading.Thread(
                    target=_fetch_telegram_text_worker,
                    args=(self.server, dict(row)),
                    daemon=True,
                    name=f"jobsaver-post-text-{row_id}",
                )
                thread.start()
            return self.server.telegram_texts.get(row_id, ""), status

    def _post_text_status(self, path: str, token: str) -> None:
        try:
            row_id = int(path[len("/job/") : -len("/text")])
        except ValueError:
            self._send(404, b'{"status":"error","html":"Unknown saved post."}', "application/json; charset=utf-8")
            return
        row = self._row(str(row_id))
        if row is None:
            status, text = "error", "That saved post no longer exists."
        else:
            text, status = self._ensure_post_text(row)
        payload = {"status": status, "html": _post_text_markup(text, status)}
        self._send(
            200,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _review(self, params: Mapping[str, str], token: str) -> None:
        view = params.get("view") if params.get("view") in {"archive", "trash"} else "active"
        self._review_page(
            token,
            view=view,
            query=params.get("q", ""),
            channel=params.get("channel", ""),
            wanted_id=params.get("id", ""),
            auto_open=params.get("open") == "1",
            message=params.get("msg", ""),
            undo_id=params.get("undo", "") if params.get("undo", "").isdigit() else "",
            paused=params.get("done") == "1",
        )

    def _analysis(self, params: Mapping[str, str], token: str, message: str = "") -> None:
        decision = params.get("decision", "")
        if decision not in {"", "INCLUDE", "EXCLUDE", "UNMATCHED"}:
            decision = ""
        query = params.get("q", "")
        try:
            page = max(1, int(params.get("page", "1")))
        except ValueError:
            page = 1
        page_size = 25
        with self._store() as store:
            counts = store.scan_audit_counts()
            total = store.count_scan_audit(decision=decision, query=query)
            page = min(page, max(1, (total + page_size - 1) // page_size))
            raw_rows = store.scan_audit_jobs(
                decision=decision, query=query, limit=page_size, offset=(page - 1) * page_size
            )
            rows: list[dict[str, Any]] = []
            for raw in raw_rows:
                item = dict(raw)
                saved = store.find_saved(int(item["chat_id"]), int(item["message_id"]))
                item["_saved_row_id"] = int(saved["id"]) if saved else None
                item["_saved_deleted"] = bool(saved["deleted_at"]) if saved else False
                item["_saved_archived"] = bool(saved["archived_at"]) if saved else False
                item["_saved_score_hidden"] = bool(saved["score_hidden"]) if saved else False
                rows.append(item)
        today = datetime.now(self.server.config.scan.tz).date()
        self._send(200, render_analysis(
            token=token, rows=rows, counts=counts, rules=list(self.server.config.filters.rules),
            decision=decision, query=query, message=message or params.get("msg", ""),
            undo_id=int(params.get("undo", "0")) if params.get("undo", "0").isdigit() else 0,
            from_date=(today - timedelta(days=120)).isoformat(), to_date=today.isoformat(),
            total=total, page=page, page_size=page_size,
            minimum_score=self.server.config.ai_filter.minimum_score,
        ))

    def _save_analysis_rules(self, form: Mapping[str, str], token: str) -> None:
        rules = [line.strip() for line in form.get("rules", "").splitlines() if line.strip()]
        if not rules:
            self._error_page(400, "Add at least one matching rule.", token)
            return
        updated_filters = replace(self.server.config.filters, rules=rules)
        try:
            new_matcher = KeywordMatcher(updated_filters)
        except ValueError as exc:
            self._error_page(400, f"Rules were not saved: {exc}", token)
            return
        with self.server.analysis_lock:
            try:
                write_list(self.server.config.config_path, "rules", rules, "filters")
            except ConfigFileError as exc:
                self._error_page(400, f"Rules were not saved: {exc}", token)
                return
            self.server.config.filters.rules = rules
            with self._store() as store:
                updated = store.reevaluate_scan_audit(new_matcher)
        self._redirect(f"/analysis?{urlencode({'t': token, 'msg': f'Saved {len(rules)} rules and reevaluated {updated} posts with keyword fallback.'})}")

    def _reevaluate_analysis(self, token: str) -> None:
        with self.server.analysis_lock:
            matcher = KeywordMatcher(self.server.config.filters)
            with self._store() as store:
                updated = store.reevaluate_scan_audit(matcher)
        self._redirect(f"/analysis?{urlencode({'t': token, 'msg': f'Reevaluated {updated} posts with keyword fallback rules.'})}")

    def _save_score_threshold(self, form: Mapping[str, str], token: str) -> None:
        try:
            minimum_score = float(form.get("minimum_score", ""))
        except (TypeError, ValueError):
            self._error_page(400, "Choose a score from 0.00 to 1.00.", token)
            return
        if not 0.0 <= minimum_score <= 1.0:
            self._error_page(400, "Choose a score from 0.00 to 1.00.", token)
            return
        minimum_score = round(minimum_score, 2)
        with self.server.analysis_lock:
            try:
                write_scalar(
                    self.server.config.config_path,
                    "minimum_score",
                    minimum_score,
                    "ai_filter",
                )
            except ConfigFileError as exc:
                self._error_page(400, f"Score cutoff was not saved: {exc}", token)
                return
            self.server.config.ai_filter.minimum_score = minimum_score
            with self._store() as store:
                changed = store.apply_score_threshold(minimum_score)
        msg = (
            f"Cutoff set to {minimum_score:.2f}. Active review list refreshed: "
            f"{changed['active']} jobs ({changed['added']} newly added; "
            f"{changed['hidden']} below cutoff)."
        )
        self._redirect(f"/?{urlencode({'t': token, 'msg': msg})}")

    def _analysis_item_action(self, path: str, form: Mapping[str, str], token: str) -> None:
        try:
            audit_id = int(path[len("/analysis/item/") : -len("/action")])
        except ValueError:
            self._error_page(400, "Invalid analysis post id.", token)
            return
        action = form.get("action")
        undo_id = 0
        with self._store() as store:
            if action == "promote":
                saved_id = store.promote_scan_audit(
                    audit_id, self.server.config.filters.exclude_symbol
                )
                msg = "Post added to the active review list." if saved_id else "Only currently included posts can be added."
            elif action == "trash":
                changed = store.trash_scan_audit_post(audit_id)
                msg = "False positive moved to Trash; audit history was kept." if changed else "No active local job was changed."
                if changed:
                    undo_id = audit_id
            elif action == "undo_trash":
                audit = store.get_scan_audit(audit_id)
                saved = (
                    store.find_saved(int(audit["chat_id"]), int(audit["message_id"]))
                    if audit else None
                )
                changed = bool(
                    saved and saved["deleted_at"]
                    and store.restore_deleted(int(audit["chat_id"]), int(audit["message_id"]))
                )
                msg = "Trash undone; the job was restored." if changed else "This job is no longer in Trash."
            else:
                self._error_page(400, "Unknown analysis action.", token)
                return
        params = {
            "t": token, "msg": msg,
            "decision": form.get("decision", ""),
            "q": form.get("q", ""),
            "page": form.get("page", "1") if form.get("page", "1").isdigit() else "1",
        }
        if undo_id:
            params["undo"] = str(undo_id)
        self._redirect(f"/analysis?{urlencode(params)}")

    def _rescan_analysis(self, form: Mapping[str, str], token: str) -> None:
        try:
            from_day = date.fromisoformat(form.get("from", ""))
            to_day = date.fromisoformat(form.get("to", ""))
        except ValueError:
            self._error_page(400, "Choose valid start and end dates.", token)
            return
        if to_day < from_day:
            self._error_page(400, "The end date must be on or after the start date.", token)
            return
        zone = self.server.config.scan.tz
        start = datetime.combine(from_day, dt_time.min, tzinfo=zone)
        end = datetime.combine(to_day, dt_time.max, tzinfo=zone)
        run = _Run("historical rule audit", None)
        run.view = "active"
        with self.server.runs_lock:
            self.server.runs[run.id] = run
        threading.Thread(
            target=_run_audit_range, args=(self.server.config, run, start, end),
            daemon=True, name="jobsaver-rule-audit",
        ).start()
        self._redirect(f"/run/{run.id}?t={quote(token)}")

    def _row(self, row_id: str) -> Optional[Any]:
        try:
            key = int(row_id)
        except ValueError:
            return None
        with self._store() as store:
            return store.get_retained(key)

    def _show(self, path: str, params: Mapping[str, str], token: str) -> None:
        row_id = path[len("/job/") :]
        row = self._row(row_id)
        if row is None:
            self._error_page(404, "That saved post no longer exists.", token)
            return
        view = "trash" if _value(row, "deleted_at", None) else ("archive" if _value(row, "archived_at", None) else "active")
        self._review_page(
            token,
            view=view,
            query=params.get("q", ""),
            channel=params.get("channel", ""),
            wanted_id=str(_value(row, "id")),
            auto_open=params.get("open") == "1",
            message=params.get("msg", ""),
        )

    def _action(self, path: str, form: Mapping[str, str], token: str) -> None:
        row_id = path[len("/job/") : -len("/action")]
        row = self._row(row_id)
        if row is None:
            self._error_page(404, "That saved post no longer exists.", token)
            return
        view = form.get("view") if form.get("view") in {"archive", "trash"} else "active"
        query = form.get("q", "")
        channel = form.get("channel", "")
        action = form.get("action", "")
        current_id = int(row["id"])
        if action == "set_deadline":
            raw_deadline = form.get("deadline", "").strip()
            if raw_deadline:
                try:
                    raw_deadline = date.fromisoformat(raw_deadline).isoformat()
                except ValueError:
                    self._error_page(400, "Enter a valid deadline date.", token)
                    return
            with self._store() as store:
                store.update_deadline(
                    row["chat_id"], row["message_id"], raw_deadline or None
                )
            destination = _review_query(
                token, view=view, query=query, channel=channel, row_id=current_id
            )
            self._redirect(
                destination
                + "&"
                + urlencode({"msg": "Deadline updated. The review order is refreshed."})
            )
            return
        if action == "undo_trash":
            with self._store() as store:
                restored = store.restore_deleted(row["chat_id"], row["message_id"])
            if not restored:
                self._error_page(409, "This job is no longer in Trash.", token)
                return
            restore_view = "archive" if row["archived_at"] else "active"
            self._redirect(
                _review_query(
                    token, view=restore_view, query=form.get("q", ""),
                    channel=form.get("channel", ""), row_id=current_id,
                )
                + "&"
                + urlencode({"msg": "Trash undone. Job restored."})
            )
            return
        rows, _saved, _archived, _trashed = self._queue(view, query, channel)
        following = _next_id(rows, current_id)
        open_next = action in {"next_open", "delete_open", "archive_open", "restore_open", "restore_trash_open"}
        message = ""
        undo_id = ""

        with self._store() as store:
            if action in {"archive", "archive_open"}:
                store.archive_saved(row["chat_id"], row["message_id"], archived=True)
                message = "Archived — it is now in the archive view."
            elif action in {"restore", "restore_open"}:
                store.archive_saved(row["chat_id"], row["message_id"], archived=False)
                message = "Restored to the review list."
            elif action in {"delete", "delete_open"}:
                changed = store.delete_saved(row["chat_id"], row["message_id"])
                message = (
                    "Moved to Trash. The job and its metadata are retained there."
                    if changed else "This job was already in Trash."
                )
                if changed:
                    undo_id = str(current_id)
            elif action in {"restore_trash", "restore_trash_open"}:
                store.restore_deleted(row["chat_id"], row["message_id"])
                message = "Restored from Trash."
            elif action in {"next", "next_open"}:
                message = ""
            else:
                self._error_page(400, f"Unknown action {action!r}.", token)
                return

        # CLI never wraps: after the last post the walk ends.
        if following is None:
            query_args = {"msg": message or "End of the queue."}
            if undo_id:
                query_args["undo"] = undo_id
            self._redirect(
                _review_query(
                    token,
                    view=view,
                    query=query,
                    channel=channel,
                    done=True,
                )
                + "&"
                + urlencode(query_args)
            )
            return
        query_args = {"msg": message} if message else {}
        if undo_id:
            query_args["undo"] = undo_id
        self._redirect(
            _review_query(
                token,
                view=view,
                query=query,
                channel=channel,
                row_id=following,
                open_next=open_next,
            )
            + (("&" + urlencode(query_args)) if query_args else "")
        )

    def _start_run(self, path: str, form: Mapping[str, str], token: str) -> None:
        row_id = path[len("/job/") : -len("/run")]
        row = self._row(row_id)
        if row is None:
            self._error_page(404, "That saved post no longer exists.", token)
            return

        action = form.get("action", "")
        if action == "check_existing":
            key = pipeline.state_key(row)
            entry = pipeline.entry_for(key)
            posting = form.get("posting", "").strip()
            if not posting and entry.get("posting"):
                recorded = Path(entry["posting"])
                if not recorded.is_absolute():
                    recorded = pipeline.VAULT_ROOT / recorded
                try:
                    posting = pipeline.read_posting(recorded)
                except OSError:
                    posting = ""
            if not posting.strip():
                self._error_page(
                    400,
                    "Paste the full job description into the shared text box before checking; the Telegram teaser alone may not be enough.",
                    token,
                )
                return
            run = _Run("Read-only documented check", row_id)
            run.view = form.get("view", "active")
            run.query = form.get("q", "")
            run.channel = form.get("channel", "")
            with self.server.runs_lock:
                self.server.runs[run.id] = run
            threading.Thread(
                target=_run_existing_check,
                args=(run, posting),
                daemon=True,
                name="jobsaver-check-documented",
            ).start()
            self._redirect(f"/run/{run.id}?t={quote(token)}")
            return

        if action not in {"tailor", "letter", "note", "note_applied", "note_update"}:
            self._error_page(400, f"Unknown action {action!r}.", token)
            return

        posting = form.get("posting", "")
        self.server.last_postings[int(row["id"])] = posting
        status = form.get("status", "researching")
        applied_date = form.get("applied_date", "").strip()
        if action == "note_applied":
            status = "applied"
            if not applied_date:
                applied_date = date.today().isoformat()
        if action in {"note", "note_applied", "note_update"}:
            allowed_statuses = pipeline.note_status_options()
            if status not in allowed_statuses:
                self._error_page(400, "Choose a job note status from the list.", token)
                return
            if status in SUBMITTED_STATUSES:
                if not applied_date:
                    self._error_page(400, "Choose the application date for this submitted status.", token)
                    return
                try:
                    if date.fromisoformat(applied_date).isoformat() != applied_date:
                        raise ValueError
                except ValueError:
                    self._error_page(400, "Enter a valid application date.", token)
                    return
            else:
                applied_date = ""
        self._launch(
            row,
            posting,
            action,
            token,
            form.get("view", "active"),
            query=form.get("q", ""),
            channel=form.get("channel", ""),
            status=status,
            applied_date=applied_date,
        )

    def _start_paste(self, form: Mapping[str, str], token: str) -> None:
        action = form.get("action", "")
        if action not in {"tailor", "letter", "note", "note_applied", "note_update"}:
            self._error_page(400, f"Unknown action {action!r}.", token)
            return
        posting = form.get("posting", "")
        if not posting.strip():
            self._error_page(400, "Paste a posting first.", token)
            return
        # Same as CLI p: not tied to the current saved row. Keep id only so
        # "back to the review" returns to the post you were looking at.
        run = _Run(action, form.get("id") or None)
        run.view = "archive" if form.get("view") == "archive" else "active"
        run.query = form.get("q", "")
        run.channel = form.get("channel", "")
        with self.server.runs_lock:
            self.server.runs[run.id] = run
        thread = threading.Thread(
            target=_run_agent,
            args=(self.server.config, run, None, posting, action),
            daemon=True,
            name=f"jobsaver-paste-{action}",
        )
        thread.start()
        self._redirect(f"/run/{run.id}?t={quote(token)}")

    def _start_fetch(self, token: str) -> None:
        with self.server.runs_lock:
            existing = self.server.runs.get(self.server.fetch_run_id or "")
            if existing is not None and existing.status == "running":
                self._redirect(f"/run/{existing.id}?t={quote(token)}")
                return
            run = _Run("fetch new jobs", None)
            self.server.runs[run.id] = run
            self.server.fetch_run_id = run.id
        threading.Thread(
            target=_run_fetch,
            args=(self.server.config, run),
            daemon=True,
            name="jobsaver-fetch",
        ).start()
        self._redirect(f"/run/{run.id}?t={quote(token)}")

    def _launch(
        self,
        row: Mapping[str, Any] | None,
        posting: str,
        action: str,
        token: str,
        view: str,
        *,
        query: str = "",
        channel: str = "",
        status: str = "",
        applied_date: str = "",
    ) -> None:
        run = _Run(action, _value(row, "id") if row is not None else None)
        run.view = "archive" if view == "archive" else "active"
        run.query = query
        run.channel = channel
        with self.server.runs_lock:
            self.server.runs[run.id] = run
        thread = threading.Thread(
            target=_run_agent,
            args=(self.server.config, run, row, posting, action, status, applied_date),
            daemon=True,
            name=f"jobsaver-{action}",
        )
        thread.start()
        self._redirect(f"/run/{run.id}?t={quote(token)}")

    def _show_run(self, path: str, token: str) -> None:
        run_id = path[len("/run/") :]
        with self.server.runs_lock:
            run = self.server.runs.get(run_id)
        if run is None:
            self._error_page(404, "That run is not in this session.", token)
            return
        self._send(
            200,
            render_run(
                run.snapshot(), token=token, row_id=run.row_id, view=run.view,
                query=run.query, channel=run.channel,
            ),
        )


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def make_server(
        config: AppConfig, *, host: str = "0.0.0.0", port: int = 8765, token: str | None = None
) -> ReviewServer:
    return ReviewServer((host, port), config, token or secrets.token_urlsafe(16))


def _lan_addresses() -> list[str]:
    """Return private local IPs suitable for another device on the LAN."""
    found: set[str] = set()
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            records = socket.getaddrinfo(
                socket.gethostname(), None, family, socket.SOCK_STREAM
            )
        except OSError:
            continue
        for record in records:
            raw = record[4][0].split("%", 1)[0]
            try:
                address = ipaddress.ip_address(raw)
            except ValueError:
                continue
            if address.is_private and not address.is_loopback and not address.is_link_local:
                found.add(f"[{address}]" if address.version == 6 else str(address))
    return sorted(found)


def serve(
    config: AppConfig,
    *,
    port: int = 8765,
    open_browser: bool = True,
    host: str = "0.0.0.0",
) -> int:
    server = make_server(config, host=host, port=port)
    wildcard = host in {"0.0.0.0", "::"}
    browser_host = "127.0.0.1" if wildcard else (f"[{host}]" if ":" in host else host)
    local_url = f"http://{browser_host}:{server.server_port}/?t={server.token}"
    if wildcard:
        print(f"JobSaver review bind address → http://{host}:{server.server_port}/?t={server.token}")
        print(f"  on this computer → {local_url}")
        addresses = _lan_addresses()
        for address in addresses:
            print(f"  LAN device URL → http://{address}:{server.server_port}/?t={server.token}")
        if not addresses:
            print("  Use this computer's private LAN IP address with the URL above.")
    else:
        print(f"JobSaver review  →  {local_url}")
    print(f"  database: {config.database}")
    print("  Same walk as --review --null-first. Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(local_url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0
