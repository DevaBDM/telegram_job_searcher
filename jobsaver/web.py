"""Local web UI for the saved jobs (standard library only).

Start it with ``python main.py --web``. It binds to 0.0.0.0 by default so
devices on the local network can connect; pass ``--web-private`` to bind only
to 127.0.0.1. It prints URLs carrying a random token, and every request must
present that token: no FastAPI, no build step, no JavaScript framework, no extra
dependency.

What the pages do
-----------------
    * ``/``            one-at-a-time review, ordered by deadline (soonest
                       first) and then by how many keywords matched
    * ``/job/<id>``    the same review card for that saved post
    * ``/run/<id>``    live output of an agent_tailer / agent_jobnote run

The queue is the same data the CLI uses (``jobsaver.sqlite3``).  Each CLI key
is a button (and the same key still works on the page, outside a text field):

    o/Enter = open in Telegram
    n       = skip + open the next post
    -       = previous post
    +       = next (do not open)
    x       = delete + open next
    d       = trash post (all similar posts when the job has duplicates)
    t       = trash only this post (when the job has similar posts)
    u       = undo last trash action, when available
    f       = add/remove the current post from Focus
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
from collections import Counter, defaultdict
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import unicodedata
import webbrowser
from datetime import date, datetime, time as dt_time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import parse_qs, quote, urlencode, urlparse, urlsplit

from . import console as console_module
from . import pipeline, tailor_models
from .config import AppConfig
from .configfile import ConfigFileError, write_list, write_scalar
from .icons import icon
from .links import telegram_deep_link
from .matcher import KeywordMatcher
from . import runner as runner_module
from .runner import JobSaver
from .store import Store, from_db

try:
    from rapidfuzz.fuzz import partial_ratio as _partial_ratio
    from rapidfuzz.fuzz import ratio as _text_ratio
except ImportError:  # stdlib-only UI fallback if optional fuzzy matching is absent
    from difflib import SequenceMatcher

    def _text_ratio(left: str, right: str) -> float:
        return SequenceMatcher(None, left, right).ratio() * 100

    _partial_ratio = None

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
a:focus-visible, button:focus-visible, input:focus-visible, select:focus-visible, textarea:focus-visible {
  outline: 2px solid #75b7ff; outline-offset: 2px; }
header { position: sticky; top: 0; z-index: 2; background: #1b1e23;
         border-bottom: 1px solid #2a2f36; padding: 10px 24px;
         display: flex; gap: 18px; align-items: center; flex-wrap: wrap; }
header h1 { font-size: 17px; margin: 0; font-weight: 600; letter-spacing: .2px; }
header h1 a { display: inline-flex; align-items: center; gap: 8px; color: #e6e8ea; }
header h1 a:hover { text-decoration: none; color: #fff; }
.brand-icon { display: inline-flex; align-items: center; justify-content: center;
  width: 28px; height: 28px; border-radius: 8px; color: #fff;
  background: linear-gradient(135deg, #1f6feb, #5b8cff);
  box-shadow: 0 2px 8px rgb(31 111 235 / 35%); }
.brand-icon .icon { width: 18px; height: 18px; }
header .counts { color: #9aa4af; font-size: 13px; }
.icon { width: 18px; height: 18px; display: inline-block; flex: 0 0 auto; fill: currentColor; vertical-align: -0.18em; }
main { max-width: none; width: 100%; margin: 0; padding: 22px 28px 64px; }
:root {
  --col-left: 1fr;
  --col-middle: 2fr;
  --col-right: 1fr;
  --col-left-min: 240px;
  --col-middle-min: 160px;
  --col-right-min: 280px;
  --header-h: 72px;
}
.review-layout {
  display: grid;
  grid-template-columns:
    minmax(var(--col-left-min), var(--col-left)) 6px
    minmax(var(--col-middle-min), var(--col-middle)) 6px
    minmax(var(--col-right-min), var(--col-right));
  gap: 0;
  align-items: start;
  width: 100%;
}
.review-left { min-width: 0; overflow: auto; padding-right: 6px; }
.review-middle { min-width: 0; overflow: auto; padding-left: 6px; padding-right: 6px; }
.review-right { min-width: 0; overflow: auto; padding-left: 6px; }
.review-splitter {
  position: relative;
  width: 6px;
  cursor: col-resize;
  background: transparent;
  z-index: 10;
  touch-action: none;
  align-self: stretch;
}
.review-splitter::before {
  content: '';
  position: absolute;
  left: 50%;
  top: 0;
  bottom: 0;
  width: 1px;
  background: #404853;
  transform: translateX(-50%);
}
.review-splitter:hover::before {
  background: #5595ff;
  width: 2px;
}
.job-list { position: sticky; top: calc(var(--header-h) + 10px); z-index: 1; min-width: 0;
  max-height: calc(100vh - var(--header-h) - 30px); overflow: auto; }
@media (max-width: 1250px) {
  :root { --col-left-min: 220px; --col-right-min: 260px; }
}
@media (max-width: 1050px) {
  /* Narrow layout: one main content column (telegram post first, then the
     job controls/details) plus the sidebar in its own column. */
  .review-layout { grid-template-columns: minmax(0, 1fr) minmax(260px, 340px); }
  .review-left { grid-column: 1; grid-row: 2; padding-left: 0; padding-right: 0; }
  .review-middle { grid-column: 1; grid-row: 1; padding-left: 0; padding-right: 0; }
  /* Sidebar anchored to the telegram post top. */
  .review-right { grid-column: 2; grid-row: 1 / span 2; padding-left: 12px; }
  .review-splitter { display: none; }
}
@media (max-width: 850px) {
  .review-layout { grid-template-columns: minmax(0, 1fr); }
  .review-left { grid-row: auto; }
  .review-middle { grid-row: auto; }
  .review-right { grid-column: 1; grid-row: auto; padding-left: 0; }
  .job-list { position: static; max-height: 420px; }
}
.job-list .queue { margin-top: 10px; }
.job-list li { padding: 8px 7px; }
.job-list li.current { background: #223042; border-radius: 6px; }
.job-list a { display: block; border-radius: 5px; padding: 2px 4px; overflow-wrap: anywhere; }
.job-list li.current a { color: #fff; font-weight: 650; }
.job-list li:hover { background: #20262e; border-radius: 6px; }
form.search { display: flex; gap: 8px; flex-wrap: wrap; margin: 4px 0 16px; }
.view-tabs { display: flex; gap: 8px; flex-wrap: wrap; margin: 4px 0 14px;
  padding-bottom: 14px; border-bottom: 1px solid #2a2f36; }
.review-tabs-fullwidth { grid-column: 1 / -1; padding: 0 0 14px 0; }
.view-tabs .btn.active-filter { background: #1f6feb; border-color: #5595ff; color: #fff;
  box-shadow: 0 0 0 2px rgb(31 111 235 / 20%); font-weight: 650; }
.view-tabs .btn.active-filter:hover { background: #2a7cf5; }
.view-tabs .btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  position: relative;
  padding-right: 26px;
}
.view-tabs .btn .tab-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: 7px;
  flex: 0 0 auto;
  color: var(--tab-accent, #cbd5e1);
  background: rgb(255 255 255 / 6%);
}
.view-tabs .btn .tab-icon .icon { width: 18px; height: 18px; }
.view-tabs .btn[data-view="active"] { --tab-accent: #60a5fa; }
.view-tabs .btn[data-view="other"] { --tab-accent: #c084fc; }
.view-tabs .btn[data-view="skills"] { --tab-accent: #fbbf24; }
.view-tabs .btn[data-view="archive"] { --tab-accent: #94a3b8; }
.view-tabs .btn[data-view="focus"] { --tab-accent: #fb7185; }
.view-tabs .btn[data-view="similar"] { --tab-accent: #a78bfa; }
.view-tabs .btn[data-view="in_person"] { --tab-accent: #fb923c; }
.view-tabs .btn[data-view="ready_to_apply"] { --tab-accent: #4ade80; }
.view-tabs .btn[data-view="trash"] { --tab-accent: #f87171; }
.view-tabs .btn.active-filter .tab-icon { color: #fff; background: rgb(255 255 255 / 20%); }
.view-tabs .btn:hover:not(.active-filter) .tab-icon { background: rgb(255 255 255 / 14%); }
.view-tabs .btn .tab-text {
  display: inline-block;
  opacity: 0;
  max-width: 0;
  overflow: hidden;
  white-space: nowrap;
  transition: opacity 0.14s ease, max-width 0.14s ease;
  font-size: inherit;
}
/* The active tab is permanently expanded in the flow; that width is stable. */
.view-tabs .btn.active-filter .tab-text {
  opacity: 1;
  max-width: 400px;
  margin-left: 6px;
}
/* Hovered tabs expand their label as an absolute overlay instead of widening
   in the flex row.  The button's layout box never changes, so a tab near the
   right edge can never wrap to the next row and loop the hover state. */
.view-tabs .btn:hover:not(.active-filter) .tab-text {
  position: absolute;
  left: 100%;
  top: -1px;
  bottom: -1px;
  display: inline-flex;
  align-items: center;
  padding: 0 11px;
  margin-left: 0;
  max-width: 400px;
  opacity: 1;
  background: #303743;
  border: 1px solid #39414b;
  border-left: 0;
  border-radius: 0 6px 6px 0;
  z-index: 3;
}
.tab-badge {
  position: absolute;
  top: -6px;
  right: -7px;
  min-width: 20px;
  height: 20px;
  line-height: 20px;
  text-align: center;
  border-radius: 10px;
  background: #262b33;
  color: #e6e8ea;
  font-size: 11px;
  font-weight: 800;
  box-shadow: 0 0 0 1px #191d22;
  border: 1px solid #39414b;
}
.tab-badge.zero { display: none; }
.tab-badge.active { background: #1f6feb; border-color: #5595ff; }
.view-position { margin-left: auto; align-self: center; color: #8f99a4; font-size: 12.5px; }
.filter-panel { background: #191d22; border: 1px solid #303741; border-radius: 10px;
  padding: 14px; margin: 0 0 16px; }
.filter-form { display: grid; gap: 14px; margin: 0 !important; }
.filter-primary { display: flex; flex-wrap: wrap; gap: 8px; align-items: stretch; }
.filter-field { display: grid; gap: 4px; flex: 1 0 200px; }
.filter-field input, .filter-field select { width: 100%; min-width: 0; min-height: 42px; }
.filter-field input[type="date"] { min-width: 120px; }
.filter-field > span, .filter-group-label { color: #aeb7c1; font-size: 12px; font-weight: 650; letter-spacing: .02em; }
.filter-primary > button { flex-shrink: 0; min-height: 42px; white-space: nowrap; }
.filter-secondary { display: flex; flex-wrap: wrap; gap: 18px 28px; align-items: start;
  padding-top: 12px; border-top: 1px solid #2a2f36; }
.filter-group { display: grid; gap: 6px; }
.filter-actions { display: flex; flex-wrap: wrap; gap: 7px; }
.filter-actions .btn { min-height: 36px; display: inline-flex; align-items: center; }
.filter-actions .btn.active-filter { background: #1f6feb; border-color: #5595ff; color: #fff;
  box-shadow: 0 0 0 2px rgb(31 111 235 / 20%); font-weight: 650; }
.filter-actions .btn.disabled { opacity: .5; cursor: default; }
.filter-actions .btn.clear-filter { color: #c4ccd5; background: #20242a; }
.filter-actions .btn.clear-filter:hover { background: #303741; }
.artifact-item { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.artifact-item code { overflow-wrap: anywhere; }
.artifact-actions { display: flex; flex-wrap: wrap; gap: 6px; }
input[type=search], input[type=text], input[type=number], input:not([type]), select, textarea {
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
  display: inline-flex; align-items: center; justify-content: center; gap: 7px;
  line-height: 1.2; }
button:hover, .btn:hover { background: #303743; text-decoration: none; }
button.primary, a.btn.primary { background: #1f6feb; border-color: #1f6feb; color: #fff; }
button.primary:hover, a.btn.primary:hover { background: #2a7cf5; }
button.danger { border-color: #6b2b2b; color: #ffb4b4; }
button.danger:hover { background: #4a2020; }
.channel { font-weight: 600; font-size: 18px; }
.similar-nav { display: flex; flex-wrap: wrap; gap: 7px; margin-left: auto; }
.similar-nav .btn { background: #2b2440; border-color: #584776; color: #e4d8ff; }
.similar-nav .btn:hover { background: #3a3054; }
.sub { color: #8f99a4; font-size: 12.5px; }
.apply-label { color: #aeb7c1; font-size: 11px; font-weight: 700; letter-spacing: .07em; text-transform: uppercase; }
.chip { display: inline-flex; align-items: center; gap: 4px; font-size: 11.5px; padding: 1px 7px; margin-left: 6px;
        border-radius: 999px; background: #223042; color: #9fc7f5; border: 1px solid #2c435c; }
.chip .icon { width: 12px; height: 12px; vertical-align: 0; }
.chip.ok { background: #1e3a2a; color: #a6e3b8; border-color: #2c5a3f; }
.chip.warn { background: #3a2f1e; color: #e6cf9a; border-color: #5a4a2c; }
.apply-message { display: block; margin: 10px 0; padding: 10px 12px; border-radius: 6px;
                 background: #1e2430; border: 1px solid #2c435c; color: #c7d2e0;
                 font-size: 13px; line-height: 1.4; }
.copy-btn { font-size: 11px; padding: 2px 8px; margin-left: 6px; border-radius: 4px; gap: 4px;
            background: #262b33; border: 1px solid #39414b; color: #c7d2e0; cursor: pointer; }
.copy-btn .icon { width: 12px; height: 12px; vertical-align: 0; }
.copy-btn:hover { background: #303743; }
.copy-btn.copied { background: #1e4934; border-color: #33764f; color: #c1f1d0; }
.apply-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin: 4px 0; }
.apply-row .value { font-family: ui-monospace, Consolas, monospace; font-size: 12.5px;
                    overflow-wrap: anywhere; }
.expired { color: #ff9b9b; }
.soon { color: #ffd28a; }
.none { color: #7d8792; }
.empty { padding: 40px; text-align: center; color: #8f99a4; border: 1px dashed #2f353d;
         border-radius: 10px; }
.card { background: #191d22; border: 1px solid #262c33; border-radius: 10px;
        padding: 16px 18px; margin-bottom: 16px; }
.job-details { padding: 20px; }
.job-heading { padding-bottom: 12px; border-bottom: 1px solid #2a2f36; }
.job-heading .channel { min-width: 0; overflow-wrap: anywhere; }
.job-actions { margin-top: 14px; padding-top: 14px; border-top: 1px solid #2a2f36; }
.job-action-groups { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.action-group, .posting-action-group { min-width: 0; background: #15191e; border: 1px solid #2a3038;
  border-radius: 8px; padding: 10px; }
.action-group.navigation-group { grid-column: 1 / -1; }
.action-group.trash-group { border-color: #593238; background: #1d171a; }
.action-group.restore-group { border-color: #315441; background: #151d18; }
.action-group-label, .posting-group-label { display: block; margin: 0 0 8px; color: #aeb7c1;
  font-size: 11px; font-weight: 700; letter-spacing: .07em; text-transform: uppercase; }
.action-buttons, .posting-action-buttons { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }
.action-buttons form { display: inline-flex; margin: 0; }
.action-buttons button, .action-buttons .btn { min-height: 40px; }
.action-buttons button .icon, .action-buttons .btn .icon { width: 18px; height: 18px; vertical-align: 0; }
#act-open, #act-n, #act-prev, #act-gt, #act-s, #act-p, #act-q { min-width: 42px; padding-left: 10px; padding-right: 10px; }
#act-open .icon, #act-n .icon, #act-prev .icon, #act-gt .icon, #act-s .icon, #act-p .icon, #act-q .icon { width: 19px; height: 19px; vertical-align: 0; }
#act-tailor { min-width: 42px; min-height: 42px; padding-left: 10px; padding-right: 10px; }
#act-tailor .icon { width: 19px; height: 19px; vertical-align: 0; }
.action-buttons .danger-actions { margin: 0 !important; padding: 0; border: 0; }
button.success { background: #1e4934; border-color: #33764f; color: #c1f1d0; }
button.success:hover { background: #286141; }
button.accent { background: #35294c; border-color: #59427c; color: #e0d0ff; }
button.accent:hover { background: #463363; }
.posting-action-groups { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; margin-top: 12px; }
.posting-action-group button { min-height: 42px; }
.posting-action-group [value="tailor"] { background: #1f6feb; border-color: #5595ff; color: #fff; font-weight: 650; }
.gen-select { display: flex; gap: 10px; align-items: center; border: 1px solid #404853; border-radius: 8px; padding: 6px 10px; background: #1e252c; }
.gen-select legend { padding: 0 6px; font-size: 12px; color: #8a94a3; }
.gen-checkbox { display: flex; align-items: center; gap: 6px; font-size: 13px; color: #c7d2de; cursor: pointer; white-space: nowrap; }
.gen-checkbox input { accent-color: #1f6feb; }
.gen-checkbox:hover { color: #fff; }
.posting-action-group [value="note"] { background: #35294c; border-color: #59427c; color: #e0d0ff; }
.posting-action-group [value="note_applied"] { background: #1e4934; border-color: #33764f; color: #c1f1d0; }
.posting-action-group [value="check_existing"],
.posting-action-group [value="check_tailored"] { background: #262b33; border-color: #526071; }
.posting-action-group [value="note_update"] { background: #303b4a; border-color: #536b86; }
.posting-label { display: block; margin: 0 0 6px; font-weight: 650; }
.note-status-controls { display: grid; grid-template-columns: minmax(0, 1fr) minmax(150px, .65fr);
  gap: 8px 12px; margin: 12px 0; padding: 12px; border: 1px solid #303741; border-radius: 8px; }
.note-field { display: grid; gap: 4px; min-width: 0; color: #aeb7c1; font-size: 12px; }
.note-field select, .note-field input { width: 100%; min-width: 0; min-height: 40px; }
.note-status-controls .sub { grid-column: 1 / -1; }
.posting-editor > p { max-width: 75ch; }
.posting-editor textarea:focus, .filter-field input:focus, .filter-field select:focus {
  outline: 2px solid #5595ff; outline-offset: 1px; border-color: #5595ff; }
dl.meta { display: grid; grid-template-columns: 130px 1fr; gap: 6px 14px; margin: 0; }
dl.meta dt { color: #8f99a4; font-size: 13px; }
dl.meta dd { margin: 0; overflow-wrap: anywhere; }
.row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.row form { display: inline; margin: 0; }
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
.success-toast { background: #1e4934; border-color: #33764f; color: #c1f1d0; }
.error-toast { background: #4a2020; border-color: #6b2b2b; color: #ffb4b4; }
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
  .filter-panel { padding: 12px; }
  .filter-secondary { display: grid; grid-template-columns: 1fr; gap: 14px; }
  .filter-actions .btn { flex: 1 1 auto; justify-content: center; text-align: center; }
  .view-position { width: 100%; margin-left: 0; }
  .similar-nav { width: 100%; margin-left: 0; }
  .similar-nav .btn { flex: 1 1 auto; justify-content: center; text-align: center; }
  .job-action-groups, .posting-action-groups { grid-template-columns: minmax(0, 1fr); }
  .action-group.navigation-group { grid-column: auto; }
  .action-buttons > *, .posting-action-buttons > * { flex: 1 1 auto; }
  .action-buttons form { display: flex; }
  .action-buttons button, .action-buttons .btn, .posting-action-group button { width: 100%; }
  .note-status-controls { grid-template-columns: 1fr; }
  .note-status-controls .sub { grid-column: auto; }
  dl.meta { grid-template-columns: 1fr; gap: 2px; }
  dl.meta dd { margin-bottom: 8px; }
  textarea { min-height: 180px; }
}
"""

SCRIPT = r"""
(function () {
  history.scrollRestoration = "manual";
  var scrollKey = "jobsaver-review-scroll";
  // Bumped on every real scroll input (wheel, touch, keys, scrollbar drag).
  // A page that started loading before that input must not drag the reader
  // back to the position the click started from.

  // Copy the given text to the clipboard and briefly flip the button label.
  // Works on secure origins (navigator.clipboard) and falls back to
  // document.execCommand for insecure origins (e.g. opening the UI on a LAN IP).
  var copyToClipboard = function (text, button) {
    if (!text) return;
    var done = false;
    var finish = function () {
      if (done) return;
      done = true;
      var original = button && button.innerHTML;
      if (button) {
        button.innerHTML = '__CHECK_ICON__Copied!';
        button.classList.add("copied");
      }
      setTimeout(function () {
        if (button) {
          button.innerHTML = original || "Copy";
          button.classList.remove("copied");
        }
      }, 900);
    };
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(finish, function () {
          fallbackCopy(text, button, finish);
        });
      } else {
        fallbackCopy(text, button, finish);
      }
    } catch (err) {
      fallbackCopy(text, button, finish);
    }
  };

  var fallbackCopy = function (text, button, done) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.readOnly = true;
    ta.style.position = "absolute";
    ta.style.left = "-9999px";
    ta.style.top = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (err) { ok = false; }
    document.body.removeChild(ta);
    if (ok) done();
  };

  // Expose so inline onclick attributes on copy buttons can reach it.
  window.copyToClipboard = copyToClipboard;

  // A page that started loading before that input must not drag the reader
  // back to the position the click started from.
  var scrollMark = 0;
  var pendingScrollTimers = [];
  var cancelPendingScroll = function () {
    while (pendingScrollTimers.length) {
      window.clearTimeout(pendingScrollTimers.pop());
    }
  };
  ["wheel", "touchstart", "touchmove", "pointerdown", "mousedown", "keydown"].forEach(function (name) {
    window.addEventListener(name, function () {
      scrollMark += 1;
      // The reader is in control now: stop any delayed restore still queued.
      cancelPendingScroll();
    }, {passive: true});
  });
  var savedScroll = null;
  try {
    savedScroll = JSON.parse(sessionStorage.getItem(scrollKey) || "null");
    sessionStorage.removeItem(scrollKey);
  } catch (err) {}
  var restoreScroll = function (y) {
    // null means "keep the reader where they are"; only a number restores.
    if (typeof y !== "number") return;
    cancelPendingScroll();
    var restore = function () {
      var max = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
      window.scrollTo(0, Math.min(y, max));
    };
    restore();
    // A couple of short follow-ups for late height changes (fonts, the
    // Telegram post text).  Any user scroll cancels them immediately, so the
    // page can never snap back after the reader started scrolling.
    [0, 120, 400].forEach(function (delay) {
      pendingScrollTimers.push(window.setTimeout(restore, delay));
    });
  };
  if (savedScroll && Date.now() - savedScroll.at < 15000) restoreScroll(savedScroll.y);
  var rememberScroll = function () {
    try { sessionStorage.setItem(scrollKey, JSON.stringify({y: window.scrollY, at: Date.now()})); }
    catch (err) {}
  };
  var pageMarkupCache = Object.create(null);
  var pageMarkupPending = Object.create(null);
  var pageCacheVersion = 0;
  var clearReviewPageCache = function () {
    pageCacheVersion += 1;
    pageMarkupCache = Object.create(null);
    pageMarkupPending = Object.create(null);
  };
  var fetchReviewPage = function (url) {
    if (pageMarkupCache[url]) return Promise.resolve(pageMarkupCache[url]);
    if (pageMarkupPending[url]) return pageMarkupPending[url];
    var version = pageCacheVersion;
    pageMarkupPending[url] = fetch(url, {cache: "no-store"})
      .then(function (response) {
        if (!response.ok) throw new Error("Review page request failed");
        return response.text();
      })
      .then(function (markup) {
        if (version === pageCacheVersion) {
          pageMarkupCache[url] = markup;
          delete pageMarkupPending[url];
        }
        return markup;
      })
      .catch(function (err) {
        if (version === pageCacheVersion) delete pageMarkupPending[url];
        throw err;
      });
    return pageMarkupPending[url];
  };
  var prefetchReviewPage = function (url) {
    fetchReviewPage(url).catch(function () {});
  };
  var replaceReviewPage = function (markup, url, restoreY, push, previousY) {
    var parsed = new DOMParser().parseFromString(markup, "text/html");
    if (!parsed.body || !parsed.querySelector("main")) return false;
    var keepY = typeof restoreY === "number" ? restoreY : window.scrollY;
    if (push) {
      history.replaceState(Object.assign({}, history.state || {}, {scrollY: previousY}), "", location.href);
      history.pushState({scrollY: keepY}, "", url);
    }
    document.title = parsed.title;
    document.body.setAttribute("data-open", parsed.body.getAttribute("data-open") || "0");
    document.body.innerHTML = parsed.body.innerHTML;
    initReviewPage();
    restoreScroll(restoreY);
    return true;
  };
  // Small toast notification.
  var showToast = function (message, kind) {
    var el = document.createElement("div");
    el.className = "card" + (kind === "error" ? " error-toast" : " success-toast");
    el.style.padding = "10px 14px";
    el.style.margin = "12px 0";
    el.style.borderLeft = kind === "error" ? "4px #6b2b2b" : "4px #2c5a3f";
    el.textContent = message;
    var main = document.querySelector("main");
    if (main) main.insertBefore(el, main.firstChild);
    setTimeout(function () { try { el.remove(); } catch (err) {} }, 5000);
  };

  // Load a page by fetching its HTML and swapping the body, so navigation
  // does not do a full browser reload (keeps position and feels instant).
  // Pass push=false to refresh the current entry without adding history.
  var navigateTo = function (url, y, push) {
    var absUrl = url;
    try { absUrl = new URL(url, location.href).href; } catch (err) {}
    var mark = scrollMark;
    fetch(absUrl, {cache: "no-store"})
      .then(function (response) {
        if (!response.ok) { location.href = absUrl; return; }
        return response.text();
      })
      .then(function (markup) {
        if (!markup) return;
        // If the reader scrolled while the page was loading, keep them where
        // they are now instead of snapping back to the click position.
        var targetY = scrollMark === mark ? y : null;
        var previousY = targetY === null ? window.scrollY : y;
        if (!replaceReviewPage(markup, absUrl, targetY, push !== false, previousY)) location.href = absUrl;
      })
      .catch(function () { location.href = absUrl; });
  };

  // Submit a form via fetch. On JSON redirect, navigate to it without a full
  // reload. On JSON without redirect (clean-artifact), show a toast.
  var submitFormViaFetch = function (form, submitterEl) {
    // Use the raw action attribute, not the .action property: a form control
    // named "action" (every action button here) shadows the property, so
    // form.action would return the <button> and fetch would POST to
    // "/[object HTMLButtonElement]".
    if (!form) return;
    var method = (form.getAttribute("method") || "get").toLowerCase();
    if (method !== "post") return;
    // A form that deliberately opens a new tab must keep the browser default.
    if ((form.getAttribute("target") || "") === "_blank") return;
    var actionUrl = form.getAttribute("action") || location.href;
    var path = "";
    try { path = new URL(actionUrl, location.href).pathname; } catch (err) {}
    var y = window.scrollY;
    var mark = scrollMark;
    clearReviewPageCache();
    var data = new URLSearchParams(new FormData(form));
    if (submitterEl && submitterEl.name) data.append(submitterEl.name, submitterEl.value);
    var submitter = submitterEl;
    if (submitter) {
      submitter.dataset.originalText = submitter.textContent;
      submitter.disabled = true;
      submitter.textContent = "Working…";
    }
    fetch(actionUrl, {method: "POST", body: data, redirect: "follow", cache: "no-store"})
      .then(function (response) {
        var contentType = response.headers.get("content-type") || "";
        if (contentType.indexOf("application/json") >= 0) {
          return response.json().then(function (payload) {
            if (!response.ok) {
              showToast((payload && payload.error) || "Request failed.", "error");
              restoreSubmitter();
              return;
            }
            // Navigate to the redirect URL without a full page reload.
            if (payload.redirect) {
              if (submitter && submitter.getAttribute("formtarget") === "_blank") {
                // Popup blockers can reject window.open outside the click's
                // activation window; fall back to navigating this tab.
                var popup = window.open(payload.redirect, "_blank");
                if (!popup) navigateTo(payload.redirect, scrollMark === mark ? y : window.scrollY);
              } else {
                navigateTo(payload.redirect, scrollMark === mark ? y : window.scrollY);
              }
            } else if (path === "/clean-artifact" && payload.ok) {
              document.querySelectorAll("li.artifact-item").forEach(function (li) {
                if (li.getAttribute("data-path") === payload.path) { li.remove(); }
              });
              showToast(payload.msg || "Deleted.", "ok");
            } else if (path === "/clean-specific" && payload.ok) {
              showToast(payload.msg || "Cleaned specific folders.", "ok");
            } else if (payload.ok) {
              showToast(payload.msg || "Done.", "ok");
            } else {
              showToast((payload && payload.error) || "Request failed.", "error");
            }
            restoreSubmitter();
          });
        }
        return response.text().then(function (markup) {
          var targetY = scrollMark === mark ? y : null;
          var previousY = targetY === null ? window.scrollY : y;
          if (!response.ok) {
            replaceReviewPage(markup, location.href, targetY, false, previousY);
          } else if (!replaceReviewPage(markup, response.url, targetY, true, previousY)) {
            location.href = response.url;
          }
          restoreSubmitter();
        });
      })
      .catch(function () {
        try { sessionStorage.setItem(scrollKey, JSON.stringify({y: y, at: Date.now()})); }
        catch (err) {}
        location.reload();
      });

    function restoreSubmitter() {
      if (submitter) {
        submitter.disabled = false;
        submitter.textContent = submitter.dataset.originalText || "";
      }
    }
  };

  // Pages this single-page UI can swap in place.  Every generator (review,
  // in-person, analysis, run and tailor-models) is listed here so a link never
  // falls back to a full page reload just because it is not the root page.
  var appPage = function (pathname) {
    if (pathname === "/") return true;
    return ["/job/", "/in-person", "/ready-to-apply", "/runs", "/analysis", "/run/", "/tailor-models"].some(function (prefix) {
      return pathname === prefix || pathname.indexOf(prefix) === 0;
    });
  };

  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form) return;
    var method = (form.getAttribute("method") || "get").toLowerCase();
    if (method === "get") {
      // Filter/search forms are GET navigations.  Treat them like a link so a
      // search does not reload the whole document.
      if (e.defaultPrevented || (form.getAttribute("target") || "") === "_blank") {
        rememberScroll();
        return;
      }
      var action = form.getAttribute("action") || location.href;
      var query = "";
      try { query = new URLSearchParams(new FormData(form)).toString(); } catch (err) { return; }
      var raw = action + (query ? (action.indexOf("?") >= 0 ? "&" : "?") + query : "");
      try {
        var targetUrl = new URL(raw, location.href);
        if (targetUrl.origin !== location.origin ||
            !targetUrl.searchParams.has("t") || !appPage(targetUrl.pathname)) return;
        e.preventDefault();
        var targetY = window.scrollY;
        var mark = scrollMark;
        clearReviewPageCache();
        fetchReviewPage(targetUrl.href)
          .then(function (markup) {
            var restoreY = scrollMark === mark ? targetY : null;
            if (!replaceReviewPage(markup, targetUrl.href, restoreY, true, targetY)) {
              location.href = targetUrl.href;
            }
          })
          .catch(function () { location.href = targetUrl.href; });
      } catch (err) {}
      return;
    }
    if (method !== "post") return;
    if (e.defaultPrevented) {
      rememberScroll();
      return;
    }
    e.preventDefault();
    submitFormViaFetch(form, e.submitter);
  });
  document.addEventListener("click", function (e) {
    var link = e.target && e.target.closest ? e.target.closest("a[href]") : null;
    if (!link || link.target === "_blank" || link.hasAttribute("download") ||
        e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    try {
      var target = new URL(link.href, location.href);
      if (target.origin !== location.origin) return;
      if (!target.searchParams.has("t") || !appPage(target.pathname)) {
        rememberScroll();
        return;
      }
      e.preventDefault();
      var y = window.scrollY;
      navigateTo(target.href, y);
    } catch (err) {}
  });
  // Keep the sticky sidebar offset in sync with the real header height so the
  // job list never hides under the header or floats below it.
  var syncHeaderHeight = function () {
    var header = document.querySelector("header");
    if (!header) return;
    var h = header.offsetHeight;
    if (h) document.documentElement.style.setProperty("--header-h", h + "px");
  };
  window.addEventListener("resize", syncHeaderHeight);
  var initReviewPage = function () {
    syncHeaderHeight();
    var searchForm = document.querySelector("form.search[method='get'][action='/']");
    if (searchForm) {
      var deadlineInput = searchForm.querySelector("input[name='deadline']");
      if (deadlineInput) {
        deadlineInput.onchange = function () {
          var target = new URL(searchForm.getAttribute("action") || location.href, location.href);
          target.search = new URLSearchParams(new FormData(searchForm)).toString();
          var y = window.scrollY;
          var mark = scrollMark;
          fetchReviewPage(target.href)
            .then(function (markup) {
              var restoreY = scrollMark === mark ? y : null;
              if (!replaceReviewPage(markup, target.href, restoreY, true, y)) location.href = target.href;
            })
            .catch(function () { location.href = target.href; });
        };
      }
    }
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
              // The real post is often much taller than the one-line
              // "Loading…" placeholder.  When that card sits above the
              // viewport, growing it pushes the reader's content down; keep
              // the viewport anchored instead of silently scrolling them back.
              var beforeHeight = postText.offsetHeight;
              var aboveViewport = postText.getBoundingClientRect().bottom < 0;
              postText.innerHTML = result.html;
              postText.dataset.status = result.status;
              if (aboveViewport) {
                var grew = postText.offsetHeight - beforeHeight;
                if (grew) {
                  cancelPendingScroll();
                  window.scrollBy(0, grew);
                }
              }
            } else {
              window.setTimeout(pollPostText, 900);
            }
          })
          .catch(function () { window.setTimeout(pollPostText, 1500); });
      };
      pollPostText();
    }

    // Run-page polling: JavaScript replaces the old meta-refresh so a
    // running/queued agent run updates without a full page reload.
    var updateTailorStatus = function (snapshot) {
      if (!snapshot || !snapshot.tailor_summary) return;
      var cardText = document.getElementById("tailor-status-text");
      if (cardText) {
        cardText.textContent = snapshot.tailor_summary;
        cardText.className = "chip " + (snapshot.tailor_class || "");
      }
      var activity = document.getElementById("tailor-activity");
      if (activity && snapshot.tailor_activity !== undefined) {
        activity.textContent = snapshot.tailor_activity || "no request sent yet";
      }
      var header = document.getElementById("tailor-status");
      if (header) {
        header.textContent = snapshot.tailor_summary;
        header.className = "chip " + (snapshot.tailor_class || "");
      }
    };
    var runPage = location.pathname.startsWith("/run/");
    var logBlock = document.querySelector("pre.log");
    var headingEl = document.querySelector("h2");
    var isAlreadyFinished = headingEl && (
      headingEl.textContent.indexOf("Finished") >= 0 ||
      !!document.querySelector('form[action$="/tailor-choice"]')
    );
    var isPolling = false;
    if (runPage && logBlock && !isAlreadyFinished && !isPolling) {
      isPolling = true;
      var runId = location.pathname.split("/").filter(Boolean).pop();
      var tokenParam = "";
      try { tokenParam = new URLSearchParams(location.search).get("t") || ""; } catch (err) {}
      // The agent can run for many minutes on one slow model reply.  Refresh
      // the log from the tail only, and always schedule the next poll even if
      // one request fails or hangs, so the page can never silently freeze
      // while the run is still going in the terminal.
      var tailText = "";
      var pollStopped = false;
      var renderTail = function (snapshot) {
        var tail = ((snapshot.lines || []).slice(-800)).join("\n");
        if (tail && tail !== tailText) {
          tailText = tail;
          var stick = logBlock.scrollHeight - logBlock.clientHeight - logBlock.scrollTop < 80;
          logBlock.textContent = tail;
          if (stick) logBlock.scrollTop = logBlock.scrollHeight;
        }
        var heading = document.querySelector("h2");
        if (heading && snapshot.seconds !== undefined) {
          heading.textContent = "Running " + (snapshot.kind || "agent") + "… (" + Math.round(snapshot.seconds) + "s)";
        }
      };
      var pollRun = function () {
        if (pollStopped) return;
        fetch("/run/" + runId + "?t=" + encodeURIComponent(tokenParam), {
          cache: "no-store",
          headers: {"Accept": "application/json"}
        })
          .then(function (response) {
            var ct = response.headers.get("content-type") || "";
            if (ct.indexOf("application/json") < 0) {
              pollStopped = true;
              navigateTo(location.href, window.scrollY, false);
              return null;
            }
            return response.json().then(function (snapshot) {
              updateTailorStatus(snapshot);
              var status = snapshot.status;
              if (status === "running" || status === "queued") {
                renderTail(snapshot);
              } else if (status === "cancelled") {
                // Run was cancelled by the user.  Show the cancelled state
                // and stop polling without reloading.
                pollStopped = true;
                renderTail(snapshot);
                var h = document.querySelector("h2");
                if (h) {
                  h.textContent = "Cancelled — " + (snapshot.kind || "agent");
                  h.style.color = "#ffb4b4";
                }
              } else {
                // Run finished: swap in the final page (with artifacts) without a reload.
                pollStopped = true;
                renderTail(snapshot);
                var h = document.querySelector("h2");
                if (h) {
                  h.textContent = "Finished — " + (snapshot.kind || "agent");
                  if (snapshot.ok) h.style.color = "#a6e3b8";
                  else h.style.color = "#ffb4b4";
                }
                setTimeout(function () { navigateTo(location.href, window.scrollY, false); }, 400);
              }
            });
          })
          .catch(function () {
            // Server busy or a hiccup: keep polling rather than freezing.
          })
          .then(function () {
            if (!pollStopped) window.setTimeout(pollRun, 2000);
          });
      };
      pollRun();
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
    var queueLinks = Array.prototype.slice.call(
      document.querySelectorAll(".job-list .queue li a[href]")
    );
    var currentQueueIndex = queueLinks.findIndex(function (anchor) {
      return anchor.closest("li").classList.contains("current");
    });
    if (currentQueueIndex >= 0) {
      if (currentQueueIndex > 0) prefetchReviewPage(queueLinks[currentQueueIndex - 1].href);
      if (currentQueueIndex + 1 < queueLinks.length) prefetchReviewPage(queueLinks[currentQueueIndex + 1].href);
    }
    var previousSimilar = document.querySelector("a.similar-prev[href]");
    if (previousSimilar) prefetchReviewPage(previousSimilar.href);
    var nextSimilar = document.querySelector("a.similar-next[href]");
    if (nextSimilar) prefetchReviewPage(nextSimilar.href);
    revealCurrentSidebarJob();

    // Draggable column splitters for the 3-column review layout.
    var initSplitters = function () {
      var layout = document.querySelector(".review-layout");
      var splitters = document.querySelectorAll(".review-splitter");
      if (!layout || !splitters.length) return;

      var leftCol = layout.querySelector(".review-left");
      var middleCol = layout.querySelector(".review-middle");
      var rightCol = layout.querySelector(".review-right");
      if (!leftCol || !middleCol || !rightCol) return;

      var root = document.documentElement;
      var storageKey = "jobsaver-review-cols";

      var widthOf = function (el) {
        var rect = el.getBoundingClientRect();
        return rect.width > 0 ? rect.width : 0;
      };
      var minPx = function (name, fallback) {
        var raw = getComputedStyle(root).getPropertyValue(name);
        var n = parseFloat(raw);
        return isFinite(n) ? n : fallback;
      };
      // CSS only ever stores bare fr weights; the minmax() floors live in CSS
      // media queries via --col-*-min variables.
      var applyPx = function (lPx, mPx, rPx) {
        var total = lPx + mPx + rPx;
        if (!(total > 0)) return;
        root.style.setProperty("--col-left", (lPx / total * 4) + "fr");
        root.style.setProperty("--col-middle", (mPx / total * 4) + "fr");
        root.style.setProperty("--col-right", (rPx / total * 4) + "fr");
      };
      var saveColumns = function () {
        var l = widthOf(leftCol);
        var m = widthOf(middleCol);
        var r = widthOf(rightCol);
        var total = l + m + r;
        if (!(total > 0)) return;
        try {
          localStorage.setItem(storageKey, JSON.stringify({
            l: l / total * 4, m: m / total * 4, r: r / total * 4
          }));
        } catch (err) {}
      };

      // Restore the last dragged widths across page loads.
      try {
        var saved = JSON.parse(localStorage.getItem(storageKey) || "null");
        if (saved && saved.l > 0 && saved.m > 0 && saved.r > 0) {
          root.style.setProperty("--col-left", saved.l + "fr");
          root.style.setProperty("--col-middle", saved.m + "fr");
          root.style.setProperty("--col-right", saved.r + "fr");
        }
      } catch (err) {}

      splitters.forEach(function (splitter) {
        var dragging = false;
        var startX = 0;
        var start = { l: 0, m: 0, r: 0 };

        var onMove = function (e) {
          if (!dragging) return;
          var dx = e.clientX - startX;
          var minL = minPx("--col-left-min", 220);
          var minM = minPx("--col-middle-min", 160);
          var minR = minPx("--col-right-min", 260);
          var l = start.l;
          var m = start.m;
          var r = start.r;
          if (splitter.dataset.side === "left") {
            // divider between left & middle: drag right → left grows, middle shrinks
            var newL = Math.min(Math.max(l + dx, minL), l + m - minM);
            m = l + m - newL;
            l = newL;
          } else {
            // divider between middle & right: drag right → middle grows, right shrinks
            var newR = Math.min(Math.max(r - dx, minR), r + m - minM);
            m = r + m - newR;
            r = newR;
          }
          applyPx(l, m, r);
        };

        var endDrag = function () {
          if (!dragging) return;
          dragging = false;
          splitter.classList.remove("is-dragging");
          document.body.style.cursor = "";
          document.body.style.userSelect = "";
          document.removeEventListener("pointermove", onMove);
          document.removeEventListener("pointerup", endDrag);
          document.removeEventListener("pointercancel", endDrag);
          saveColumns();
        };

        splitter.addEventListener("pointerdown", function (e) {
          if (e.button && e.button !== 0) return;
          dragging = true;
          startX = e.clientX;
          start = {
            l: widthOf(leftCol),
            m: widthOf(middleCol),
            r: widthOf(rightCol)
          };
          splitter.classList.add("is-dragging");
          document.body.style.cursor = "col-resize";
          document.body.style.userSelect = "none";
          try { splitter.setPointerCapture(e.pointerId); } catch (err) {}
          document.addEventListener("pointermove", onMove);
          document.addEventListener("pointerup", endDrag);
          document.addEventListener("pointercancel", endDrag);
          e.preventDefault();
        });

        // Double-click a divider to restore the default 1 : 2 : 1 layout.
        splitter.addEventListener("dblclick", function () {
          try { localStorage.removeItem(storageKey); } catch (err) {}
          root.style.removeProperty("--col-left");
          root.style.removeProperty("--col-middle");
          root.style.removeProperty("--col-right");
        });
      });
    };

    initSplitters();
  };
  // Keep the selected job visible inside the scrollable "Jobs in this view"
  // sidebar.  The whole card is rebuilt on every SPA swap, so the sidebar
  // scrollTop starts at 0 each time: remember it across renders and only move
  // it when the selected job really is outside the visible part of the list.
  var sidebarScroll = {top: 0};
  var revealCurrentSidebarJob = function () {
    var currentJob = document.querySelector(".job-list .queue li.current");
    var jobList = currentJob && currentJob.closest ? currentJob.closest(".job-list") : null;
    if (!currentJob || !jobList) return;
    jobList.scrollTop = sidebarScroll.top;
    jobList.addEventListener("scroll", function () {
      sidebarScroll.top = jobList.scrollTop;
    }, {passive: true});
    var margin = 12;
    var itemRect = currentJob.getBoundingClientRect();
    var listRect = jobList.getBoundingClientRect();
    if (itemRect.top >= listRect.top + margin && itemRect.bottom <= listRect.bottom - margin) {
      sidebarScroll.top = jobList.scrollTop;
      return;
    }
    // Natural flow: moving down scrolls just enough to bring the item in at
    // the bottom edge, moving up does the same at the top edge.
    if (itemRect.bottom > listRect.bottom - margin) {
      jobList.scrollTop += itemRect.bottom - (listRect.bottom - margin);
    } else if (itemRect.top < listRect.top + margin) {
      jobList.scrollTop -= (listRect.top + margin) - itemRect.top;
    }
    sidebarScroll.top = jobList.scrollTop;
  };
  window.jobSaverInitReview = initReviewPage;
  initReviewPage();

  window.addEventListener("popstate", function (e) {
    var y = e.state && typeof e.state.scrollY === "number" ? e.state.scrollY : 0;
    var url = location.href;
    var mark = scrollMark;
    fetch(url, {cache: "no-store"})
      .then(function (response) {
        if (!response.ok) throw new Error("back navigation failed");
        return response.text();
      })
      .then(function (markup) {
        var restoreY = scrollMark === mark ? y : null;
        if (!replaceReviewPage(markup, url, restoreY, false, y)) location.reload();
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
      u: "act-undo", U: "act-undo",
      t: "act-t", T: "act-t",
      f: "act-focus", F: "act-focus",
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
    // Multi-card / list pages (in person, ready to apply) render no
    // single-job "act-open", so the o / Enter shortcut must not open
    // anything there.
    if (id === "act-open" && !document.getElementById("act-open")) return;
    var el = document.getElementById(id);
    if (!el) return;
    e.preventDefault();
    // If it's a link, navigate without a full reload for internal review pages;
    // external schemes (https/tg) open normally. If it's a button in a form,
    // submit via fetch.
    if (el.tagName === "A") {
      var href = el.getAttribute("href");
      if (!href || href === "#") return;
      var isInternal = href.charAt(0) === "/" || href.charAt(0) === "?";
      if (!isInternal) {
        location.href = href;
      } else {
        navigateTo(href, window.scrollY);
      }
    } else {
      // It's a button: find its form and submit via fetch.
      var form = el.closest("form");
      if (form) {
        submitFormViaFetch(form, el);
      } else {
        el.click();
      }
    }
  });
})();
"""
SCRIPT = SCRIPT.replace("__CHECK_ICON__", icon("check"))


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


def _layout(title: str, body: str, *, token: str, counts: str = "", auto_open: bool = False, in_person_count: int = 0, ready_to_apply_count: int = 0, active_runs_count: int = 0) -> bytes:
    runs_label = "Active runs" + (f" ({active_runs_count})" if active_runs_count else "")
    tailor_status = tailor_models.status_payload()
    tailor_label = tailor_models.status_summary(tailor_status)
    tailor_class = tailor_models.status_class(tailor_status)
    tailor_href = "/tailor-models?" + urlencode({"t": token})
    document = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)}</title><style>{CSS}</style></head>
<body data-open="{'1' if auto_open else '0'}">
<header>
  <h1><a href="/?{urlencode({'t': token})}"><span class="brand-icon">{icon("briefcase")}</span>JobSaver review</a></h1>
  <a class="btn" href="/analysis?{urlencode({'t': token})}">{icon("chart-bar")}Rule analysis</a>
  <a class="btn" href="/runs?{urlencode({'t': token})}">{icon("clock-counter-clockwise")}{_e(runs_label)}</a>
  <a class="btn" href="{_e(tailor_href)}">{icon("sliders-horizontal")}Tailor models</a>
  <a class="chip {_e(tailor_class)}" id="tailor-status" href="{_e(tailor_href)}"
     title="Online model, API keys and the last routing decision">{_e(tailor_label)}</a>
  <span class="counts">{counts}</span>
  <span class="keys">deadline first · ties by matched keywords</span>
  <form method="post" action="/clean-specific" style="margin-left:auto" onsubmit="return confirm('Delete every file under CV/specific, CoverLetters/specific and pdf/specific? This cannot be undone.')">
    {_token_input(token)}
    <button class="danger" type="submit">{icon("broom")}Clean all specific folders</button>
  </form>
  <form method="post" action="/fetch" style="margin-left:0">
    {_token_input(token)}
    <button class="primary" type="submit">{icon("arrows-clockwise")}Fetch new jobs</button>
  </form>
  <form method="post" action="/open-by-link" style="margin-left:0">
    {_token_input(token)}
    <input type="text" name="link" placeholder="Paste a Telegram link (t.me/...)"
           style="width:260px;padding:4px 8px;margin-right:6px;border:1px solid #39414b;background:#1b1e23;color:#e6e8ea;border-radius:4px">
    <button class="primary" type="submit" style="padding:4px 12px">{icon("link")}Open by link</button>
  </form>
</header>
<main>{body}</main>
<script>{SCRIPT}</script>
</body></html>
"""
    return document.encode("utf-8")


def _token_input(token: str) -> str:
    return f'<input type="hidden" name="t" value="{_e(token)}">'


# The deadline filter accepts a real ISO date or this sentinel, which selects
# the jobs whose deadline the parser could not find.  Keeping it in the same
# ``deadline`` parameter means every existing link, form and shortcut keeps
# working: only the matching rule changes.
NO_DEADLINE = "unknown"
_NO_DEADLINE_VALUES = {"unknown", "none", "no-deadline", "no deadline", "n/a", "na"}


def _is_no_deadline(value: str) -> bool:
    return (value or "").strip().casefold() in _NO_DEADLINE_VALUES


def _no_deadline_query(query: str) -> bool:
    value = " ".join((query or "").casefold().strip().split())
    for prefix in ("deadline:", "deadline=", "deadline "):
        if value.startswith(prefix):
            value = value[len(prefix):].strip()
            break
    return value in _NO_DEADLINE_VALUES or value in {
        "unknown deadline",
        "no deadline",
        "without deadline",
    }


def _tailored_keys(rows: list[Any]) -> set[str]:
    """State keys of jobs that already have tailored files on disk."""
    state = pipeline.load_state()
    keys: set[str] = set()
    for row in rows:
        key = pipeline.state_key(row)
        entry = state.get(key)
        if entry and _existing_artifacts(entry):
            keys.add(key)
    return keys


def _filter_rows(
    rows: list[Any],
    *,
    query: str,
    channel: str,
    deadline: str = "",
    include_tailored: bool = False,
    tailored_keys: set[str] | None = None,
) -> list[Any]:
    filtered = list(rows)
    if tailored_keys and not include_tailored:
        filtered = [
            r for r in filtered if pipeline.state_key(r) not in tailored_keys
        ]
    if deadline:
        if _is_no_deadline(deadline):
            filtered = [
                r for r in filtered if not str(_value(r, "deadline", "") or "").strip()
            ]
        else:
            try:
                deadline = date.fromisoformat(deadline).isoformat()
            except ValueError:
                return []
            filtered = [r for r in filtered if str(_value(r, "deadline", ""))[:10] == deadline]
    if channel:
        filtered = [r for r in filtered if str(_value(r, "chat_title")) == channel]
    if query:
        if _no_deadline_query(query):
            filtered = [
                r for r in filtered if not str(_value(r, "deadline", "") or "").strip()
            ]
        else:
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
                        for key in ("chat_title", "matched", "deadline", "message_date", "link", "post_text")
                    ).casefold()
                ]
    return filtered


_DATE_TOKENS = re.compile(
    r"\b(?:20\d{2}[-/]\d{1,2}[-/]\d{1,2}|"
    r"\d{1,2}(?:st|nd|rd|th)?\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+20\d{2}|"
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?)\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+20\d{2})?)\b",
    re.IGNORECASE,
)


def _similarity_text(row: Any) -> str:
    text = str(_value(row, "post_text", "") or "")
    text = re.sub(r"https?://\S+", " ", text, flags=re.IGNORECASE)
    text = _DATE_TOKENS.sub(" ", text)
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.findall(r"[\w]+", text, flags=re.UNICODE))


_TITLE_LABEL = re.compile(
    r"^(?:job\s+title|position(?:\s+title)?|vacancy|role)\s*[:：-]\s*",
    re.IGNORECASE,
)
_TITLE_NOISE = re.compile(
    r"\b(?:junior|senior|entry[- ]level|mid[- ]level|level\s*\w+|grade\s*\w+|"
    r"i{1,3}|iv|v|vi{0,3}|\d+)\b",
    re.IGNORECASE,
)
_GENERIC_TITLE = re.compile(
    r"^(?:job|job vacancy|vacancy|career opportunity|we are hiring|hiring|"
    r"now hiring|multiple positions|various positions|job announcement)$",
    re.IGNORECASE,
)


def _post_title(row: Any) -> str:
    """Extract a likely role title from common Telegram post layouts."""
    raw = str(_value(row, "post_text", "") or "")
    lines = [re.sub(r"\s+", " ", line).strip(" -*_#\t") for line in raw.splitlines()]
    lines = [line for line in lines if line]
    # Explicit labels are more reliable than a decorative/generic first line.
    candidates: list[str] = []
    for line in lines[:20]:
        cleaned = _TITLE_LABEL.sub("", line).strip()
        if cleaned != line or re.match(r"^(?:job\s+title|position(?:\s+title)?|role)\b", line, re.I):
            candidates.append(cleaned)
    candidates.extend(lines[:8])
    for line in candidates:
        line = re.sub(r"https?://\S+", "", line).strip(" -*_#|\t")
        line = re.split(r"\s+(?:at|@)\s+", line, maxsplit=1, flags=re.IGNORECASE)[0]
        line = re.sub(r"\s*\([^)]*\)\s*$", "", line).strip()
        line = _TITLE_LABEL.sub("", line).strip(" -*_#|\t")
        if not line or len(line) > 100 or _GENERIC_TITLE.fullmatch(line):
            continue
        if re.search(r"\b(?:deadline|location|salary|category|requirements|description|"
                     r"job type|application|how to apply|posted|vacancies)\b", line, re.I):
            continue
        if len(re.findall(r"[\w]+", line)) > 12:
            continue
        return line
    return ""


def _normalized_title(title: str) -> str:
    title = unicodedata.normalize("NFKC", title).casefold()
    title = _TITLE_NOISE.sub(" ", title)
    return " ".join(re.findall(r"[\w]+", title, flags=re.UNICODE))


def _post_level(row: Any) -> str:
    raw = str(_value(row, "post_text", "") or "")
    title = _post_title(row)
    for label, pattern in (
        ("junior", r"\b(?:junior|entry[- ]level|graduate|fresh graduate)\b"),
        ("mid", r"\b(?:mid[- ]level|intermediate)\b"),
        ("senior", r"\b(?:senior|lead|principal)\b"),
    ):
        if re.search(pattern, title, re.I):
            return label
    career = re.search(r"(?:career\s+)?level\s*[:：-]\s*([^\n]+)", raw, re.I)
    if career:
        value = career.group(1)
        for label, pattern in (
            ("junior", r"\b(?:junior|entry[- ]level|graduate)\b"),
            ("mid", r"\b(?:mid[- ]level|intermediate)\b"),
            ("senior", r"\b(?:senior|lead|principal)\b"),
        ):
            if re.search(pattern, value, re.I):
                return label
    return ""


def _titles_compatible(left: Any, right: Any) -> bool:
    """Don't collapse different roles just because their employer reused a template."""
    left_title = _normalized_title(_post_title(left))
    right_title = _normalized_title(_post_title(right))
    # Some channels publish only a digest heading. In that case retain the
    # established content-based behavior; a specific pair of titles must agree.
    if not left_title or not right_title:
        return True
    left_level = _post_level(left)
    right_level = _post_level(right)
    if left_level and right_level and left_level != right_level:
        return False
    if left_title == right_title:
        return True
    return _text_ratio(left_title, right_title) >= 82.0


def _post_similarity_detail(left: str, right: str) -> tuple[float, bool]:
    """Return the similarity and whether a long digest contains the short post."""
    if not left or not right:
        return 0.0, False
    score = _text_ratio(left, right)
    contained = False
    if _partial_ratio is not None and min(len(left), len(right)) >= 700:
        if max(len(left), len(right)) >= min(len(left), len(right)) * 1.2:
            partial = float(_partial_ratio(left, right))
            contained = partial > 80.0
            score = max(score, partial)
    return score, contained


def _post_similarity(left: str, right: str) -> float:
    return _post_similarity_detail(left, right)[0]


def _preferred_post(row: Any, text: str | None = None) -> tuple[int, int, float, str]:
    raw_deadline = str(_value(row, "deadline", "") or "")[:10]
    try:
        deadline_ordinal = date.fromisoformat(raw_deadline).toordinal()
    except ValueError:
        deadline_ordinal = 0
    text_length = len(text if text is not None else _similarity_text(row))
    try:
        score = float(_value(row, "match_score", 0) or 0)
    except (TypeError, ValueError):
        score = 0.0
    return deadline_ordinal, text_length, score, str(_value(row, "message_date", "") or "")


def _similarity_groups(rows: list[Any]) -> list[list[dict[str, Any]]]:
    """Group posts at least 90% alike, with compatible titles."""
    threshold = 90.0
    prepared = [(dict(row), _similarity_text(row)) for row in rows]
    if len(prepared) < 2:
        return [[item[0]] for item in prepared]

    # Build a word-shingle index first. This reduces hundreds of posts to a
    # small set of plausible pairs before the more expensive fuzzy comparison.
    features: list[set[int]] = []
    inverted: dict[int, list[int]] = defaultdict(list)
    exact: dict[str, list[int]] = defaultdict(list)
    for index, (row, text) in enumerate(prepared):
        words = text.split()
        grams = {hash(tuple(words[pos : pos + 5])) for pos in range(max(0, len(words) - 4))}
        if not grams and text:
            grams = {hash(text)}
        features.append(grams)
        if text:
            exact[text].append(index)
        for gram in grams:
            inverted[gram].append(index)

    pair_counts: Counter[tuple[int, int]] = Counter()
    # Common boilerplate shingles add noise. Exact whole-post repeats are
    # retained separately above; rarer shingles find edited and contained text.
    frequency_limit = max(8, min(16, len(prepared) // 45))
    for indices in inverted.values():
        if len(indices) > frequency_limit:
            continue
        for offset, left in enumerate(indices):
            for right in indices[offset + 1 :]:
                pair_counts[(left, right)] += 1
    candidate_previous: dict[int, set[int]] = defaultdict(set)
    for (left, right), shared in pair_counts.items():
        needed = max(4, int(min(len(features[left]), len(features[right])) * 0.22))
        if shared >= needed:
            candidate_previous[right].add(left)
    for indices in exact.values():
        if len(indices) > 1:
            for offset, right in enumerate(indices):
                candidate_previous[right].update(indices[:offset])

    groups: list[list[tuple[dict[str, Any], str, int]]] = []
    group_for_index: dict[int, int] = {}
    contained_items: dict[int, dict[int, tuple[dict[str, Any], str]]] = defaultdict(dict)
    for index, (candidate, candidate_text) in enumerate(prepared):
        if candidate.get("similarity_exempt"):
            group_for_index[index] = len(groups)
            groups.append([(candidate, candidate_text, index)])
            continue
        matched_group = None
        candidate_groups = {
            group_for_index[prior]
            for prior in candidate_previous.get(index, set())
            if prior in group_for_index
        }
        for group_index in sorted(candidate_groups):
            group = groups[group_index]
            if any(item.get("similarity_exempt") for item, _text, _idx in group):
                continue
            primary, primary_text, _primary_index = max(
                group, key=lambda item: _preferred_post(item[0], item[1])
            )
            similarity, contained = _post_similarity_detail(candidate_text, primary_text)
            if similarity >= threshold and _titles_compatible(candidate, primary):
                matched_group = group_index
                if contained:
                    contained_items[group_index][id(primary)] = (primary, primary_text)
                    contained_items[group_index][id(candidate)] = (candidate, candidate_text)
                break
        if matched_group is None:
            group_for_index[index] = len(groups)
            groups.append([(candidate, candidate_text, index)])
        else:
            group_for_index[index] = matched_group
            groups[matched_group].append((candidate, candidate_text, index))

    result: list[list[dict[str, Any]]] = []
    for group_index, group in enumerate(groups):
        if len(group) < 2:
            result.append([group[0][0]])
            continue
        # When one standalone posting is contained in a longer digest, favor the
        # standalone copy. Otherwise prefer the latest deadline, then detail/score.
        standalone = list(contained_items.get(group_index, {}).values())
        primary_item = min(
            standalone,
            key=lambda item: (
                len(item[1]),
                tuple(-value for value in _preferred_post(item[0], item[1])[:3]),
            ),
        ) if standalone else max(group, key=lambda item: _preferred_post(item[0], item[1]))
        primary = primary_item[0]
        primary["_similar_count"] = len(group) - 1
        for item, item_text, _item_index in group:
            if item is primary:
                continue
            item["_similar_to_id"] = primary.get("id")
            item["_similar_to_title"] = primary.get("chat_title") or "kept post"
            item["_similarity_pct"] = round(_post_similarity(item_text, primary_item[1]))
        ordered = [item[0] for item in sorted(group, key=lambda item: item[2])]
        result.append(ordered)
    return result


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
    deadline: str = "",
    include_tailored: bool = False,
    row_id: Any = None,
    open_next: bool = False,
    done: bool = False,
    page: int | None = None,
    page_size: int | None = None,
    apply_error: str = "",
) -> str:
    params: dict[str, Any] = {"t": token, "view": view}
    if query:
        params["q"] = query
    if channel:
        params["channel"] = channel
    if deadline:
        params["deadline"] = deadline
    if include_tailored:
        params["include_tailored"] = "1"
    if row_id is not None:
        params["id"] = row_id
    if open_next:
        params["open"] = "1"
    if done:
        params["done"] = "1"
    if page and page > 1:
        params["page"] = str(page)
    if page_size and page_size != 500:
        params["page_size"] = str(page_size)
    if apply_error:
        params["apply_error"] = apply_error
    return "/?" + urlencode(params)


def _in_person_query(token: str) -> str:
    return "/in-person?" + urlencode({"t": token})


def _ready_to_apply_query(token: str) -> str:
    return "/ready-to-apply?" + urlencode({"t": token})


def _job_query(token: str, row_id: int, view: str = "active") -> str:
    return f"/job/{int(row_id)}?" + urlencode({"t": token, "view": view})


def _view_tabs(
    token: str,
    *,
    view: str,
    query: str = "",
    channel: str = "",
    deadline: str = "",
    include_tailored: bool = False,
    total_archived: int = 0,
    total_trashed: int = 0,
    focus_count: int = 0,
    focus_due_count: int = 0,
    similar_count: int = 0,
    in_person_count: int = 0,
    ready_to_apply_count: int = 0,
    other_count: int = 0,
    skills_count: int = 0,
    active_count: int = 0,
) -> str:
    active = "btn active-filter"
    normal = "btn"

    def _badge(count: int, is_active: bool = False) -> str:
        if count <= 0:
            return '<span class="tab-badge zero">0</span>'
        cls = "tab-badge" + (" active" if is_active else "")
        return f'<span class="{cls}">{count}</span>'

    def _tab_icon(glyph: str) -> str:
        return f'<span class="tab-icon">{icon(glyph)}</span>'

    def tab(target_view: str, glyph: str, text: str, count: int = 0) -> str:
        is_current = view == target_view
        classes = active if is_current else normal
        href = _review_query(
            token, view=target_view, query=query, channel=channel, deadline=deadline,
            include_tailored=include_tailored,
        )
        current = ' aria-current="page"' if is_current else ""
        text_html = f'<span class="tab-text">{_e(text)}</span>' if text else ""
        badge_html = _badge(count, is_current)
        return (
            f'<a class="{classes}" href="{_e(href)}" data-view="{_e(target_view)}"{current}>'
            f'{_tab_icon(glyph)}{badge_html}{text_html}</a>'
        )

    def icon_link(
        cls: str, href: str, target_view: str, glyph: str, text: str,
        current_attr: str, count: int = 0,
    ) -> str:
        text_html = f'<span class="tab-text">{_e(text)}</span>' if text else ""
        current = ' aria-current="page"' if current_attr else ""
        badge_html = _badge(count, bool(current_attr))
        return (
            f'<a class="{cls}" href="{_e(href)}" data-view="{_e(target_view)}"{current}>'
            f'{_tab_icon(glyph)}{badge_html}{text_html}</a>'
        )

    focus_label = f"Focus ({focus_count})" + (f" · {focus_due_count} due" if focus_due_count else "")
    focus_current = view == "focus"
    focus_class = active if focus_current or focus_due_count else normal
    focus_href = _review_query(
        token, view="focus", query=query, channel=channel, deadline=deadline,
        include_tailored=include_tailored,
    )
    in_person_current = view == "in_person"
    in_person_class = active if in_person_current else normal
    ready_current = view == "ready_to_apply"
    ready_class = active if ready_current else normal
    focus_current_attr = ' aria-current="page"' if focus_current else ""
    in_person_current_attr = ' aria-current="page"' if in_person_current else ""
    ready_current_attr = ' aria-current="page"' if ready_current else ""
    return " ".join(
        [
            tab("active", "list-checks", "Active", active_count),
            tab("other", "briefcase", f"Other opportunities ({other_count})", other_count),
            tab("skills", "graduation-cap", f"Skills roadmap ({skills_count})", skills_count),
            tab("archive", "archive", f"Archive ({total_archived})", total_archived),
            icon_link(focus_class, focus_href, "focus", "target", focus_label, focus_current_attr, focus_count),
            tab("similar", "eye-slash", f"Similar hidden ({similar_count})", similar_count),
            icon_link(in_person_class, _in_person_query(token), "in_person", "person-simple-walk", f"In person ({in_person_count})", in_person_current_attr, in_person_count),
            icon_link(ready_class, _ready_to_apply_query(token), "ready_to_apply", "check-circle", f"Ready to apply ({ready_to_apply_count})", ready_current_attr, ready_to_apply_count),
            tab("trash", "trash", f"Trash ({total_trashed})", total_trashed),
        ]
    )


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


def _position_from_form(form: Mapping[str, str]) -> int:
    try:
        return max(1, int(str(form.get("position") or "1")))
    except (TypeError, ValueError):
        return 1


def _position_state_key(row: Mapping[str, Any], position: int = 1) -> str:
    return pipeline.position_state_key(pipeline.state_key(row), position)


def _position_entry(row: Mapping[str, Any], position: int = 1) -> dict[str, Any]:
    return pipeline.entry_for(_position_state_key(row, position))


def _position_records(
    row: Mapping[str, Any],
    *,
    base_entry: Mapping[str, Any] | None = None,
    state: Mapping[str, dict[str, Any]] | None = None,
) -> list[tuple[int, str, dict[str, Any]]]:
    base_key = pipeline.state_key(row)
    if state is None:
        state = pipeline.load_state()
    if base_entry is None:
        base_entry = dict(pipeline.entry_for(base_key) or {})
    return pipeline.position_entries(base_key, base_entry=base_entry, state=state)


def _all_position_artifacts(records: list[tuple[int, str, dict[str, Any]]]) -> list[str]:
    artifacts: list[str] = []
    seen: set[str] = set()
    for _number, _key, entry in records:
        for item in _existing_artifacts(entry):
            if item not in seen:
                seen.add(item)
                artifacts.append(item)
    return artifacts


def _row_has_ready_position(
    row: Mapping[str, Any],
    state: Mapping[str, dict[str, Any]] | None = None,
    *,
    base_entry: Mapping[str, Any] | None = None,
) -> bool:
    records = _position_records(row, base_entry=base_entry, state=state)
    return any(
        not bool(entry.get("archived")) and bool(_existing_artifacts(entry))
        for _number, _key, entry in records
    )


def _row_has_tailored_position(
    row: Mapping[str, Any],
    state: Mapping[str, dict[str, Any]] | None = None,
    *,
    base_entry: Mapping[str, Any] | None = None,
) -> bool:
    records = _position_records(row, base_entry=base_entry, state=state)
    return any(bool(_existing_artifacts(entry)) for _number, _key, entry in records)


def _row_all_positions_archived(
    row: Mapping[str, Any],
    state: Mapping[str, dict[str, Any]] | None = None,
    *,
    base_entry: Mapping[str, Any] | None = None,
) -> bool:
    records = _position_records(row, base_entry=base_entry, state=state)
    return bool(records) and all(bool(entry.get("archived")) for _n, _k, entry in records)


def _record_positions_archived(row: Mapping[str, Any], archived: bool) -> int:
    now = pipeline.now_iso()
    updated = 0
    for _number, item_key, entry in _position_records(row):
        if not entry:
            continue
        if archived:
            pipeline.record(item_key, archived=True, archived_at=now)
        else:
            pipeline.record(item_key, archived=False, archived_at="")
        updated += 1
    return updated


def _last_posting(server: Any, row_id: Any, position: int = 1) -> str:
    try:
        number = int(row_id)
    except (TypeError, ValueError):
        return ""
    store = getattr(server, "last_postings", None)
    if not isinstance(store, dict):
        return ""
    value = store.get((number, max(1, int(position))))
    if value is not None:
        return str(value)
    if max(1, int(position)) == 1:
        return str(store.get(number) or "")
    return ""


def _remember_last_posting(server: Any, row_id: Any, position: int, text: str) -> None:
    try:
        number = int(row_id)
    except (TypeError, ValueError):
        return
    store = getattr(server, "last_postings", None)
    if not isinstance(store, dict):
        store = {}
        try:
            server.last_postings = store
        except Exception:  # noqa: BLE001
            return
    store[(number, max(1, int(position)))] = text


def _remember_posting(
    row: Mapping[str, Any],
    key: str,
    entry: Mapping[str, Any],
    text: str,
) -> str:
    body = (text or "").strip()
    if not body:
        return str(entry.get("posting") or "")
    recorded = str(entry.get("posting") or "")
    if recorded and _recorded_posting_text(entry).strip() == body:
        return recorded
    try:
        path = pipeline.write_posting(
            body,
            link=_value(row, "link") or None,
            channel=_value(row, "chat_title") or None,
            posted=_value(row, "message_date") or None,
        )
    except ValueError:
        return recorded
    relative = pipeline.rel(path)
    pipeline.record(key, posting=relative)
    return relative


def _position_save_form(
    row_id: Any,
    token: str,
    view: str,
    query: str,
    channel: str,
    deadline: str,
    include_tailored: bool,
    *,
    action: str,
    position: int,
    label: str,
    kind: str = "",
    return_view: str = "",
    confirm: str = "",
    icon_name: str = "",
) -> str:
    extra = _hidden_filters(token, view, query, channel, deadline, include_tailored)
    if return_view:
        extra += f'<input type="hidden" name="return_view" value="{_e(return_view)}">'
    if confirm:
        onsubmit = f" onsubmit=\"return confirm('{confirm}')\""
    else:
        onsubmit = ""
    klass = f' class="{kind}"' if kind else ""
    glyph = icon_name or _ACTION_ICONS.get(action, "")
    glyph_html = icon(glyph) if glyph else ""
    return (
        f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex"{onsubmit}>'
        f"{extra}"
        f'<input type="hidden" name="action" value="{_e(action)}">'
        f'<input type="hidden" name="position" value="{_e(position)}">'
        f"<button{klass} type=\"submit\">{glyph_html}{_e(label)}</button>"
        f"</form>"
    )


def _position_status_controls(entry: Mapping[str, Any], position: int = 1) -> str:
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
    suffix = "" if position == 1 else f"-pos-{position}"
    return (
        f"\n    <div class=\"note-status-controls\" data-position=\"{_e(position)}\">\n"
        f"      <label class=\"note-field\" for=\"note-status{suffix}\">Job note status\n"
        f"        <select id=\"note-status{suffix}\" name=\"status\" data-note-status>{status_choices}</select>\n"
        f"      </label>\n"
        f"      <label class=\"note-field\" for=\"applied-date{suffix}\">Applied date\n"
        f"        <input id=\"applied-date{suffix}\" type=\"date\" name=\"applied_date\" data-note-status-date value=\"{_e(applied_date_value)}\">\n"
        f"      </label>\n"
        f"      <span class=\"sub\">Applied jobs move to Archive, along with their similar posts, and leave the active list.</span>\n"
        f"    </div>\n"
    )


def _position_letter_structure_select(position: int = 1) -> str:
    suffix = "" if position == 1 else f"-pos-{position}"
    return (
        f'<select id="letter-structure{suffix}" name="letter_structure" data-letter-structure>\n'
        f'      <option value="body_only">Body only — just the core paragraph(s)</option>\n'
        f'      <option value="body_closing">Body + closing (thank you)</option>\n'
        f'      <option value="email_opening_body_closing" selected>Opening + body + closing (standard email)</option>\n'
        f'      <option value="email_opening_academic_body_closing">Academic opening + body + closing</option>\n'
        f'      <option value="academic_opening_body_closing">Academic opening + body + closing (formal)</option>\n'
        f"</select>"
    )


def _position_tool_buttons(position: int, *, include_letter_boxes: bool = True) -> str:
    boxes = (
        '<fieldset class="gen-select">\n'
        '            <legend>Generate</legend>\n'
        '            <label class="gen-checkbox">\n'
        '              <input type="checkbox" name="gen_email_letter" checked> Email cover letter\n'
        '            </label>\n'
        '            <label class="gen-checkbox">\n'
        '              <input type="checkbox" name="gen_pdf_letter" checked> PDF cover letter\n'
        '            </label>\n'
        '            <label class="gen-checkbox">\n'
        '              <input type="checkbox" name="gen_cv" checked> CV\n'
        '            </label>\n'
        "          </fieldset>"
        if include_letter_boxes
        else ""
    )
    tailor_id = ' id="act-tailor"' if position == 1 else ""
    note_id = ' id="act-j"' if position == 1 else ""
    return (
        '<div class="posting-action-groups">\n'
        '      <section class="posting-action-group">\n'
        '        <span class="posting-group-label">Application documents</span>\n'
        '        <div class="posting-action-buttons">\n'
        f"{boxes}"
        f'          <button class="primary"{tailor_id} name="action" value="tailor" formtarget="_blank" title="Tailor selected application documents" aria-label="Tailor selected application documents">{icon("scissors")}</button>\n'
        f'          <button name="action" value="check_tailored" formtarget="_blank" title="Read-only check for tailored files that already exist for this job.">{icon("file-magnifying-glass")}Check tailored files (read-only)</button>\n'
        "        </div>\n"
        "      </section>\n"
        '      <section class="posting-action-group">\n'
        '        <span class="posting-group-label">Job notes and status</span>\n'
        '        <div class="posting-action-buttons">\n'
        f'          <button{note_id} name="action" value="note" formtarget="_blank">{icon("note-pencil")}Create/update job note (j)</button>\n'
        f'          <button name="action" value="note_applied" formtarget="_blank">{icon("seal-check")}Mark applied + include cover letter</button>\n'
        f'          <button name="action" value="note_update" formtarget="_blank">{icon("note-pencil")}Update existing note only</button>\n'
        f'          <button name="action" value="check_existing" formtarget="_blank">{icon("file-magnifying-glass")}Check documented posts (read-only)</button>\n'
        "        </div>\n"
        "      </section>\n"
        "</div>"
    )


def _position_status_badges(entry: Mapping[str, Any]) -> str:
    chips: list[str] = []
    if entry.get("tailored"):
        chips.append('<span class="chip ok">tailored</span>')
    if entry.get("incomplete"):
        chips.append('<span class="chip warn">tailoring incomplete — retryable</span>')
    elif entry.get("failed"):
        chips.append('<span class="chip warn">tailoring failed — retryable</span>')
    if entry.get("archived"):
        chips.append('<span class="chip warn">archived</span>')
    status = str(entry.get("status") or "").strip()
    if status and status != "researching":
        chips.append(f'<span class="chip">{_e(status)}</span>')
    return "".join(chips)


def _step_limit_outcome(outcome: pipeline.RunOutcome) -> bool:
    text = "\n".join(str(line) for line in (outcome.output or []))
    detail = f"{outcome.summary()}\n{text}"
    return bool(re.search(
        r"step limit|stopped after \d+ steps|stopped at the step limit|max steps",
        detail,
        re.IGNORECASE,
    ))


def _position_run_form_html(
    row_id: Any,
    token: str,
    view: str,
    query: str,
    channel: str,
    deadline: str,
    include_tailored: bool,
    similar_ids: list[Any],
    number: int,
    entry: Mapping[str, Any],
    posting_text: str,
) -> str:
    suffix = "" if number == 1 else f"-pos-{number}"
    has_posting = bool(
        (posting_text or "").strip() or str(entry.get("posting") or "").strip()
    )
    chip_class = "chip ok" if has_posting else "chip"
    chip_label = f'Pasted {icon("check")}' if has_posting else "Not pasted"
    chip = f'<span class="{chip_class}">{chip_label}</span>'
    return (
        f'<section class="position-editor" id="position-{_e(number)}" data-position="{_e(number)}">\n'
        f'  <div class="row position-heading">\n'
        f'    <strong>Position {_e(number)}</strong>\n'
        f'    {_position_status_badges(entry)}\n'
        f'  </div>\n'
        f'  <form method="post" action="/job/{_e(row_id)}/run">\n'
        f"{_hidden_filters(token, view, query, channel, deadline, include_tailored)}"
        f'    <input type="hidden" name="position" value="{_e(number)}">\n'
        f'    <input type="hidden" name="similar_ids" value="{_e(",".join(str(item) for item in similar_ids))}">\n'
        f'    <label class="posting-label" for="posting-input{suffix}">Full job posting</label>\n'
        f'    <textarea id="posting-input{suffix}" name="posting" placeholder="Paste the full job description here">{_e(posting_text)}</textarea>\n'
        f"{chip}\n"
        f'    <label class="posting-label" for="letter-structure{suffix}">Cover letter structure (hint to the model)</label>\n'
        f"{_position_letter_structure_select(number)}\n"
        f"{_position_status_controls(entry, number)}\n"
        f"{_position_tool_buttons(number)}\n"
        f"  </form>\n"
        f"{_position_artifacts_html(row_id, token, view, query, channel, deadline, include_tailored, number, entry)}\n"
        f"</section>"
    )


def _position_artifacts_html(
    row_id: Any,
    token: str,
    view: str,
    query: str,
    channel: str,
    deadline: str,
    include_tailored: bool,
    number: int,
    entry: Mapping[str, Any],
) -> str:
    existing_artifacts = _existing_artifacts(entry)
    job_page = _review_query(
        token, view=view, query=query, channel=channel, deadline=deadline,
        include_tailored=include_tailored, row_id=row_id,
    )
    filters = (
        _filter_inputs(view, query, channel, deadline, include_tailored)
        + f'<input type="hidden" name="position" value="{_e(number)}">'
    )
    archive_form = _position_save_form(
        row_id, token, view, query, channel, deadline, include_tailored,
        action="restore_position" if entry.get("archived") else "archive_position",
        position=number,
        label="Restore position" if entry.get("archived") else "Archive position",
        kind="success" if entry.get("archived") else "",
        icon_name=(
            "arrow-counter-clockwise" if entry.get("archived") else "archive"
        ),
    )
    if not existing_artifacts:
        return (
            f'<div class="position-artifacts" data-position="{_e(number)}">\n'
            f'<p class="sub">No tailored files for this position yet.</p>\n'
            f"{archive_form}\n"
            f"</div>"
        )
    items = _artifact_action_items(
        existing_artifacts,
        token,
        f"/job/{_e(row_id)}/open-artifact",
        referer=job_page,
        filters=filters,
    )
    clean_form = (
        f'<form method="post" action="/job/{_e(row_id)}/clean-artifacts"\n'
        f" onsubmit=\"return confirm('{_CLEAN_JOB_CONFIRM}')\">\n"
        f"{_hidden_filters(token, view, query, channel, deadline, include_tailored)}"
        f'<button class="danger" type="submit">{icon("broom")}Clean this job\'s files</button>\n'
        f"</form>"
        if number == 1
        else ""
    )
    return (
        f'<div class="position-artifacts" data-position="{_e(number)}">\n'
        f'<strong>Tailored documents — Position {_e(number)}</strong>\n'
        f"<ul>{items}</ul>\n"
        f'<div class="row" style="margin-top:8px">\n'
        f"{clean_form}"
        f'<form method="post" action="/job/{_e(row_id)}/move-to-desktop">\n'
        f"{_hidden_filters(token, view, query, channel, deadline, include_tailored)}"
        f'<input type="hidden" name="position" value="{_e(number)}">\n'
        f'<button class="accent" type="submit">{icon("copy")}Copy CV + cover letter to Desktop/tailored</button>\n'
        f"</form>\n"
        f"{archive_form}\n"
        f'<span class="sub">Only this job. The header button clears every job.</span>\n'
        f"</div></div>"
    )


def _position_card_section(
    row_id: Any,
    token: str,
    link_cell: str,
    job_page: str,
    number: int,
    entry: Mapping[str, Any],
) -> str:
    existing_artifacts = _existing_artifacts(entry)
    if existing_artifacts:
        items = _artifact_action_items(
            existing_artifacts,
            token,
            f"/job/{_e(row_id)}/open-artifact",
            referer=_in_person_query(token),
            filters=(
                '<input type="hidden" name="return_view" value="in_person">'
                '<input type="hidden" name="view" value="in_person">'
                f'<input type="hidden" name="position" value="{_e(number)}">'
            ),
        )
        archive_action = "restore_position" if entry.get("archived") else "archive_position"
        archive_label = "Restore position" if entry.get("archived") else "Archive position"
        archive_kind = "success" if entry.get("archived") else ""
        archive_form = _position_save_form(
            row_id, token, "in_person", "", "", "", False,
            action=archive_action, position=number,
            label=archive_label, kind=archive_kind,
        )
        artifact_block = (
            '<div class="artifact-block"><strong>Tailored documents — Position '
            f'{_e(number)}</strong>'
            f'<ul class="artifact-list">{items}</ul>'
            '<div class="row" style="margin-top:8px">'
            f'<form method="post" action="/job/{_e(row_id)}/move-to-desktop">'
            f'{_token_input(token)}'
            '<input type="hidden" name="return_view" value="in_person">'
            '<input type="hidden" name="view" value="in_person">'
            f'<input type="hidden" name="position" value="{_e(number)}">'
            f'<button class="accent" type="submit">{icon("copy")}Copy CV + cover letter to Desktop/tailored</button>'
            f"{archive_form}"
            '</div></div>'
        )
    else:
        artifact_block = (
            f'<p class="sub">No tailored files yet for position {_e(number)}.</p>'
        )
    return (
        f'<section class="position-section" data-position="{_e(number)}">\n'
        f"{_position_status_badges(entry)}\n"
        f"{artifact_block}\n"
        f"</section>"
    )


def _run_position(run: Any) -> int:
    try:
        return max(1, int(getattr(run, "position", 1) or 1))
    except (TypeError, ValueError):
        return 1


def _run_state_key(run: Any, row: Mapping[str, Any] | None) -> str:
    if row is None:
        return ""
    return _position_state_key(row, _run_position(run))


def _filter_inputs(
    view: str,
    query: str,
    channel: str,
    deadline: str = "",
    include_tailored: bool = False,
) -> str:
    extra = ""
    if query:
        extra += f'<input type="hidden" name="q" value="{_e(query)}">'
    if channel:
        extra += f'<input type="hidden" name="channel" value="{_e(channel)}">'
    if deadline:
        extra += f'<input type="hidden" name="filter_deadline" value="{_e(deadline)}">'
    if include_tailored:
        extra += '<input type="hidden" name="filter_include_tailored" value="1">'
    return (
        f'<input type="hidden" name="view" value="{_e(view)}">'
        f"{extra}"
    )


def _hidden_filters(
    token: str,
    view: str,
    query: str,
    channel: str,
    deadline: str = "",
    include_tailored: bool = False,
) -> str:
    return (
        f"{_token_input(token)}"
        f"{_filter_inputs(view, query, channel, deadline, include_tailored)}"
    )


def _parse_undo_ids(raw: str) -> list[int]:
    """Ids carried by ``?undo=`` (one id, or a comma list for a group trash)."""
    ids: list[int] = []
    for part in str(raw or "").replace(",", " ").split():
        if part.isdigit() and int(part) > 0 and int(part) not in ids:
            ids.append(int(part))
    return ids


_ACTION_ICONS: dict[str, str] = {
    "restore_open": "arrow-counter-clockwise",
    "restore_trash_open": "arrow-counter-clockwise",
    "restore_trash": "arrow-counter-clockwise",
    "restore_similar": "arrow-counter-clockwise",
    "restore_position": "arrow-counter-clockwise",
    "undo_trash": "arrow-counter-clockwise",
    "archive_open": "archive",
    "archive_similar": "archive",
    "archive_position": "archive",
    "delete_open": "trash",
    "delete": "trash",
    "trash_similar": "trash",
    "toggle_focus": "push-pin",
    "unmark_other": "list-checks",
    "mark_other": "briefcase",
    "unmark_skills": "graduation-cap",
    "mark_skills": "graduation-cap",
    "keep_separate": "stack",
    "group_similar": "stack",
    "set_in_person": "person-simple-walk",
    "also_in_person": "person-simple-walk",
    "clear_in_person": "person-simple-walk",
    "set_online": "desktop",
    "tailor": "scissors",
    "note": "note-pencil",
    "note_applied": "seal-check",
    "note_update": "note-pencil",
    "check_existing": "file-magnifying-glass",
    "check_tailored": "file-magnifying-glass",
    "combine_print": "printer",
    "apply_identify": "magic-wand",
    "apply_this_job": "paper-plane-tilt",
    "add_position": "plus-circle",
    "in_person_applied": "seal-check",
    "next": "arrow-right",
    "next_open": "skip-forward",
    "set_deadline": "calendar-blank",
    "set_reminder": "bell",
}


def _action_form(
    row_id: Any,
    token: str,
    view: str,
    query: str,
    channel: str,
    deadline: str = "",
    *,
    include_tailored: bool = False,
    action: str,
    label: str,
    button_id: str,
    kind: str = "",
    confirm: str = "",
    hidden: str = "",
    title: str = "",
    icon_name: str = "",
) -> str:
    classes = kind.split()
    form_classes = [name for name in classes if name.endswith("-actions")]
    button_classes = [name for name in classes if name not in form_classes]
    form_attrs = f' class="{" ".join(form_classes)}"' if form_classes else ""
    button_attrs = f' class="{" ".join(button_classes)}"' if button_classes else ""
    onsubmit = f' onsubmit="return confirm(\'{_e(confirm)}\')"' if confirm else ""
    title_attr = f' title="{_e(title)}"' if title else ""
    glyph = icon_name or _ACTION_ICONS.get(action, "")
    glyph_html = icon(glyph) if glyph else ""
    aria_attr = (
        f' aria-label="{_e(title)}"'
        if not str(label).strip() and title else ""
    )
    return f"""
<form method="post" action="/job/{_e(row_id)}/action"{form_attrs}{onsubmit}>
  {_hidden_filters(token, view, query, channel, deadline, include_tailored)}
  {hidden}
  <button{button_attrs} id="{_e(button_id)}" name="action" value="{_e(action)}"{title_attr}{aria_attr}>{glyph_html}{_e(label)}</button>
</form>"""


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #
def _apply_detail_chip(label: str, value: str, *, url: str | None = None) -> str:
    """One copyable detail row: label, value (link or text), and a copy button."""
    escaped = _e(value)
    if url:
        value_html = f'<a href="{_e(url)}" target="_blank" rel="noreferrer" class="value">{escaped}</a>'
    else:
        value_html = f'<span class="value">{escaped}</span>'
    # Embed the raw value as a JSON string inside a double-quoted HTML attribute;
    # escape HTML-special characters so the attribute stays well-formed.
    js_value = json.dumps(value)
    for ch, ent in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ('"', "&quot;"), ("'", "&#x27;")):
        js_value = js_value.replace(ch, ent)
    return (
        '<div class="apply-row">'
        f'<span class="sub" style="white-space:nowrap">{_e(label)}:</span>'
        f'{value_html}'
        f'<button class="copy-btn" type="button" title="Copy {_e(label)}" '
        f"onclick=\"copyToClipboard({js_value}, this)\">{icon('copy')}Copy</button>"
        '</div>'
    )


def _apply_details_html(row: Optional[Mapping[str, Any]], apply_error: str = "") -> str:
    """HTML for the identified apply method display on a job card.

    Shows the stored apply details (email, subject, link, phone as copyable
    rows, plus mode/credentials/single-PDF notes), ``Not identified`` when
    nothing has been identified yet, or an error string when identification
    failed.
    """
    if row is None:
        return ""
    if apply_error:
        return (
            f'<span class="apply-message apply-error" style="color:#ffb4b4">'
            f'Error: {_e(apply_error)}</span>'
        )

    mode = str(_value(row, "apply_mode", "") or "").strip()
    email = str(_value(row, "apply_email", "") or "").strip()
    subject = str(_value(row, "apply_subject", "") or "").strip()
    link = str(_value(row, "apply_link", "") or "").strip()
    phone = str(_value(row, "apply_phone", "") or "").strip()
    credentials = str(_value(row, "apply_credentials", 0) or 0) == "1"
    single_pdf = str(_value(row, "apply_single_pdf", 0) or 0) == "1"

    rows_html: list[str] = []
    if email:
        rows_html.append(_apply_detail_chip("Email", email))
    if subject:
        rows_html.append(_apply_detail_chip("Subject", subject))
    if link:
        rows_html.append(_apply_detail_chip("Application link", link, url=link))
    if phone:
        rows_html.append(_apply_detail_chip("Phone", phone))

    message_parts: list[str] = []
    note = str(_value(row, "apply_note", "") or "").strip()
    if note:
        message_parts.append(note)
    if mode == "button":
        message_parts.append("Apply button: click manually")
    elif mode == "in_person":
        message_parts.append("In person: walk in to apply")
    elif mode == "others":
        message_parts.append("Other method: see note above")
    elif mode == "email" and not email:
        message_parts.append("Apply by email")
    elif mode == "link" and not link:
        message_parts.append("Apply via application link")
    elif mode == "telegram" and not phone:
        message_parts.append("Apply via Telegram")
    elif mode == "online":
        if link:
            message_parts.append(f"Apply via link: {link}")
        elif phone:
            message_parts.append(f"Apply via Telegram: {phone}")
        else:
            message_parts.append("Apply online")
    if credentials:
        message_parts.append("Credentials requested")
    if single_pdf:
        message_parts.append("Single combined PDF requested")

    detail = "".join(rows_html)
    if message_parts:
        detail += (
            '<div class="apply-message apply-ok" style="margin-top:6px">'
            + _e(" · ".join(message_parts))
            + "</div>"
        )
    elif not rows_html:
        return (
            '<span class="apply-message apply-none" style="color:#8f99a4">'
            "Not identified</span>"
        )
    return detail


def _build_apply_message(row: Optional[Mapping[str, Any]]) -> str:
    """Build the human-readable application note from stored apply details."""
    if not row:
        return ""
    parts: list[str] = []
    note = str(_value(row, "apply_note", "") or "").strip()
    if note:
        parts.append(note)
    mode = str(_value(row, "apply_mode", "") or "").strip()
    email = str(_value(row, "apply_email", "") or "").strip()
    subject = str(_value(row, "apply_subject", "") or "").strip()
    link = str(_value(row, "apply_link", "") or "").strip()
    phone = str(_value(row, "apply_phone", "") or "").strip()
    if email:
        parts.append(f"Email: {email}" + (f" · Subject: {subject}" if subject else ""))
    if link:
        parts.append(f"Link: {link}")
    if phone:
        parts.append(f"Telegram phone: {phone}")
    if mode == "button":
        parts.append("Apply button: click manually")
    elif mode == "in_person":
        parts.append("In person: walk in to apply")
    elif mode == "others":
        parts.append("Other method: see note above")
    elif mode == "email" and not email:
        parts.append("Apply by email")
    elif mode == "link" and not link:
        parts.append("Apply via application link")
    elif mode == "telegram" and not phone:
        parts.append("Apply via Telegram")
    elif mode == "online":
        if link:
            parts.append(f"Apply via link: {link}")
        elif phone:
            parts.append(f"Apply via Telegram: {phone}")
        else:
            parts.append("Apply online")
    if str(_value(row, "apply_credentials", 0) or 0) == "1":
        parts.append("Credentials requested")
    if str(_value(row, "apply_single_pdf", 0) or 0) == "1":
        parts.append("Single combined PDF requested")
    return " · ".join(parts)


def _open_outlook_draft(
    to: str, subject: str, body: str, attachments: list[str]
) -> bool:
    """Create a visible Outlook draft with attachments — never sends it.

    Returns True if Outlook accepted the draft. Any failure (Outlook not
    installed, COM blocked, etc.) returns False so the caller can fall back
    to a ``mailto:`` compose link.
    """
    import base64

    def b64(value: str) -> str:
        return base64.b64encode(value.encode("utf-8")).decode("ascii")

    lines = [
        "$ErrorActionPreference = 'Stop'",
        "$outlook = New-Object -ComObject Outlook.Application",
        "$mail = $outlook.CreateItem(0)",
        "$mail.To = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('"
        + b64(to) + "'))",
        "$mail.Subject = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('"
        + b64(subject) + "'))",
        "$mail.Body = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('"
        + b64(body) + "'))",
    ]
    for path in attachments:
        lines.append(
            "$mail.Attachments.Add([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('"
            + b64(str(path)) + "'))) | Out-Null"
        )
    lines.append("$mail.Display()")
    script = "\n".join(lines)
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            timeout=45,
        )
        return completed.returncode == 0
    except Exception:
        return False


def _find_credentials_pdf(target_dir: str) -> str:
    """Return the credentials PDF in Desktop/tailored if present."""
    try:
        folder = Path(target_dir)
        if not folder.is_dir():
            return ""
        candidates = [
            p for p in folder.iterdir()
            if p.is_file()
            and p.suffix.casefold() == ".pdf"
            and p.name.casefold().startswith("credentials")
        ]
        if not candidates:
            return ""
        candidates.sort(key=lambda p: p.name.casefold())
        return str(candidates[0])
    except OSError:
        return ""


def _combine_pdfs(paths: list[str], out_path: Path) -> bool:
    """Merge PDFs in the given order into ``out_path`` using pdfunite.

    pdfunite ships with MiKTeX. Returns True when ``out_path`` was written.
    """
    if len(paths) < 2:
        return False
    tool = shutil.which("pdfunite")
    if not tool:
        return False
    try:
        if out_path.exists():
            out_path.unlink()
        completed = subprocess.run(
            [tool, *paths, str(out_path)],
            capture_output=True,
            timeout=120,
        )
        return (
            completed.returncode == 0
            and out_path.is_file()
            and out_path.stat().st_size > 0
        )
    except Exception:
        return False


def render_review(
    row: Optional[Mapping[str, Any]],
    *,
    token: str,
    view: str,
    query: str,
    channel: str,
    deadline: str,
    today: str,
    include_tailored: bool = False,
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
    focus_count: int = 0,
    focus_due_count: int = 0,
    similar_count: int = 0,
    in_person_count: int = 0,
    ready_to_apply_count: int = 0,
    other_count: int = 0,
    skills_count: int = 0,
    active_runs_count: int = 0,
    page: int = 1,
    page_size: int = 500,
    total_pages: int = 1,
    error: str = "",
    paused: bool = False,
    has_posting: bool = False,
    has_apply_details: bool = False,
    apply_message: str = "",
    apply_error: str = "",
) -> bytes:
    counts = f"{total_saved} saved · {total_archived} archived · {total_trashed} in Trash"
    tomorrow = (date.fromisoformat(today) + timedelta(days=1)).isoformat()
    after_tomorrow = (date.fromisoformat(today) + timedelta(days=2)).isoformat()
    next_deadline = ""
    if deadline:
        try:
            next_deadline = (date.fromisoformat(deadline) + timedelta(days=1)).isoformat()
        except ValueError:
            next_deadline = ""
    today_class = "btn active-filter" if deadline == today else "btn"
    tomorrow_class = "btn active-filter" if deadline == tomorrow else "btn"
    after_tomorrow_class = "btn active-filter" if deadline == after_tomorrow else "btn"
    no_deadline_class = "btn active-filter" if _is_no_deadline(deadline) else "btn"
    # <input type="date"> rejects the sentinel, so show an empty date box while
    # the "No deadline" quick filter is active.
    deadline_value = "" if _is_no_deadline(deadline) else deadline
    next_deadline_control = (
        f'<a class="btn" title="Show jobs due the day after {_e(deadline)}" '
        f'href="{_e(_review_query(token, view=view, query=query, channel=channel, deadline=next_deadline, include_tailored=include_tailored))}">'
        f'Next day {icon("arrow-right")}</a>'
        if next_deadline else
        f'<span class="btn disabled" aria-disabled="true" title="Choose a deadline date first">Next day {icon("arrow-right")}</span>'
    )
    include_class = "btn active-filter" if include_tailored else "btn"
    include_href = _review_query(
        token, view=view, query=query, channel=channel, deadline=deadline,
        include_tailored=not include_tailored,
    )
    include_title = (
        "Hide jobs that already have tailored files again"
        if include_tailored else
        "Also show jobs that already have tailored files"
    )
    tailored_filter_group = (
        '<div class="filter-group" aria-label="Tailored files filter">'
        '<span class="filter-group-label">Tailored files</span>'
        '<div class="filter-actions">'
        f'<a class="{include_class}" aria-pressed="{"true" if include_tailored else "false"}" '
        f'title="{_e(include_title)}" href="{_e(include_href)}">Include tailored</a>'
        '</div></div>'
        if view in {"active", "similar"} else ""
    )
    tabs = _view_tabs(
        token,
        view=view,
        query=query,
        channel=channel,
        deadline=deadline,
        include_tailored=include_tailored,
        total_archived=total_archived,
        total_trashed=total_trashed,
        focus_count=focus_count,
        focus_due_count=focus_due_count,
        similar_count=similar_count,
        in_person_count=in_person_count,
        ready_to_apply_count=ready_to_apply_count,
        other_count=other_count,
        skills_count=skills_count,
        active_count=total_saved,
    )
    undo_ids = _parse_undo_ids(undo_id)
    undo_hidden = (
        f'<input type="hidden" name="undo_ids" value="{_e(",".join(str(item) for item in undo_ids))}">'
        if len(undo_ids) > 1 else ""
    )
    undo_control = (
        _action_form(
            undo_ids[0], token, view, query, channel, deadline,
            include_tailored=include_tailored,
            action="undo_trash",
            label="Undo trash (u)" if len(undo_ids) == 1 else f"Undo trash of {len(undo_ids)} posts (u)",
            button_id="act-undo",
            hidden=undo_hidden,
        )
        if undo_ids else ""
    )
    search = f"""
<section class="filter-panel" aria-label="Job filters">
<form class="search filter-form" method="get" action="/">
  {_token_input(token)}
  <input type="hidden" name="view" value="{_e(view)}">
  {'<input type="hidden" name="include_tailored" value="1">' if include_tailored else ''}
  <div class="filter-primary">
    <label class="filter-field filter-keyword" for="job-search"><span>Search jobs</span>
      <input id="job-search" type="search" name="q" value="{_e(query)}" placeholder="Title, company, skill, or keyword">
    </label>
    <label class="filter-field" for="deadline-filter"><span>Deadline date</span>
      <input id="deadline-filter" type="date" name="deadline" value="{_e(deadline_value)}">
    </label>
    <label class="filter-field" for="channel-filter"><span>Channel</span>
      <select id="channel-filter" name="channel">
        <option value="">All channels</option>
        {''.join(f'<option value="{_e(c)}"{" selected" if c == channel else ""}>{_e(c)}</option>' for c in channels)}
      </select>
    </label>
    <button class="primary" type="submit">{icon("funnel")}Apply filters</button>
  </div>
  <div class="filter-secondary">
    <div class="filter-group" aria-label="Quick deadline filters">
      <span class="filter-group-label">Quick deadline</span>
      <div class="filter-actions">
        <a class="{today_class}" aria-current="{'date' if deadline == today else 'false'}" href="{_e(_review_query(token, view=view, query=query, channel=channel, deadline=today, include_tailored=include_tailored))}">Today</a>
        <a class="{tomorrow_class}" aria-current="{'date' if deadline == tomorrow else 'false'}" href="{_e(_review_query(token, view=view, query=query, channel=channel, deadline=tomorrow, include_tailored=include_tailored))}">Tomorrow</a>
        <a class="{after_tomorrow_class}" aria-current="{'date' if deadline == after_tomorrow else 'false'}" href="{_e(_review_query(token, view=view, query=query, channel=channel, deadline=after_tomorrow, include_tailored=include_tailored))}">After tomorrow</a>
        <a class="{no_deadline_class}" aria-current="{'date' if _is_no_deadline(deadline) else 'false'}" href="{_e(_review_query(token, view=view, query=query, channel=channel, deadline=NO_DEADLINE, include_tailored=include_tailored))}" title="Show jobs whose deadline is unknown">No deadline</a>
        {next_deadline_control}
      </div>
    </div>
    {tailored_filter_group}
    <div class="filter-group" aria-label="Clear filters">
      <span class="filter-group-label">Clear</span>
      <div class="filter-actions">
        <a class="btn clear-filter" href="{_e(_review_query(token, view=view, query=query, channel=channel, include_tailored=include_tailored))}">{icon("x-circle")}Deadline</a>
        <a class="btn clear-filter" href="{_e(_review_query(token, view=view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored))}">{icon("x-circle")}Search</a>
        <a class="btn clear-filter" href="{_e(_review_query(token, view=view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored))}">{icon("x-circle")}Both</a>
      </div>
    </div>
  </div>
</form>
</section>
"""
    overdue_cleanup = "" if view != "active" else f"""
<form class="search" method="post" action="/cleanup/overdue">
  {_token_input(token)}
  <input type="hidden" name="view" value="active">
  <label for="overdue-date">Trash jobs with deadline before</label>
  <input id="overdue-date" type="date" name="deadline_before" value="{_e(today)}" required style="width:12em">
  <button class="danger" type="submit">{icon("broom")}Move overdue jobs to Trash</button>
  <span class="sub">Deletes jobs whose deadline is earlier than the chosen date. Skills roadmap and Other opportunities are kept safe.</span>
</form>
"""

    if paused:
        resume = _review_query(token, view=view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored)
        note = message or "Review paused (q)."
        body = (
            f'<nav class="view-tabs" aria-label="Job lists">{tabs}</nav>{search}{overdue_cleanup}'
            f'<div class="empty"><p>{_e(note)}</p>'
            f'<p>{undo_control}<a class="btn primary" href="{_e(resume)}">{icon("play")}Resume from the start of the queue</a></p></div>'
        )
        return _layout("JobSaver review", body, token=token, counts=counts,
                       active_runs_count=active_runs_count)

    if row is None:
        empty = (
            "Archive is empty — press Archive + open next (z) on a post in the active queue."
            if view == "archive"
            else "Focus is clear. Add a job with Focus (f), or set a reminder from a job card."
            if view == "focus"
            else "No similar hidden posts in this filtered list."
            if view == "similar"
            else "Trash is empty — deleted jobs will be kept here so you can restore them."
            if view == "trash"
            else "No other opportunities yet — press “Move to Other opportunities” on a post in Active to park it here."
            if view == "other"
            else "No skills roadmap posts yet — press “Save for skills roadmap” on a job in Active to keep it here for later analysis."
            if view == "skills"
            else "Nothing to review — run <code>python main.py --once</code>, or open Archive."
        )
        body = (
            f'<nav class="view-tabs" aria-label="Job lists">{tabs}</nav>{search}{overdue_cleanup}'
            f'<div class="empty">{empty}{undo_control}</div>'
        )
        return _layout("JobSaver review", body, token=token, counts=counts,
                       active_runs_count=active_runs_count)

    notice = ""
    if error:
        notice = f'<div class="card" style="border-color:#6b2b2b;color:#ffb4b4">{_e(error)}</div>'
    elif message:
        notice = f'<div class="card" style="border-color:#2c5a3f;color:#a6e3b8">{_e(message)}</div>'
    if undo_control:
        notice += f'<div class="card">{undo_control}</div>'
    similar_info = ""
    if view == "similar":
        similar_info = (
            '<div class="card"><strong>Hidden similar posts</strong><p class="sub">'
            'Posts are grouped when their text is at least 90% similar and their job titles are compatible. '
            'Deadline dates and links are ignored. '
            'A standalone post can also match a copy inside a long multi-job digest; standalone posts are kept first. '
            'Use “Keep separate in Active” if two similar posts are actually different jobs.</p></div>'
        )
    elif view == "active" and similar_count:
        similar_info = ""
    skills_info = ""
    if view == "skills":
        skills_info = (
            '<div class="card"><strong>Skills roadmap</strong>'
            '<p class="sub">Posts saved here are kept for studying market skills and '
            'building a learning roadmap. They are left out of Active, Ready to apply '
            'and In person, and overdue cleanup does not trash them. Paste the full '
            'posting below to save its text for later analysis.</p></div>'
        )

    row_id = _value(row, "id")
    link = _link(row)
    deep = telegram_deep_link(link, int(_value(row, "chat_id", 0)), int(_value(row, "message_id", 0)))
    archived = view == "archive"
    trashed = view == "trash"
    archive_action = "restore_open" if archived else "archive_open"
    similar_ids = list(_value(row, "_similar_ids", []) or [])
    has_similars = len(similar_ids) > 1
    apply_mode = str(_value(row, "apply_mode", "") or "online")
    also_in_person = bool(_value(row, "in_person", 0))
    apply_chip = (
        '<span class="chip warn">in person</span>'
        if apply_mode == "in_person" or also_in_person
        else ""
    )
    if trashed:
        apply_mode_control = ""
    elif apply_mode == "in_person":
        apply_mode_control = _action_form(
            row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
            action="set_online", label="Mark as online application",
            button_id="act-apply-mode", kind="accent",
        )
    elif also_in_person:
        apply_mode_control = _action_form(
            row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
            action="clear_in_person", label="Remove from in-person list",
            button_id="act-apply-mode", kind="accent",
        )
    else:
        apply_mode_control = (
            _action_form(
                row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
                action="set_in_person", label="Mark as in-person application",
                button_id="act-apply-mode", kind="accent",
            )
            + _action_form(
                row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
                action="also_in_person", label="Also list in person (keep online)",
                button_id="act-apply-also", kind="accent",
            )
        )
    archive_label = (
        "Restore this post only" if archived and has_similars
        else "Restore + open next (z)" if archived
        else "Archive this post only" if has_similars
        else "Archive + open next (z)"
    )
    open_href = deep or link or "#"
    previous_href = (
        _review_query(token, view=view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored, row_id=previous_id)
        if previous_id is not None
        else "#"
    )
    previous_button = (
        f'<a class="btn" id="act-prev" href="{_e(previous_href)}" title="Go to the previous job (-)" aria-label="Go to the previous job (-)">{icon("arrow-left")}</a>'
        if previous_id is not None
        else f'<span class="btn" aria-disabled="true" style="opacity:.5;cursor:default" title="No previous job">{icon("arrow-left")}</span>'
    )
    if trashed:
        delete_controls = (
            _action_form(row_id, token, view, query, channel, deadline, include_tailored=include_tailored, action="restore_trash_open", label="Restore + open next", button_id="act-x", kind="success")
            + _action_form(row_id, token, view, query, channel, deadline, include_tailored=include_tailored, action="restore_trash", label="Restore this post only" if has_similars else "Restore", button_id="act-d", kind="success")
        )
        archive_control = ""
    else:
        delete_controls = (
            _action_form(row_id, token, view, query, channel, deadline, include_tailored=include_tailored, action="delete_open", label="Trash + open next (x)", button_id="act-x", kind="danger danger-actions")
            + _action_form(
                row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
                action="trash_similar" if has_similars else "delete",
                label=f"Trash all similar ({len(similar_ids)}) (d)" if has_similars else "Trash (d)",
                button_id="act-d", kind="danger",
            )
            + (
                _action_form(
                    row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
                    action="delete", label="Trash this post only (t)",
                    button_id="act-t", kind="danger",
                )
                if has_similars else ""
            )
        )
        archive_control = _action_form(row_id, token, view, query, channel, deadline, include_tailored=include_tailored, action=archive_action, label=archive_label, button_id="act-z", kind="success")
    focused = bool(_value(row, "focus_at", None))
    focus_control = "" if trashed else _action_form(
        row_id, token, view, query, channel, deadline, include_tailored=include_tailored, action="toggle_focus",
        label="Remove from Focus (f)" if focused else "Add to Focus (f)",
        button_id="act-focus", kind="accent",
    )
    row_is_other = bool(_value(row, "other_at", None))
    if trashed or archived:
        other_control = ""
    elif row_is_other:
        other_control = _action_form(
            row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
            action="unmark_other", label="Move back to Active",
            button_id="act-other", kind="accent",
        )
    else:
        other_control = _action_form(
            row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
            action="mark_other", label="Move to Other opportunities",
            button_id="act-other", kind="accent",
        )
    row_is_skills = bool(_value(row, "skills_at", None))
    if trashed or archived:
        skills_control = ""
    elif row_is_skills:
        skills_control = _action_form(
            row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
            action="unmark_skills", label="Remove from skills roadmap",
            button_id="act-skills", kind="accent",
        )
    else:
        skills_control = _action_form(
            row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
            action="mark_skills", label="Save for skills roadmap",
            button_id="act-skills", kind="accent",
        )
    similarity_control = ""
    if view == "similar":
        similarity_control = _action_form(
            row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
            action="keep_separate", label="Keep separate in Active", button_id="act-separate", kind="accent",
        )
    elif _value(row, "similarity_exempt"):
        similarity_control = _action_form(
            row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
            action="group_similar", label="Group similar posts again", button_id="act-separate", kind="accent",
        )

    group_controls = ""
    if has_similars:
        if trashed:
            group_controls = _action_form(
                row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
                action="restore_similar", label=f"Restore all similar ({len(similar_ids)})",
                button_id="act-restore-similar", kind="success",
            )
        elif archived:
            group_controls = _action_form(
                row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
                action="restore_similar", label=f"Restore all similar ({len(similar_ids)})",
                button_id="act-restore-similar", kind="success",
            )
        else:
            group_controls = _action_form(
                row_id, token, view, query, channel, deadline, include_tailored=include_tailored,
                action="archive_similar", label=f"Archive all similar ({len(similar_ids)})",
                button_id="act-archive-similar", kind="success",
            )

    status_controls = (
        archive_control + focus_control + other_control + skills_control
        + similarity_control + apply_mode_control
    )
    status_group = (
        f'<section class="action-group"><span class="action-group-label">Job status</span>'
        f'<div class="action-buttons">{status_controls}</div></section>'
        if status_controls else ""
    )
    related_group = (
        f'<section class="action-group"><span class="action-group-label">Similar posts</span>'
        f'<div class="action-buttons">{group_controls}</div></section>'
        if group_controls else ""
    )
    restore_mode = trashed
    manage_group = (
        f'<section class="action-group {"restore-group" if restore_mode else "trash-group"}">'
        f'<span class="action-group-label">{"Restore" if restore_mode else "Trash"}</span>'
        f'<div class="action-buttons">{delete_controls}</div></section>'
    )
    actions = f"""
<div class="job-action-groups">
  <section class="action-group navigation-group">
    <span class="action-group-label">Review and navigation</span>
    <div class="action-buttons">
      <a class="btn primary" id="act-open" href="{_e(open_href)}" title="Open job in Telegram (o / Enter)" aria-label="Open job in Telegram (o / Enter)">{icon("telegram-logo")}</a>
      {_action_form(row_id, token, view, query, channel, deadline, include_tailored=include_tailored, action="next_open", label="", icon_name="skip-forward", button_id="act-n", kind="accent", title="Skip this job and open the next one (n)")}
      {previous_button}
      {_action_form(row_id, token, view, query, channel, deadline, include_tailored=include_tailored, action="next", label="", icon_name="arrow-right", button_id="act-gt", title="Go to the next job (+)")}
      <button type="button" id="act-s" title="Show the saved posting text (s)" aria-label="Show the saved posting text (s)">{icon("file-text")}</button>
      <button type="button" id="act-p" title="Paste a job posting into the editor (p)" aria-label="Paste a job posting into the editor (p)">{icon("clipboard")}</button>
      <a class="btn" id="act-q" href="{_e(_review_query(token, view=view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored, done=True))}" title="Quit review (q)" aria-label="Quit review (q)">{icon("sign-out")}</a>
    </div>
  </section>
  {status_group}
  {manage_group}
  {related_group}
</div>
<p class="hint">
  Sorted by deadline: the soonest deadline is reviewed first, and posts with no
  deadline come last. When two posts share a deadline, the one that matched
  more keywords comes first. The CLI keeps the same walk; use
  <code>--review --null-first</code> to put undated posts at the top instead.
  Keys work anywhere except inside a text field.
</p>
"""

    preview = _posting_preview(posting)
    show_block = f'<pre class="show" id="show-text" hidden>{_e(preview)}</pre>'
    position_records = _position_records(row, base_entry=entry)
    position_editors = "".join(
        _position_run_form_html(
            row_id, token, view, query, channel, deadline, include_tailored,
            similar_ids, number, pos_entry,
            posting if number == 1 else _posting_text(row, pos_entry, ""),
        )
        for number, _item_key, pos_entry in position_records
    )
    telegram_content = f"""
<div class="card">
  <div class="row"><strong>Telegram post text</strong><span class="sub">text only · media is not loaded</span></div>
  <div id="telegram-post-text" data-status="{_e(telegram_text_status)}" data-status-url="{_e(telegram_text_url)}">
    {_post_text_markup(telegram_text, telegram_text_status)}
  </div>
</div>
"""

    posted = _day(_value(row, "message_date")) or "unknown"
    deadline_value = str(_value(row, "deadline", "") or "")[:10]
    reminder_value = str(_value(row, "remind_on", "") or "")[:10]
    reminder_display = _e(reminder_value) if reminder_value else "none"
    score_value = _value(row, "match_score")
    score_display = _score_cell(score_value) + (" / 1.00" if score_value is not None else "")
    similar_meta = ""
    if _value(row, "_similar_to_id"):
        primary_view = "active" if view == "similar" else view
        primary_href = _review_query(
            token, view=primary_view, query=query, channel=channel,
            deadline=deadline, include_tailored=include_tailored,
            row_id=_value(row, "_similar_to_id"),
        )
        similar_meta = (
            '<dt>similar to</dt><dd>'
            f'<a href="{_e(primary_href)}">{_e(_value(row, "_similar_to_title"))}</a>'
            f' · {_e(_value(row, "_similarity_pct"))}% content overlap</dd>'
        )
    elif _value(row, "_similar_count"):
        group_ids = list(_value(row, "_similar_ids", []) or [])
        first_alternative = group_ids[1] if len(group_ids) > 1 else None
        similar_href = _review_query(
            token,
            view="similar" if view == "active" else view,
            query=query, channel=channel, deadline=deadline,
            include_tailored=include_tailored,
            row_id=first_alternative,
        )
        similar_meta = (
            '<dt>similar hidden</dt><dd>'
            f'<a href="{_e(similar_href)}">{_e(_value(row, "_similar_count"))} other post(s) to inspect</a></dd>'
        )
    similar_next = ""
    similar_previous = ""
    similar_controls = ""
    similar_ids = list(_value(row, "_similar_ids", []) or [])
    if len(similar_ids) > 1:
        current_index = next(
            (position for position, item_id in enumerate(similar_ids) if str(item_id) == str(row_id)),
            0,
        )
        next_index = (current_index + 1) % len(similar_ids)
        next_id = similar_ids[next_index]
        next_view = (
            ("active" if next_index == 0 else "similar")
            if view in {"active", "similar"} else view
        )
        next_href = _review_query(
            token, view=next_view, query=query, channel=channel,
            deadline=deadline, include_tailored=include_tailored, row_id=next_id,
        )
        previous_index = (current_index - 1) % len(similar_ids)
        previous_id = similar_ids[previous_index]
        previous_view = (
            ("active" if previous_index == 0 else "similar")
            if view in {"active", "similar"} else view
        )
        previous_href = _review_query(
            token, view=previous_view, query=query, channel=channel,
            deadline=deadline, include_tailored=include_tailored, row_id=previous_id,
        )
        current_number = current_index + 1
        similar_previous = (
            f'<a class="btn similar-prev" href="{_e(previous_href)}" '
            f'title="Open the previous similar job">{icon("arrow-left")}Previous similar</a>'
        )
        similar_next = (
            f'<a class="btn similar-next" href="{_e(next_href)}" '
            f'title="Open the next similar job">Next similar {icon("arrow-right")}'
            f'{current_number}/{len(similar_ids)}</a>'
        )
        similar_controls = f'<div class="similar-nav">{similar_previous}{similar_next}</div>'
    deadline_editor = "" if trashed else f"""
  <form method="post" action="/job/{_e(row_id)}/action" class="row" style="margin-top:12px">
    {_hidden_filters(token, view, query, channel, deadline, include_tailored)}
    <label for="deadline-edit">Edit deadline</label>
    <input id="deadline-edit" type="date" name="deadline" value="{_e(deadline_value)}">
    <button name="action" value="set_deadline">{icon("calendar-blank")}Save deadline</button>
    <span class="sub">Leave blank and save to clear it.{f" Applies to all {len(similar_ids)} similar posts." if has_similars else ""}</span>
  </form>
"""
    reminder_editor = "" if trashed else f"""
  <form method="post" action="/job/{_e(row_id)}/action" class="row" style="margin-top:8px">
    {_hidden_filters(token, view, query, channel, deadline, include_tailored)}
    <label for="remind-on">Remind me by</label>
    <input id="remind-on" type="date" name="remind_on" value="{_e(reminder_value)}">
    <button name="action" value="set_reminder">{icon("bell")}Save reminder</button>
    <span class="sub">Saving a date also adds this job to Focus.</span>
  </form>
"""
    trashed_at = (
        f'<dt>moved to Trash</dt><dd>{_e(_value(row, "deleted_at"))}</dd>'
        if trashed
        else ""
    )
    job_items = []
    sidebar_view = "active" if view == "similar" else view
    sidebar_current_id = _value(row, "_similar_to_id") or row_id
    for item in jobs:
        item_id = _value(item, "id")
        href = _review_query(token, view=sidebar_view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored, row_id=item_id)
        current = " current" if str(item_id) == str(sidebar_current_id) else ""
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
    # Pagination controls for large queues (trash especially).
    pagination = ""
    if view == "trash" and total_pages > 1:
        page = max(1, min(page, total_pages))
        prev_page = page - 1 if page > 1 else None
        next_page = page + 1 if page < total_pages else None
        def _page_href(p: int) -> str:
            return _review_query(
                token, view=view, query=query, channel=channel,
                deadline=deadline, include_tailored=include_tailored, page=p,
            )
        prev_html = (
            f'<a class="btn" href="{_e(_page_href(prev_page))}">{icon("arrow-left")}Prev page</a>'
            if prev_page else
            f'<span class="btn" aria-disabled="true" style="opacity:.5;cursor:default">{icon("arrow-left")}Prev page</span>'
        )
        next_html = (
            f'<a class="btn" href="{_e(_page_href(next_page))}">Next page {icon("arrow-right")}</a>'
            if next_page else
            f'<span class="btn" aria-disabled="true" style="opacity:.5;cursor:default">Next page {icon("arrow-right")}</span>'
        )
        pagination = (
            f'<div class="card" style="margin-top:12px"><span class="sub">'
            f'Page {page} of {total_pages} · {total_trashed} trashed total'
            f'</span><div style="margin-top:8px">{prev_html} {next_html}</div></div>'
        )
    body = f"""
<div class="review-layout">
  <div class="review-tabs-fullwidth">
    <nav class="view-tabs" aria-label="Job lists">{tabs}
      <span class="view-position">{index} of {total} · ID { _e(row_id) }</span>
    </nav>
  </div>
  <div class="review-left">
    {similar_info}{skills_info}
    {notice}
    <div class="card job-controls">
      {actions}
    </div>
    <div class="card job-details">
      <div class="row job-heading">
        <span class="channel">{_e(_value(row, "chat_title"))}</span>
        {apply_chip}
        {_badges(entry)}
        {similar_controls}
      </div>
      <dl class="meta" style="margin-top:12px">
        <dt>matched rules</dt><dd>{_e(_value(row, "matched"))}</dd>
        <dt>match score</dt><dd>{score_display} <span class="sub">profile fit, not hiring odds</span></dd>
        <dt>deadline</dt><dd>{_deadline_cell(_value(row, "deadline", None))}</dd>
        <dt>remind by</dt><dd>{reminder_display}</dd>
        {similar_meta}
        <dt>posted</dt><dd>{_e(posted)}</dd>
        {trashed_at}
        <dt>telegram</dt><dd>{f'<a href="{_e(link)}" target="_blank" rel="noreferrer">{_e(link)}</a>' if link else '(no stored link)'}</dd>
        <dt>row id</dt><dd><code>{_e(row_id)}</code> · message #{_e(_value(row, "message_id"))}</dd>
      </dl>
      {deadline_editor}
      {reminder_editor}
      {show_block}
    </div>
  </div>
  <div class="review-splitter" data-side="left"></div>
  <div class="review-middle">
    {telegram_content}

    <div class="card posting-editor">
      <strong>Job posting and application tools</strong>
      <p class="muted" style="margin:6px 0 10px">
        Telegram is usually only the teaser. Open (o), copy the listing, paste it
        here. Choose the note status and application date below. Note only never
        includes a cover letter; adding one is a separate explicit action. AI work
        opens its progress in a new tab, so you can keep reviewing jobs here.
      </p>
      {position_editors}
      <form method="post" action="/job/{_e(row_id)}/action" style="margin-top:10px">
        {_hidden_filters(token, view, query, channel, deadline, include_tailored)}
        <input type="hidden" name="action" value="add_position">
        <button class="accent" type="submit">{icon("plus-circle")}Add another position</button>
        <span class="sub">Adds a second position under this same job post.</span>
      </form>
      <div class="posting-action-groups">
          <section class="posting-action-group">
            <span class="posting-group-label">Apply</span>
            <div class="posting-action-buttons">
              <form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex; gap:6px; align-items:center; margin:0;">
                {_token_input(token)}
                <input type="hidden" name="view" value="{_e(view)}">
                <input type="hidden" name="q" value="{_e(query)}">
                <input type="hidden" name="channel" value="{_e(channel)}">
                <input type="hidden" name="filter_deadline" value="{_e(deadline)}">
                {'<input type="hidden" name=\"filter_include_tailored\" value=\"1\">' if include_tailored else ''}
                <input type="hidden" name="action" value="apply_identify">
                <input type="hidden" name="position" value="1">
                <button type="submit"{' disabled' if not has_posting else ''} title="{'Paste the job posting first.' if not has_posting else 'Ask the model how to apply.'}">{icon("magic-wand")}Identify application</button>
              </form>
              <form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex; gap:6px; align-items:center; margin:0;">
                {_token_input(token)}
                <input type="hidden" name="view" value="{_e(view)}">
                <input type="hidden" name="q" value="{_e(query)}">
                <input type="hidden" name="channel" value="{_e(channel)}">
                <input type="hidden" name="filter_deadline" value="{_e(deadline)}">
                {'<input type="hidden" name=\"filter_include_tailored\" value=\"1\">' if include_tailored else ''}
                <input type="hidden" name="action" value="apply_this_job">
                <input type="hidden" name="position" value="1">
                <button type="submit"{' disabled' if not has_apply_details else ''} title="{'Identify the application method first.' if not has_apply_details else 'Apply to this job (next step).'}">{icon("paper-plane-tilt")}Apply this job</button>
              </form>
            </div>
          </section>
          <section class="posting-action-group">
            <span class="posting-group-label">Identified apply method</span>
            <div class="posting-action-buttons">
              {_apply_details_html(row, apply_error)}
            </div>
          </section>
      </div>
    </div>
  </div>
  <div class="review-splitter" data-side="right"></div>
  <div class="review-right">
    {search}
    {sidebar}{pagination}
    {overdue_cleanup}
  </div>
</div>
"""
    return _layout(
        f"[{index}/{total}] {_value(row, 'chat_title')} · JobSaver",
        body,
        token=token,
        counts=counts,
        auto_open=auto_open and bool(deep or link),
        in_person_count=in_person_count,
        ready_to_apply_count=ready_to_apply_count,
        active_runs_count=active_runs_count,
    )


def render_in_person(
    *,
    token: str,
    rows: list[Mapping[str, Any]],
    message: str = "",
    total_saved: int = 0,
    total_archived: int = 0,
    total_trashed: int = 0,
    focus_count: int = 0,
    focus_due_count: int = 0,
    in_person_count: int = 0,
    other_count: int = 0,
    skills_count: int = 0,
    active_runs_count: int = 0,
) -> bytes:
    counts = f"{total_saved} saved · {total_archived} archived · {total_trashed} in Trash"
    tabs = _view_tabs(
        token,
        view="in_person",
        total_archived=total_archived,
        total_trashed=total_trashed,
        focus_count=focus_count,
        focus_due_count=focus_due_count,
        in_person_count=in_person_count,
        other_count=other_count,
        skills_count=skills_count,
        active_count=total_saved,
    )
    notice = (
        f'<div class="card" style="border-color:#2c5a3f;color:#a6e3b8">{_e(message)}</div>'
        if message else ""
    )
    back_to_active = _review_query(token, view="active")
    cards: list[str] = []
    state = pipeline.load_state()
    for row in rows:
        row_id = _value(row, "id")
        entry = pipeline.entry_for(pipeline.state_key(row))
        title = (
            _post_title(row)
            or str(_value(row, "matched"))
            or str(_value(row, "chat_title"))
            or f"Job {row_id}"
        )
        link = _link(row)
        job_page = f"/job/{_e(row_id)}?t={quote(token)}"
        records = _position_records(row)
        artifacts = _all_position_artifacts(records)
        # Per-position paste + tailor editors straight from this tab.
        paste_editors = ""
        for number, _item_key, entry in records:
            position_posting = _posting_text(row, entry, "")
            chip_class = "chip ok" if position_posting else "chip"
            chip_label = f'Pasted {icon("check")}' if position_posting else "Not pasted"
            paste_editors += (
                f'<section class="position-editor" id="position-{number}" '
                f'data-position="{number}" style="margin-top:12px">'
                f'<div class="row position-heading">'
                f'<strong>Position {number}</strong>'
                f'{_position_status_badges(entry)}'
                f'</div>'
                f'<form method="post" action="/job/{_e(row_id)}/run">'
                f'{_token_input(token)}'
                f'<input type="hidden" name="position" value="{number}">'
                f'<label class="posting-label" for="posting-input-{number}">Full job posting</label>'
                f'<textarea id="posting-input-{number}" name="posting" '
                f'placeholder="Paste the full job description here">{_e(position_posting)}</textarea>'
                f'<span class="{chip_class}">{chip_label}</span>'
                f'<button class="primary" type="submit" formtarget="_blank" style="margin-top:6px">'
                f'{icon("scissors")}Tailor selected</button></form>'
                f'</section>'
            )
        if artifacts:
            items = _artifact_action_items(
                artifacts,
                token,
                f"/job/{_e(row_id)}/open-artifact",
                referer=_in_person_query(token),
                filters=(
                    '<input type="hidden" name="return_view" value="in_person">'
                    '<input type="hidden" name="view" value="in_person">'
                    '<input type="hidden" name="position" value="1">'
                ),
            )
            artifact_block = (
                '<div class="artifact-block"><strong>Tailored documents</strong>'
                f'<ul class="artifact-list">{items}</ul>'
                '<div class="row" style="margin-top:8px">'
                f'<form method="post" action="/job/{_e(row_id)}/clean-artifacts"'
                f' onsubmit="return confirm(\'{_CLEAN_JOB_CONFIRM}\')">'
                f'{_token_input(token)}'
                '<input type="hidden" name="return_view" value="in_person">'
                '<input type="hidden" name="view" value="in_person">'
                '<input type="hidden" name="position" value="1">'
                f'<button class="danger" type="submit">{icon("broom")}Clean this job\'s files</button>'
                '</form>'
                f'<form method="post" action="/job/{_e(row_id)}/move-to-desktop">'
                f'{_token_input(token)}'
                '<input type="hidden" name="return_view" value="in_person">'
                '<input type="hidden" name="view" value="in_person">'
                '<input type="hidden" name="position" value="1">'
                f'<button class="accent" type="submit">{icon("copy")}Copy CV + cover letter to Desktop/tailored</button>'
                '</form>'
                f'<form method="post" action="/job/{_e(row_id)}/action">'
                f'{_token_input(token)}'
                '<input type="hidden" name="return_view" value="in_person">'
                '<input type="hidden" name="view" value="in_person">'
                '<input type="hidden" name="position" value="1">'
                '<input type="hidden" name="action" value="combine_print">'
                f'<button class="primary" type="submit">{icon("printer")}Combine all for printing (PDF)</button>'
                '</form>'
                '</div></div>'
            )
        else:
            artifact_block = (
                '<p class="sub">No tailored documents saved yet. Paste the full job posting '
                'above and use “Tailor selected” to generate them, or open the job page.</p>'
            )
        apply_mode = str(_value(row, "apply_mode", "") or "")
        if apply_mode == "in_person":
            # In-person-only job: switching to online drops the in-person
            # application entirely.
            remove_in_person = f'''
<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex">
  {_token_input(token)}
  <input type="hidden" name="view" value="in_person">
  <input type="hidden" name="return_view" value="in_person">
  <button name="action" value="set_online">{icon("desktop")}Mark as online application</button>
</form>'''
        else:
            # Dual job (online + in person): removing the in-person flag keeps
            # the online application method and its Ready to apply entry.
            remove_in_person = f'''
<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex">
  {_token_input(token)}
  <input type="hidden" name="view" value="in_person">
  <input type="hidden" name="return_view" value="in_person">
  <button name="action" value="clear_in_person">{icon("person-simple-walk")}Remove from in-person list</button>
</form>'''
        # Per-position paste + tailor editors straight from the in-person page.
        paste_editors = ""
        for number, _item_key, entry in records:
            position_posting = _posting_text(row, entry, "")
            chip_class = "chip ok" if position_posting else "chip"
            chip_label = f'Pasted {icon("check")}' if position_posting else "Not pasted"
            paste_editors += (
                f'<section class="position-editor" id="position-inp-{number}" '
                f'data-position="{number}" style="margin-top:12px">'
                f'<div class="row position-heading">'
                f'<strong>Position {number}</strong>'
                f'{_position_status_badges(entry)}'
                f'</div>'
                f'<form method="post" action="/job/{_e(row_id)}/run">'
                f'{_token_input(token)}'
                f'<input type="hidden" name="view" value="in_person">'
                f'<input type="hidden" name="return_view" value="in_person">'
                f'<input type="hidden" name="position" value="{number}">'
                f'<label class="posting-label" for="posting-input-inp-{number}">Full job posting</label>'
                f'<textarea id="posting-input-inp-{number}" name="posting" '
                f'placeholder="Paste the full job description here">{_e(position_posting)}</textarea>'
                f'<span class="{chip_class}">{chip_label}</span>'
                f'<button class="primary" type="submit" formtarget="_blank" style="margin-top:6px">'
                f'{icon("scissors")}Tailor selected</button></form>'
                f'</section>'
            )
        # Job-note buttons per position (like the Active tab).
        note_buttons = ""
        for number, _item_key, entry in records:
            status = str(entry.get("status") or "researching")
            note_buttons += (
                f'<form method="post" action="/job/{_e(row_id)}/run" style="display:inline-flex;gap:6px;margin-top:6px">'
                f'{_token_input(token)}'
                f'<input type="hidden" name="view" value="in_person">'
                f'<input type="hidden" name="return_view" value="in_person">'
                f'<input type="hidden" name="position" value="{number}">'
                f'<input type="hidden" name="action" value="note">'
                f'<input type="hidden" name="status" value="{_e(status)}">'
                f'<button type="submit" formtarget="_blank">{icon("note-pencil")}Create/update job note (position {number})</button>'
                f'</form>'
            )
            if entry.get("applied"):
                note_buttons += (
                    f'<span class="chip ok">applied — position {number}</span>'
                )
        # Online-applied dual jobs: Mark applied + cover letter (like Active tab).
        online_note_buttons = ""
        if _value(row, "archived_at", None):
            online_note_buttons = (
                f'<form method="post" action="/job/{_e(row_id)}/run" style="display:inline-flex;gap:6px;margin-top:6px">'
                f'{_token_input(token)}'
                f'<input type="hidden" name="view" value="in_person">'
                f'<input type="hidden" name="return_view" value="in_person">'
                f'<input type="hidden" name="position" value="1">'
                f'<input type="hidden" name="action" value="note_applied">'
                f'<input type="hidden" name="status" value="applied">'
                f'<input type="hidden" name="applied_date" value="{date.today().isoformat()}">'
                f'<input type="hidden" name="gen_email_letter" value="on">'
                f'<input type="hidden" name="gen_pdf_letter" value="on">'
                f'<input type="hidden" name="gen_cv" value="on">'
                f'<button class="success" type="submit" formtarget="_blank">'
                f'{icon("seal-check")}Mark applied + cover letter (position 1)</button>'
                f'</form>'
            )
        mark_applied_in_person = f'''
<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex"
      onsubmit="return confirm('Mark this in-person application as applied? It will leave the in-person list and move to Archive.')">
  {_token_input(token)}
  <input type="hidden" name="view" value="in_person">
  <input type="hidden" name="return_view" value="in_person">
  <button class="success" name="action" value="in_person_applied">{icon("seal-check")}Mark applied (in person)</button>
</form>'''
        other_button = f'''
<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex">
  {_token_input(token)}
  <input type="hidden" name="view" value="in_person">
  <input type="hidden" name="return_view" value="in_person">
  <button name="action" value="{'unmark_other' if _value(row, 'other_at', None) else 'mark_other'}">{icon('list-checks') if _value(row, 'other_at', None) else icon('briefcase')}{'Move back to Active' if _value(row, 'other_at', None) else 'Move to Other opportunities'}</button>
</form>'''
        skills_button = f'''
<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex">
  {_token_input(token)}
  <input type="hidden" name="view" value="in_person">
  <input type="hidden" name="return_view" value="in_person">
  <button name="action" value="{'unmark_skills' if _value(row, 'skills_at', None) else 'mark_skills'}">{icon('graduation-cap')}{'Remove from skills roadmap' if _value(row, 'skills_at', None) else 'Save for skills roadmap'}</button>
</form>'''
        # Drop a job the user no longer wants to apply for.  Same Trash action
        # as the review page (it also removes the tailored files), but it
        # returns to the in-person list.
        trash_job = (
            f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex; margin:0;"'
            ' onsubmit="return confirm(\'Move this in-person job to Trash? It will leave the '
            'in-person list, and its tailored files will be deleted. You can restore the job '
            'from Trash, but not the files.\')">'
            f'{_token_input(token)}'
            '<input type="hidden" name="view" value="in_person">'
            '<input type="hidden" name="return_view" value="in_person">'
            f'<button class="danger" name="action" value="delete">{icon("trash")}Trash job (not applying)</button>'
            '</form>'
        )
        # A dual job can be applied online first; it stays here until the
        # in-person application is finished explicitly.
        online_applied_chip = (
            '<span class="chip ok">online applied</span>'
            if _value(row, "archived_at", None) else ""
        )
        deep = telegram_deep_link(
            link, int(_value(row, "chat_id", 0)), int(_value(row, "message_id", 0))
        )
        open_href = deep or link or ""
        link_cell = (
            f'<a href="{_e(link)}" target="_blank" rel="noreferrer">{_e(link)}</a>'
            if link else "(no stored link)"
        )
        if open_href:
            open_telegram = (
                f'<a class="btn primary" href="{_e(open_href)}">'
                f'{icon("telegram-logo")}Open in Telegram</a>'
            )
        else:
            open_telegram = (
                '<span class="btn" aria-disabled="true" style="opacity:.5;cursor:default">'
                'No Telegram link</span>'
            )
        telegram_web = (
            f' <a class="btn" href="{_e(link)}" target="_blank" rel="noreferrer">{icon("link")}t.me link</a>'
            if link and deep else ""
        )
        cards.append(f'''
<article class="card in-person-card" data-job-id="{_e(row_id)}">
  <div class="row job-heading">
    <span class="channel">{_e(_value(row, "chat_title"))}</span>
    <span class="chip warn">in person</span>{online_applied_chip}
    <strong style="margin-left:6px">{_e(title)}</strong>
  </div>
  <dl class="meta" style="margin-top:8px">
    <dt>deadline</dt><dd>{_deadline_cell(_value(row, "deadline", None))}</dd>
    <dt>posted</dt><dd>{_e(_day(_value(row, "message_date")) or "unknown")}</dd>
    <dt>telegram</dt><dd>{link_cell}</dd>
  </dl>
  <p class="sub apply-label" style="margin-top:10px">How to apply</p>
  {_apply_details_html(row)}
  {artifact_block}
  {paste_editors}
  {note_buttons}
  {online_note_buttons}
  <div class="row" style="margin-top:10px">
    {open_telegram}
    {telegram_web}
    <a class="btn" href="{_e(job_page)}">{icon("file-text")}Job page</a>
    {mark_applied_in_person}
    {remove_in_person}
    {other_button}
    {skills_button}
    {trash_job}
  </div>
</article>''')

    if cards:
        content = "".join(cards)
    else:
        content = (
            '<div class="empty"><p>No in-person applications yet.</p>'
            '<p class="sub">Open a job from the review list and choose '
            '“Mark as in-person application”. Jobs stay online unless you mark them. '
            'Applied in-person jobs are archived and leave this list.</p>'
            f'<p><a class="btn primary" href="{_e(back_to_active)}">{icon("arrow-left")}Back to Active</a></p></div>'
        )
    body = f'''
<nav class="view-tabs" aria-label="Job lists">{tabs}</nav>
{notice}
<section class="card">
  <h2>In-person applications</h2>
  <p class="sub">{len(rows)} job(s) marked for an in-person application, with their tailored documents.
  Every other job is treated as an online application.</p>
</section>
{content}
'''
    return _layout(
        "In person applications · JobSaver",
        body,
        token=token,
        counts=counts,
        in_person_count=in_person_count,
        active_runs_count=active_runs_count,
    )


def render_ready_to_apply(
    *,
    token: str,
    rows: list[Mapping[str, Any]],
    message: str = "",
    total_saved: int = 0,
    total_archived: int = 0,
    total_trashed: int = 0,
    focus_count: int = 0,
    focus_due_count: int = 0,
    in_person_count: int = 0,
    ready_to_apply_count: int = 0,
    other_count: int = 0,
    skills_count: int = 0,
    active_runs_count: int = 0,
    apply_error: str = "",
) -> bytes:
    counts = f"{total_saved} saved · {total_archived} archived · {total_trashed} in Trash"
    tabs = _view_tabs(
        token,
        view="ready_to_apply",
        total_archived=total_archived,
        total_trashed=total_trashed,
        focus_count=focus_count,
        focus_due_count=focus_due_count,
        in_person_count=in_person_count,
        ready_to_apply_count=ready_to_apply_count,
        other_count=other_count,
        skills_count=skills_count,
        active_count=total_saved,
    )
    notice = (
        f'<div class="card" style="border-color:#2c5a3f;color:#a6e3b8">{_e(message)}</div>'
        if message else ""
    )
    back_to_active = _review_query(token, view="active")
    cards: list[str] = []
    state = pipeline.load_state()
    for row in rows:
        row_id = _value(row, "id")
        entry = pipeline.entry_for(pipeline.state_key(row))
        title = (
            _post_title(row)
            or str(_value(row, "matched"))
            or str(_value(row, "chat_title"))
            or f"Job {row_id}"
        )
        link = _link(row)
        job_page = f"/job/{_e(row_id)}?t={quote(token)}"
        records = _position_records(row)
        artifacts = _all_position_artifacts(records)
        # Per-position paste + tailor editors straight from this tab.
        paste_editors = ""
        for number, _item_key, entry in records:
            position_posting = _posting_text(row, entry, "")
            chip_class = "chip ok" if position_posting else "chip"
            chip_label = f'Pasted {icon("check")}' if position_posting else "Not pasted"
            paste_editors += (
                f'<section class="position-editor" id="position-{number}" '
                f'data-position="{number}" style="margin-top:12px">'
                f'<div class="row position-heading">'
                f'<strong>Position {number}</strong>'
                f'{_position_status_badges(entry)}'
                f'</div>'
                f'<form method="post" action="/job/{_e(row_id)}/run">'
                f'{_token_input(token)}'
                f'<input type="hidden" name="position" value="{number}">'
                f'<label class="posting-label" for="posting-input-{number}">Full job posting</label>'
                f'<textarea id="posting-input-{number}" name="posting" '
                f'placeholder="Paste the full job description here">{_e(position_posting)}</textarea>'
                f'<span class="{chip_class}">{chip_label}</span>'
                f'<button class="primary" type="submit" formtarget="_blank" style="margin-top:6px">'
                f'{icon("scissors")}Tailor selected</button></form>'
                f'</section>'
            )
        if artifacts:
            items = _artifact_action_items(
                artifacts,
                token,
                f"/job/{_e(row_id)}/open-artifact",
                referer=_ready_to_apply_query(token),
                filters=(
                    '<input type="hidden" name="return_view" value="ready_to_apply">'
                    '<input type="hidden" name="view" value="ready_to_apply">'
                    '<input type="hidden" name="position" value="1">'
                ),
            )
            artifact_block = (
                '<div class="artifact-block"><strong>Tailored documents</strong>'
                f'<ul class="artifact-list">{items}</ul>'
                '<div class="row" style="margin-top:8px">'
                f'<form method="post" action="/job/{_e(row_id)}/clean-artifacts"'
                f' onsubmit="return confirm(\'{_CLEAN_JOB_CONFIRM}\')">'
                f'{_token_input(token)}'
                '<input type="hidden" name="return_view" value="ready_to_apply">'
                '<input type="hidden" name="view" value="ready_to_apply">'
                f'<button class="danger" type="submit">{icon("broom")}Clean this job\'s files</button>'
                '</form>'
                f'<form method="post" action="/job/{_e(row_id)}/move-to-desktop">'
                f'{_token_input(token)}'
                '<input type="hidden" name="return_view" value="ready_to_apply">'
                '<input type="hidden" name="view" value="ready_to_apply">'
                f'<button class="accent" type="submit">{icon("copy")}Copy CV + cover letter to Desktop/tailored</button>'
                '</form>'
                f'<form method="post" action="/job/{_e(row_id)}/action">'
                f'{_token_input(token)}'
                '<input type="hidden" name="return_view" value="ready_to_apply">'
                '<input type="hidden" name="view" value="ready_to_apply">'
                '<input type="hidden" name="action" value="combine_print">'
                f'<button class="primary" type="submit">{icon("printer")}Combine all for printing (PDF)</button>'
                '</form>'
                '</div></div>'
            )
        else:
            artifact_block = (
                '<p class="sub">No tailored documents saved yet. Open the job page and use '
                '“Tailor CV + cover letter”.</p>'
            )
        apply_mode = str(_value(row, "apply_mode", "") or "online")
        also_in_person = bool(_value(row, "in_person", 0))
        apply_chip = (
            f'<span class="chip warn">{_e(apply_mode)}</span>' if apply_mode != "online" else ""
        )
        if also_in_person and apply_mode != "in_person":
            apply_chip += '<span class="chip warn">in person</span>'
        deep = telegram_deep_link(
            link, int(_value(row, "chat_id", 0)), int(_value(row, "message_id", 0))
        )
        open_href = deep or link or ""
        link_cell = (
            f'<a href="{_e(link)}" target="_blank" rel="noreferrer">{_e(link)}</a>'
            if link else "(no stored link)"
        )
        if open_href:
            open_telegram = (
                f'<a class="btn primary" href="{_e(open_href)}">'
                f'{icon("telegram-logo")}Open in Telegram</a>'
            )
        else:
            open_telegram = (
                '<span class="btn" aria-disabled="true" style="opacity:.5;cursor:default">'
                'No Telegram link</span>'
            )
        telegram_web = (
            f' <a class="btn" href="{_e(link)}" target="_blank" rel="noreferrer">{icon("link")}t.me link</a>'
            if link and deep else ""
        )
        apply_this = (
            f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex; gap:6px; align-items:center; margin:0;">'
            f'{_token_input(token)}'
            '<input type="hidden" name="view" value="ready_to_apply">'
            '<input type="hidden" name="return_view" value="ready_to_apply">'
            '<input type="hidden" name="action" value="apply_this_job">'
            f'<button class="primary" type="submit">{icon("paper-plane-tilt")}Apply this job</button>'
            '</form>'
        )
        mark_online = (
            f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex">'
            f'{_token_input(token)}'
            '<input type="hidden" name="view" value="ready_to_apply">'
            '<input type="hidden" name="return_view" value="ready_to_apply">'
            f'<button name="action" value="set_online">{icon("desktop")}Mark as online application</button>'
            '</form>'
            if apply_mode == "in_person" else ""
        )
        mark_in_person = ""
        if apply_mode != "in_person":
            if also_in_person:
                mark_in_person = (
                    f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex">'
                    f'{_token_input(token)}'
                    '<input type="hidden" name="view" value="ready_to_apply">'
                    '<input type="hidden" name="return_view" value="ready_to_apply">'
                    f'<button name="action" value="clear_in_person" kind="accent">{icon("person-simple-walk")}Remove from in-person list</button>'
                    '</form>'
                )
            else:
                mark_in_person = (
                    f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex">'
                    f'{_token_input(token)}'
                    '<input type="hidden" name="view" value="ready_to_apply">'
                    '<input type="hidden" name="return_view" value="ready_to_apply">'
                    f'<button name="action" value="set_in_person" kind="accent">{icon("person-simple-walk")}Mark as in-person application</button>'
                    '</form>'
                    f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex">'
                    f'{_token_input(token)}'
                    '<input type="hidden" name="view" value="ready_to_apply">'
                    '<input type="hidden" name="return_view" value="ready_to_apply">'
                    f'<button name="action" value="also_in_person" kind="accent">{icon("person-simple-walk")}Also list in person (keep online)</button>'
                    '</form>'
                )
        archived_chip = '<span class="chip ok">applied</span>' if _value(row, "archived_at", None) else ""
        # Mark applied + include cover letter button (opens run in new tab).
        mark_applied = (
            f'<form method="post" action="/job/{_e(row_id)}/run" style="display:inline-flex; gap:6px; align-items:center; margin:0;">'
            f'{_token_input(token)}'
            '<input type="hidden" name="view" value="ready_to_apply">'
            '<input type="hidden" name="return_view" value="ready_to_apply">'
            '<input type="hidden" name="action" value="note_applied">'
            '<input type="hidden" name="status" value="applied">'
            '<input type="hidden" name="applied_date" value="">'
            '<input type="hidden" name="gen_email_letter" value="on">'
            '<input type="hidden" name="gen_pdf_letter" value="on">'
            '<input type="hidden" name="gen_cv" value="on">'
            f'<button class="success" type="submit" formtarget="_blank" title="Mark applied and create/update the job note including the cover letter.">{icon("seal-check")}Mark applied + cover letter</button>'
            '</form>'
        )
        # Drop a job the user no longer wants to apply for.  This is the same
        # Trash action as the review page (it also removes the tailored files),
        # but it returns to Ready to apply instead of the review list.
        trash_job = (
            f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex; margin:0;"'
            ' onsubmit="return confirm(\'Move this job to Trash? It will leave Ready to apply, '
            'and its tailored files will be deleted. You can restore the job from Trash, '
            'but not the files.\')">'
            f'{_token_input(token)}'
            '<input type="hidden" name="view" value="ready_to_apply">'
            '<input type="hidden" name="return_view" value="ready_to_apply">'
            f'<button class="danger" name="action" value="delete">{icon("trash")}Trash job (not applying)</button>'
            '</form>'
        )
        # Identify application button + identified methods display.
        has_posting = bool(entry.get("posting"))
        identify_disabled = ' disabled' if not has_posting else ''
        identify_title = (
            'Paste the job posting first.'
            if not has_posting
            else 'Ask the model how to apply.'
        )
        apply_identify = (
            f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex; gap:6px; align-items:center; margin:0;">'
            f'{_token_input(token)}'
            '<input type="hidden" name="view" value="ready_to_apply">'
            '<input type="hidden" name="return_view" value="ready_to_apply">'
            '<input type="hidden" name="action" value="apply_identify">'
            f'<button type="submit"{identify_disabled} title="{identify_title}">{icon("magic-wand")}Identify application</button>'
            '</form>'
        )
        other_button = (
            f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex">'
            f'{_token_input(token)}'
            '<input type="hidden" name="view" value="ready_to_apply">'
            '<input type="hidden" name="return_view" value="ready_to_apply">'
            f'<button name="action" value="{"unmark_other" if _value(row, "other_at", None) else "mark_other"}">'
            f'{icon("list-checks") if _value(row, "other_at", None) else icon("briefcase")}'
            f'{"Move back to Active" if _value(row, "other_at", None) else "Move to Other opportunities"}</button>'
            '</form>'
        )
        skills_button = (
            f'<form method="post" action="/job/{_e(row_id)}/action" style="display:inline-flex">'
            f'{_token_input(token)}'
            '<input type="hidden" name="view" value="ready_to_apply">'
            '<input type="hidden" name="return_view" value="ready_to_apply">'
            f'<button name="action" value="{"unmark_skills" if _value(row, "skills_at", None) else "mark_skills"}">'
            f'{icon("graduation-cap")}'
            f'{"Remove from skills roadmap" if _value(row, "skills_at", None) else "Save for skills roadmap"}</button>'
            '</form>'
        )
        cards.append(f'''
<article class="card ready-to-apply-card" data-job-id="{_e(row_id)}">
  <div class="row job-heading">
    <span class="channel">{_e(_value(row, "chat_title"))}</span>
    {apply_chip}{archived_chip}
    <strong style="margin-left:6px">{_e(title)}</strong>
  </div>
  <dl class="meta" style="margin-top:8px">
    <dt>deadline</dt><dd>{_deadline_cell(_value(row, "deadline", None))}</dd>
    <dt>posted</dt><dd>{_e(_day(_value(row, "message_date")) or "unknown")}</dd>
    <dt>telegram</dt><dd>{link_cell}</dd>
  </dl>
  {artifact_block}
  {paste_editors}
  <div class="row" style="margin-top:10px">
    {apply_identify}
    {apply_this}
    {mark_applied}
    {open_telegram}
    {telegram_web}
    <a class="btn" href="{_e(job_page)}">{icon("file-text")}Job page</a>
    {mark_online}
    {mark_in_person}
    {other_button}
    {skills_button}
    {trash_job}
  </div>
  {_apply_details_html(row, apply_error)}
</article>''')

    if cards:
        content = "".join(cards)
    else:
        content = (
            '<div class="empty"><p>No jobs ready to apply yet.</p>'
            '<p class="sub">Tailor a job first (open it from Active and run '
            '“Tailor CV + cover letter”). Jobs whose tailored files already exist '
            'appear here, ready to apply without re-tailoring.</p>'
            f'<p><a class="btn primary" href="{_e(back_to_active)}">{icon("arrow-left")}Back to Active</a></p></div>'
        )
    body = f'''
<nav class="view-tabs" aria-label="Job lists">{tabs}</nav>
{notice}
<section class="card">
  <h2>Ready to apply</h2>
  <p class="sub">{len(rows)} job(s) already have tailored documents generated and are ready to apply.
  Use “Apply this job” to prepare (not send) the application, or open the documents to review them first.</p>
</section>
{content}
'''
    return _layout(
        "Ready to apply · JobSaver",
        body,
        token=token,
        counts=counts,
        in_person_count=in_person_count,
        ready_to_apply_count=ready_to_apply_count,
        active_runs_count=active_runs_count,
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
    nav_icons = {"": "stack", "INCLUDE": "check-circle", "EXCLUDE": "x-circle", "UNMATCHED": "question"}
    nav_classes = {"": "btn", "INCLUDE": "btn", "EXCLUDE": "btn", "UNMATCHED": "btn"}
    for key, label in (("", "All"), ("INCLUDE", "Included"), ("EXCLUDE", "Excluded"), ("UNMATCHED", "Unmatched")):
        qs = urlencode({"t": token, "decision": key, "q": query})
        active_cls = " active-filter" if decision == key else ""
        nav.append(
            f'<a class="{nav_classes[key]}{active_cls}" href="/analysis?{_e(qs)}">'
            f'{icon(nav_icons[key])}{label} ({sum(counts.values()) if not key else counts.get(key, 0)})</a>'
        )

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
        promote_form = f'''<form method="post" action="/analysis/item/{int(row['id'])}/action">
                  {_token_input(token)}{analysis_context}<input type="hidden" name="action" value="promote">
                  <button class="primary" type="submit">{icon("plus-circle")}__LABEL__</button></form>'''
        trash_form = f'''<form method="post" action="/analysis/item/{int(row['id'])}/action">
                  {_token_input(token)}{analysis_context}<input type="hidden" name="action" value="trash">
                  <button class="danger" type="submit">{icon("trash")}Trash false positive</button></form>'''
        if not saved_id:
            # Excluded or unmatched posts that are not yet saved can also be
            # rescued into the active review list without changing any rule.
            label = "Add / restore to active review" if result == "INCLUDE" else "Add to active review"
            local_action = promote_form.replace("__LABEL__", label)
        elif saved_deleted:
            if result == "INCLUDE":
                local_action = promote_form.replace("__LABEL__", "Add / restore to active review")
            elif undo_id == int(row["id"]):
                local_action = f'''<form method="post" action="/analysis/item/{int(row['id'])}/action">
                  {_token_input(token)}{analysis_context}<input type="hidden" name="action" value="undo_trash">
                  <button id="act-undo" type="submit">{icon("arrow-counter-clockwise")}Undo trash (u)</button></form>'''
            else:
                local_action = '<span class="muted">Already in Trash</span>'
        elif row.get("_saved_archived") or row.get("_saved_rules_hidden") or saved_score_hidden:
            note = (
                "Hidden from active jobs by the current rules"
                if row.get("_saved_rules_hidden")
                else "Below cutoff · hidden from active jobs"
                if saved_score_hidden
                else "Archived — not in active jobs"
            )
            label = "Add / restore to active review" if result == "INCLUDE" else "Add to active review"
            local_action = (
                f'<span class="muted">{note}</span> '
                f'<a class="btn" href="/job/{int(saved_id)}?t={quote(token)}">{icon("file-text")}Open review job</a> '
                + promote_form.replace("__LABEL__", label)
            )
            if result != "INCLUDE":
                local_action += trash_form
        elif saved_id and not saved_deleted:
            local_action = f'<a class="btn" href="/job/{int(saved_id)}?t={quote(token)}">{icon("file-text")}Open review job</a> '
            if result != "INCLUDE":
                local_action += trash_form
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
  <div class="row" style="margin-top:10px">{f'<a class="btn" href="{_e(link)}" target="_blank" rel="noreferrer">{icon("telegram-logo")}Open Telegram post</a>' if link else ''}{local_action}</div>
</article>''')
    content = "".join(cards) if cards else '<div class="empty">No scanned posts match this view yet. Run a historical audit below or scan jobs normally; future scans are recorded automatically.</div>'
    notice = f'<div class="card">{_e(message)}</div>' if message else ""
    pages = max(1, (total + page_size - 1) // page_size)
    pager = ""
    if total:
        prev_link = urlencode({"t": token, "decision": decision, "q": query, "page": max(1, page - 1)})
        next_link = urlencode({"t": token, "decision": decision, "q": query, "page": min(pages, page + 1)})
        pager = (
            f'<div class="row" style="margin:10px 0"><span class="muted">Showing {(page-1)*page_size+1}–{min(page*page_size,total)} of {total}</span> '
            f'<a class="btn" href="/analysis?{_e(prev_link)}">{icon("arrow-left")}Previous</a> '
            f'<span>Page {page} of {pages}</span> '
            f'<a class="btn" href="/analysis?{_e(next_link)}">Next{icon("arrow-right")}</a></div>'
        )
    body = f'''
{notice}
<section class="card">
  <h2>Add audited post to active review</h2>
  <p class="sub">Paste a Telegram post link (e.g. https://t.me/c/1234567890/42 or https://t.me/channel/42)
  to add an excluded or unmatched audited post to the active review list without changing any rule.</p>
  <form method="post" action="/analysis/promote-by-link/action" style="margin-top:8px">
    {_token_input(token)}
    <input type="hidden" name="decision" value="{_e(decision)}">
    <input type="hidden" name="q" value="{_e(query)}">
    <input type="hidden" name="page" value="{int(page)}">
    <label style="display:block;font-size:12px;margin-bottom:4px">Telegram post link</label>
    <input name="link" type="text" inputmode="url" placeholder="https://t.me/..." style="width:100%;min-height:42px" required>
    <button class="primary" type="submit" style="margin-top:8px">{icon("plus-circle")}Add to active review</button>
  </form>
</section>
<section class="card">
  <h2>Rule analysis</h2>
  <p>Posts examined: {sum(counts.values())} · Included: {counts.get('INCLUDE', 0)} · Excluded: {counts.get('EXCLUDE', 0)} · Unmatched: {counts.get('UNMATCHED', 0)}</p>
  <p class="hint">The AI classifier is primary during scans. This editor controls fallback rules; reevaluating here uses the keyword matcher only. Use @tier:1–@tier:4 lines to start each group. Tier 1 decides on one hit; Tiers 2–4 need the configured number of distinct positive or negative hits within that tier.</p>
  <form method="post" action="/analysis/rules/action">
    {_token_input(token)}
    <label for="analysis-rules"><strong>Tiered rules</strong> (one per line; use @tier:1–@tier:4 markers and prefix exclusions with !)</label>
    <textarea id="analysis-rules" name="rules" spellcheck="false">{_e(chr(10).join(rules))}</textarea>
    <div class="row"><button class="primary" type="submit">{icon("floppy-disk")}Save rules and reevaluate with fallback</button></div>
  </form>
  <form method="post" action="/analysis/recheck/action" style="margin-top:8px">
    {_token_input(token)}<button type="submit">{icon("arrows-clockwise")}Reevaluate all audited posts with fallback rules</button>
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
    <button class="primary" type="submit">{icon("check")}Apply and refresh active jobs</button>
  </form>
</section>
<section class="card">
  <h2>Audit older Telegram posts</h2>
  <p>Fetch posts from your configured channels and classify them with agent_filter_jobs when enabled; the keyword rules are the fallback. This does not change the review list or scan checkpoints. Results are saved locally and can be rerun safely.</p>
  <form method="post" action="/analysis/rescan/action" class="search">
    {_token_input(token)}
    <label>From <input type="date" name="from" value="{_e(from_date)}" required></label>
    <label>To <input type="date" name="to" value="{_e(to_date)}" required></label>
    <button class="primary" type="submit">{icon("magnifying-glass")}Audit this date range</button>
  </form>
</section>
<form class="search" method="get" action="/analysis">
  {_token_input(token)}<input type="search" name="q" value="{_e(query)}" placeholder="Search post text, rules, or channel">
  <button type="submit">{icon("magnifying-glass")}Search audit</button>
</form>
<div class="row" style="margin-bottom:12px">{''.join(nav)}</div>
{pager}
{content}
{pager}
'''
    return _layout("JobSaver rule analysis", body, token=token, counts="Scan decisions")


def render_tailor_models(
    *,
    token: str,
    config: Mapping[str, Any],
    status: Mapping[str, Any],
    message: str = "",
) -> bytes:
    """Page for online model keys/models plus the last routing decision."""
    masked = tailor_models.public(dict(config))
    models_text = "\n".join(str(item) for item in (config.get("models") or []))
    key_count = len(config.get("keys") or [])
    key_items: list[str] = []
    for item in masked.get("keys") or []:
        label = (
            f' <span class="muted">{_e(str(item.get("label")))}</span>'
            if item.get("label") else ""
        )
        model = (
            f' <span class="chip">{_e(str(item.get("model")))}</span>'
            if item.get("model") else ""
        )
        key_base_url = (
            f' <span class="muted small">@{_e(str(item.get("base_url")))}</span>'
            if item.get("base_url") else ""
        )
        key_items.append(
            f'<li><code>{_e(str(item.get("key") or ""))}</code>{label}{model}{key_base_url}</li>'
        )
    key_rows = "".join(key_items) or '<li class="muted">No online keys saved yet.</li>'
    status_chip = (
        f'<span class="chip {_e(tailor_models.status_class(dict(status)))}">'
        f'{_e(tailor_models.status_summary(dict(status)))}</span>'
    )
    activity_line = tailor_models.activity_summary(dict(status))
    activity_html = (
        f'<p class="sub" id="tailor-activity">{_e(activity_line)}</p>'
        if activity_line else ""
    )
    status_detail = ""
    if status:
        status_detail = f'<pre class="show">{_e(json.dumps(dict(status), ensure_ascii=False, indent=2))}</pre>'
    mode_options = "".join(
        f'<option value="{_e(mode)}"{" selected" if config.get("mode") == mode else ""}>{_e(mode)}</option>'
        for mode in tailor_models.VALID_MODES
    )
    body = f"""
<div class="card">
  <h2 style="margin-top:0">Tailor model</h2>
  <p class="muted">Online (OpenRouter) is tried first when enabled. If a key is
  out of quota the next key is used; when every key is exhausted the local
  llama-server takes over. If neither is reachable the run fails with one
  message that names both problems.</p>
  <p>{status_chip} <a class="btn" href="/?{urlencode({'t': token})}">{icon("arrow-left")}Back to the review</a></p>
  {activity_html}
  {f'<div class="card"><strong>{_e(message)}</strong></div>' if message else ''}
</div>

<div class="card">
  <h3 style="margin-top:0">Configuration</h3>
  <p class="sub">File: <code>{_e(str(tailor_models.config_path()))}</code></p>
  <form method="post" action="/tailor-models/action">
    {_token_input(token)}
    <div class="note-status-controls">
      <label class="note-field"><span>Mode</span>
        <select name="mode">{mode_options}</select>
      </label>
      <label class="note-field"><span>Base URL (OpenAI-compatible)</span>
        <input name="base_url" value="{_e(config.get('base_url') or '')}" placeholder="https://openrouter.ai/api/v1">
      </label>
      <label class="note-field" style="grid-column:1/-1"><span>Models, one per line (tried top to bottom; all keys rotate within each model)</span>
        <textarea name="models" style="min-height:90px" placeholder="anthropic/claude-3.5-sonnet">{_e(models_text)}</textarea>
      </label>
      <label class="note-field" style="grid-column:1/-1"><span>Replace API keys, one per line ({key_count} saved)</span>
        <textarea name="keys" style="min-height:90px" placeholder="Leave blank to keep the saved keys">{''}</textarea>
      </label>
      <label class="note-field"><span>Timeout (seconds)</span>
        <input name="timeout" type="number" min="1" step="1" value="{_e(config.get('timeout') or 600)}">
      </label>
      <label class="note-field"><span>Max tokens</span>
        <input name="max_tokens" type="number" min="1" step="1" value="{_e(config.get('max_tokens') or 4096)}">
      </label>
      <label class="note-field" style="grid-column:1/-1">
        <span><input type="checkbox" name="enabled" value="1" {'checked' if config.get('enabled') else ''}> Use online models</span>
      </label>
      <label class="note-field" style="grid-column:1/-1">
        <span><input type="checkbox" name="clear_keys" value="1"> Delete the saved keys</span>
      </label>
    </div>
    <div class="row">
      <button class="primary" type="submit" name="action" value="save">{icon("floppy-disk")}Save settings</button>
      <button type="submit" name="action" value="test">{icon("check-circle")}Test each key</button>
    </div>
  </form>
  <form method="post" action="/tailor-models/action" style="margin-top:10px">
    {_token_input(token)}
    <input type="hidden" name="action" value="clear_status">
    <button type="submit">{icon("x-circle")}Clear last status</button>
  </form>
  <h4>Saved keys</h4>
  <ul class="queue">{key_rows}</ul>
</div>

<div class="card">
  <h3 style="margin-top:0">Last routing decision</h3>
  {status_detail or '<p class="muted">No run has recorded a model choice yet.</p>'}
  <p class="sub">The same values can be set without the browser:
  <code>python run.py --online-mode auto --online-key KEY --online-model MODEL</code>,
  or with the <code>TAILOR_ONLINE_KEYS</code> / <code>TAILOR_ONLINE_MODELS</code>
  environment variables.</p>
</div>

<div class="card">
  <h3 style="margin-top:0">How fallback works</h3>
  <ol class="muted">
    <li>Models are tried top to bottom; within one model, every key is used before moving on.</li>
    <li>HTTP 401/402 or quota/credit wording retires that key and moves to the next key.</li>
    <li>A region lock, unknown model, or upstream rate limit retires that model after one request.</li>
    <li>When all online targets fail, the local llama-server is probed and used.</li>
    <li>If the local server is down too, the run stops with both errors in the log.</li>
  </ol>
</div>
"""
    return _layout("Tailor models · JobSaver", body, token=token)


def render_run(
    run: Mapping[str, Any], *, token: str, row_id: Any,
    view: str = "active", query: str = "", channel: str = "", deadline: str = "",
    include_tailored: bool = False,
) -> bytes:
    status = run["status"]
    lines = "\n".join(run["lines"][-400:])
    elapsed = run.get("seconds")
    run_id_val = run.get("id") or ""
    run_id = _e(run_id_val)
    changed = run.get("changed") or []
    # Drop files that have been deleted from disk (e.g. via the Clean button)
    # so the list reflects what actually still exists.
    existing_changed: list[str] = []
    for item in changed:
        candidate = Path(item).expanduser()
        if not candidate.is_absolute():
            candidate = pipeline.VAULT_ROOT / candidate
        try:
            if candidate.resolve(strict=True).is_file():
                existing_changed.append(item)
        except OSError:
            pass
    changed = existing_changed

    # Read-only documented check results: when a note is found, offer a button
    # that opens that Markdown document directly in Obsidian.
    match_block = ""
    match_doc = str(run.get("match_doc") or "")
    match_href = _obsidian_uri(match_doc) if match_doc else ""
    if match_href:
        match_block = (
            '<div class="card"><strong>Matched document found</strong>'
            f'<p class="sub"><code>{_e(match_doc)}</code></p>'
            f'<p style="margin:8px 0 0">'
            f'<a class="btn primary" href="{_e(match_href)}">{icon("notebook")}Open in Obsidian</a>'
            f'</p></div>'
        )
    else:
        possible_items: list[str] = []
        for candidate in run.get("match_docs") or []:
            href = _obsidian_uri(str(candidate))
            if href:
                possible_items.append(
                    f'<li class="artifact-item"><code>{_e(candidate)}</code> '
                    f'<a class="btn" href="{_e(href)}">{icon("notebook")}Open in Obsidian</a></li>'
                )
        if possible_items:
            match_block = (
                '<div class="card"><strong>Possible matching documents</strong>'
                f'<ul class="artifact-list">{"".join(possible_items)}</ul></div>'
            )

    # Already tailored files found by the read-only check, or listed on the
    # tailoring confirmation page before any model is invoked.
    tailored_files = [
        str(item) for item in (run.get("tailored_files") or []) if str(item).strip()
    ]
    tailored_identity = " — ".join(
        part for part in (
            str(run.get("tailored_role") or ""),
            str(run.get("tailored_organization") or ""),
        ) if part
    )
    tailored_items = "".join(
        f'<li class="artifact-item"><code>{_e(item)}</code></li>'
        for item in tailored_files
    )
    tailored_block = ""
    if tailored_items and run.get("tailored_check"):
        tailored_block = (
            '<div class="card"><strong>Already tailored files found</strong>'
            + (f'<p class="sub">{_e(tailored_identity)}</p>' if tailored_identity else "")
            + f'<ul class="artifact-list">{tailored_items}</ul>'
            + '<p class="sub">Tailoring this job again will ask whether to replace '
            'these files or create numbered copies.</p></div>'
        )

    # Tailoring confirmation: list the existing tailored files and let the
    # user replace them, keep them and create numbered copies, or cancel and
    # mark the job as tailored using the files that already exist.
    if status == "confirm":
        confirm_id = _e(run.get("id") or "")
        tailored_block = (
            '<div class="card" style="border-color:#8a6d3b">'
            '<strong>Already tailored files found</strong>'
            + (f'<p class="sub">{_e(tailored_identity)}</p>' if tailored_identity else "")
            + f'<ul class="artifact-list">{tailored_items}</ul>'
            + '<p class="sub">Choose how to continue, or cancel and keep the existing '
            'files as this job\'s tailored set.</p>'
            + f'<form method="post" action="/run/{confirm_id}/tailor-choice" '
            'style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px">'
            + _token_input(token)
            + f'<button class="primary" type="submit" name="choice" value="replace">'
            f'{icon("arrows-clockwise")}Continue — replace existing files</button>'
            + f'<button type="submit" name="choice" value="numbered">'
            f'{icon("stack")}Continue — keep existing, create numbered copies</button>'
            + f'<button class="danger" type="submit" name="choice" value="cancel">'
            f'{icon("x-circle")}Cancel — keep existing files and mark as tailored</button>'
            + '</form></div>'
        )

    if status in {"running", "queued"}:
        # The run page polls /run/<id> with JavaScript.  A <meta refresh> here
        # would reload the whole document every two seconds and defeat that.
        refresh = ""
        if status == "running":
            heading = f"Running {_e(run['kind'])}… ({elapsed:.0f}s)" if elapsed else f"Running {_e(run['kind'])}…"
        elif status == "queued":
            heading = f"Queued {_e(run['kind'])} · position {int(run.get('queue_position') or 2)}"
        result = ""
        action_buttons = ""
    elif status == "confirm":
        # Tailoring was requested for a job that already has tailored files.
        # Nothing has been queued yet: show the files and ask what to do.
        refresh = ""
        heading = "Tailored files already exist"
        result = ""
        action_buttons = ""
    else:
        refresh = ""
        ok = bool(run.get("ok"))
        color = "#a6e3b8" if ok else "#ffb4b4"
        summary = run.get("summary") or ""
        heading = f"Finished — {_e(run['kind'])}"
        run_page = f"/run/{run_id}?t={quote(token)}"
        items = _artifact_action_items(changed, token, f"/run/{run_id}/open", referer=run_page)
        result = (
            f'<div class="card" style="border-color:{color};color:{color}">{_e(summary)}</div>'
            + (f'<div class="card"><strong>Files written or changed</strong><ul class="artifact-list">{items}</ul></div>' if items else "")
        )

        # --- action buttons for finished runs ---
        retry_btn = ""
        if status == "failed" and run.get("action"):
            retry_btn = f'''
<form method="post" action="/run/{run_id}/retry" style="margin:8px 0">
  {_token_input(token)}
  <button class="primary" type="submit">{icon("arrows-clockwise")}Retry / rerun this tailoring</button>
</form>'''

        clean_all_btn = ""

        move_desktop_btn = ""
        if changed and status == "done":
            move_desktop_btn = f'''
<form method="post" action="/run/{run_id}/move-to-desktop" style="margin:8px 0">
  {_token_input(token)}
  <button class="accent" type="submit">{icon("copy")}Copy CV + cover-letter PDF to Desktop/tailored</button>
</form>'''

        action_buttons = retry_btn + clean_all_btn + move_desktop_btn

        open_job_btn = ""
        if row_id and run.get("kind") in {"tailor", "letter"}:
            open_job_btn = (
                f'<p style="margin:10px 0">'
                f'<a class="btn primary" href="{_e(_review_query(token, view=view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored, row_id=row_id))}">'
                f'{icon("paper-plane-tilt")}Open this job — apply using the generated files'
                f'</a>'
                f'</p>'
            )

        action_buttons = retry_btn + clean_all_btn + move_desktop_btn + open_job_btn

    back = (
        _review_query(token, view=view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored, row_id=row_id)
        if row_id else _review_query(token, view=view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored)
    )
    cancel = ""
    queue_notice = (
        '<div class="card">This task will start automatically when the current task finishes.</div>'
        if status == "queued" else ""
    )
    if status == "queued":
        cancel = f'''<form method="post" action="/run/{_e(run["id"])}/cancel" style="margin-top:10px">
  {_token_input(token)}<button class="danger" type="submit">{icon("stop-circle")}Cancel this queued task</button></form>'''
    elif status == "running":
        cancel = f'''<form method="post" action="/run/{_e(run["id"])}/cancel" style="margin-top:10px" onsubmit="return confirm('Stop this tailoring run? Files already created will be kept, but the agent will stop right away.')">
  {_token_input(token)}<button class="danger" type="submit">{icon("stop-circle")}Cancel / Stop this run</button></form>'''
    elif status == "cancelled":
        result = '<div class="card">This task was cancelled. No new agent files were changed after the cancel.</div>'

    # --- posting text shown at the top for analysis ---
    posting_text = run.get("posting") or ""
    posting_block = ""
    if posting_text:
        preview_lines = posting_text.splitlines()[:80]
        posting_preview = "\n".join(preview_lines)
        if len(posting_text.splitlines()) > 80:
            posting_preview += "\n… (truncated)"
        posting_block = f'''
<div class="card">
  <div class="row"><strong>Job posting (pasted)</strong><span class="sub">the text sent to the agent — for reference while the run runs</span></div>
  <pre class="show">{_e(posting_preview)}</pre>
</div>
'''

    tailor_card = ""
    if str(run.get("kind") or "") in {"tailor", "letter"}:
        tailor_payload = run.get("tailor_status") or tailor_models.status_payload()
        tailor_summary = tailor_models.status_summary(tailor_payload)
        tailor_class = tailor_models.status_class(tailor_payload)
        activity = tailor_models.activity_summary(tailor_payload)
        endpoint = str((tailor_payload or {}).get("endpoint") or "")
        reason = str((tailor_payload or {}).get("reason") or "")
        connection = " · ".join(part for part in (reason, endpoint) if part)
        tailor_card = (
            f'<div class="card" id="tailor-status-card">'
            f'<span class="chip {_e(tailor_class)}" id="tailor-status-text">{_e(tailor_summary)}</span> '
            f'<a class="btn" href="/tailor-models?{urlencode({"t": token})}">{icon("sliders-horizontal")}Change model or keys</a>'
            f'<div class="sub" id="tailor-activity">{_e(activity or "no request sent yet")}</div>'
            + (f'<div class="sub" id="tailor-connection">{_e(connection)}</div>' if connection else "")
            + '</div>'
        )

    body = f"""
{refresh}
<p class="muted"><a href="{back}">{icon("arrow-left")} back to the review</a></p>
<h2 style="font-size:16px;margin:8px 0 12px">{heading}</h2>
{tailor_card}
{posting_block}
{queue_notice}
{cancel}
{action_buttons}
{result}
{tailored_block}
{match_block}
<pre class="log">{_e(lines) or '(no output yet)'}</pre>
<div class="row" style="margin-top:14px"><a class="btn" href="{back}">{icon("arrow-left")}Back to the review</a></div>
"""
    return _layout("Agent run · JobSaver", body, token=token)


def render_runs(token: str, runs: list[_Run]) -> bytes:
    """List all active (running / queued) agent runs with links to reopen
    each run page and buttons to cancel them."""
    if not runs:
        body = f"""
<p class="muted">No tailoring or note runs are currently running or queued.</p>
<p><a class="btn" href="/?{urlencode({'t': token})}">{icon("arrow-left")}Back to the review</a></p>
"""
    else:
        rows = ""
        for run in runs:
            status = run.status
            kind = run.kind
            position = run.position
            kind_label = f"{kind}" + (f" · position {position}" if position > 1 else "")
            if status == "running":
                chip = '<span class="chip warn">running</span>'
            else:
                chip = '<span class="chip">queued</span>'
            href = f"/run/{run.id}?t={quote(token)}"
            rows += f'''
<tr>
  <td style="width:140px"><code>{_e(run.id[:8])}</code></td>
  <td>{_e(kind_label)}</td>
  <td>{chip}</td>
  <td style="text-align:right"><a class="btn" href="{_e(href)}">{icon("arrow-square-out")}Open</a>
  <form method="post" action="/run/{_e(run.id)}/cancel" style="display:inline">
    {_token_input(token)}
    <button class="danger" type="submit" style="padding:2px 8px;font-size:11px">{icon("stop-circle")}Cancel</button>
  </form></td>
</tr>'''
        body = f"""
<table class="queue">
  <thead><tr>
    <th>Run id</th><th>Task</th><th>Status</th><th>Action</th>
  </tr></thead>
  <tbody>{rows}</tbody>
</table>
<p class="sub">Open a run to watch its progress in real time. Cancelling a
queued run removes it from the queue; cancelling a running run stops the
agent as soon as it can. Files already created are kept.</p>
<p><a class="btn" href="/?{urlencode({'t': token})}">{icon("arrow-left")}Back to the review</a></p>
"""
    return _layout("Active runs · JobSaver", body, token=token)


def render_message(title: str, text: str, *, token: str, status: str = "ok") -> bytes:
    body = (
        f'<div class="card"><strong>{_e(title)}</strong>'
        f'<p class="muted">{_e(text)}</p>'
        f'<p><a class="btn" href="/?{urlencode({"t": token})}">{icon("arrow-left")}Back to the review</a></p></div>'
    )
    return _layout(title, body, token=token)


def _artifact_open_label(path: str) -> str:
    suffix = Path(path).suffix.casefold()
    return {
        ".pdf": "Open with default app",
        ".md": "Open in Obsidian",
        ".tex": "Open in nvim",
    }.get(suffix, "Open file")


def _obsidian_uri(relative: str) -> str:
    """Return an obsidian:// URI for an existing vault Markdown document."""
    if not relative:
        return ""
    candidate = Path(relative).expanduser()
    if not candidate.is_absolute():
        candidate = pipeline.VAULT_ROOT / candidate
    try:
        target = candidate.resolve(strict=True)
    except OSError:
        return ""
    if not target.is_file() or target.suffix.casefold() != ".md":
        return ""
    return "obsidian://open?path=" + quote(target.as_posix(), safe="/:") + "&paneType=tab"


# Shown before deleting only the chosen job's tailored files (not the note).
_CLEAN_JOB_CONFIRM = (
    "Delete every tailored file saved for this job? "
    "The job note and posting text stay. This cannot be undone."
)


def _existing_artifacts(entry: Mapping[str, Any]) -> list[str]:
    """Artifacts recorded for a job that still exist on disk."""
    existing: list[str] = []
    for item in entry.get("artifacts") or []:
        candidate = Path(str(item)).expanduser()
        if not candidate.is_absolute():
            candidate = pipeline.VAULT_ROOT / candidate
        try:
            if candidate.resolve(strict=True).is_file():
                existing.append(str(item))
        except OSError:
            pass
    return existing


def _clean_job_generated_files(row: Mapping[str, Any]) -> list[str]:
    """Delete the generated files for one saved job and clear its state entry.

    Used when a job is moved to Trash: tailored documents, the job note and the
    stored posting should not linger after the post is deleted.
    """
    key = pipeline.state_key(row)
    entry = pipeline.entry_for(key)
    if not entry:
        return []
    deleted = pipeline.clean_generated_for_entry(entry)
    pipeline.record(key, artifacts=[], posting=None, note=None)
    return deleted


def _parse_similar_ids(raw: str) -> list[int]:
    """Parse a comma-separated list of similar-post database ids."""
    ids: list[int] = []
    for chunk in str(raw or "").replace(" ", "").split(","):
        if chunk.isdigit():
            value = int(chunk)
            if value not in ids:
                ids.append(value)
    return ids


def _artifact_action_items(
    paths: list[str], token: str, endpoint: str, referer: str = "", filters: str = ""
) -> str:
    return "".join(
        f'<li class="artifact-item" data-path="{_e(item)}"><code>{_e(item)}</code><div class="artifact-actions">'
        f'<form method="post" action="{endpoint}">{_token_input(token)}{filters}'
        f'<input type="hidden" name="path" value="{_e(item)}">'
        '<input type="hidden" name="action" value="file">'
        f'<button type="submit">{icon("arrow-square-out")}{_artifact_open_label(str(item))}</button></form>'
        f'<form method="post" action="{endpoint}">{_token_input(token)}{filters}'
        f'<input type="hidden" name="path" value="{_e(item)}">'
        '<input type="hidden" name="action" value="folder">'
        f'<button type="submit">{icon("folder-open")}Open folder</button></form>'
        f'<form method="post" action="/clean-artifact">{_token_input(token)}'
        f'<input type="hidden" name="path" value="{_e(item)}">'
        f'<input type="hidden" name="referer" value="{_e(referer)}">'
        f'<button class="danger" type="submit" style="min-height:34px;padding:4px 8px;font-size:12px">{icon("broom")}Clean</button></form>'
        '</div></li>'
        for item in paths
    )


# --------------------------------------------------------------------------- #
# Agent runs
# --------------------------------------------------------------------------- #
class _Run:
    """One agent run: its output lines, its status, and what it produced."""

    def __init__(self, kind: str, row_id: Any):
        self.id = secrets.token_urlsafe(8)
        self.kind = kind
        self.row_id = row_id
        self.position = 1
        self.view = "active"
        self.query = ""
        self.channel = ""
        self.deadline = ""
        self.include_tailored = False
        # Where the originating page wanted to return (in_person,
        # ready_to_apply, ...); used by the tailor confirmation's cancel path.
        self.return_view = ""
        self.status = "running"
        self.started = time.monotonic()
        self.lines: list[str] = []
        self.summary = ""
        self.changed: list[str] = []
        # Read-only documented-post check: the strong match note (if any) and
        # the weaker candidate notes that were reported alongside it.
        self.match_doc: str = ""
        self.match_docs: list[str] = []
        # Read-only tailored-files check: what already exists for this job and
        # the identity used to look for it.
        self.tailored_files: list[str] = []
        self.tailored_role: str = ""
        self.tailored_organization: str = ""
        self.tailored_check: bool = False
        self.ok = False
        self.error = ""
        self.task: dict[str, Any] | None = None
        self.queue_position = 0
        self.lock = threading.Lock()
        # Retry support: remember what was asked so a failed run can be re-launched.
        self.action: str = ""
        self.posting: str = ""
        self.run_status: str = ""
        self.applied_date: str = ""
        # Which tailored files this run should generate.  Defaults match a full
        # run; _queue_agent_run records the checkboxes the user actually chose.
        self.gen_email_letter: bool = True
        self.gen_pdf_letter: bool = True
        self.gen_cv: bool = True
        # Similar-post ids in the same group as this job; used to archive the
        # whole group when the job is marked applied.
        self.similar_ids: list[int] = []
        # Which task queue this run belongs to: "tailor" (cloud models) or
        # "note" (local models).  Tailor and note runs use separate queues so a
        # long tailoring job never blocks a quick job-note run.
        self.queue_type: str = ""
        # The live subprocess.Popen while this run is executing; set by the
        # agent thread so the cancel endpoint can terminate it.
        self.process: Any = None
        # Set to True by the cancel endpoint; the agent thread checks it and
        # stops setting done/failed so "cancelled" survives.
        self.cancelled: bool = False

    def add(self, text: str) -> None:
        with self.lock:
            self.lines.append(text)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "id": self.id,
                "kind": self.kind,
                "row_id": self.row_id,
                "position": self.position,
                "view": self.view,
                "query": self.query,
                "channel": self.channel,
                "deadline": self.deadline,
                "include_tailored": self.include_tailored,
                "return_view": self.return_view,
                "status": self.status,
                # Only the tail is sent to the browser: a long tailoring run
                # emits thousands of lines, and shipping (and re-rendering) all
                # of them every two seconds froze the run page while the agent
                # kept working in the terminal.  ``line_count`` still reports
                # the full total so the page can show progress honestly.
                "lines": list(self.lines[-800:]),
                "line_count": len(self.lines),
                "summary": self.summary,
                "changed": list(self.changed),
                "match_doc": self.match_doc,
                "match_docs": list(self.match_docs),
                "tailored_files": list(self.tailored_files),
                "tailored_role": self.tailored_role,
                "tailored_organization": self.tailored_organization,
                "tailored_check": self.tailored_check,
                "gen_email_letter": self.gen_email_letter,
                "gen_pdf_letter": self.gen_pdf_letter,
                "gen_cv": self.gen_cv,
                "ok": self.ok,
                "error": self.error,
                "queue_position": self.queue_position,
                "seconds": time.monotonic() - self.started,
                "action": self.action,
                "posting": self.posting,
                "run_status": self.run_status,
                "applied_date": self.applied_date,
                "similar_ids": list(self.similar_ids),
                "queue_type": self.queue_type,
            }


# One lock per queue: a tailor run (cloud models) and a note run (local model)
# never block each other, but two runs inside the same queue still serialize.
TAILOR_LOCK = threading.Lock()
NOTE_LOCK = threading.Lock()
TELEGRAM_SESSION_LOCK = threading.Lock()
FETCH_LOCK = TELEGRAM_SESSION_LOCK


def _run_sink(run: _Run) -> Any:
    """Thread-local sink that copies pipeline output into one run log."""

    def capture(*args: Any, **kwargs: Any) -> None:
        run.add(" ".join(str(arg) for arg in args))

    return capture


def _bind_run_output(run: _Run) -> Any:
    """Route this thread's console output into ``run``; return the old sink."""
    return console_module.set_sink(_run_sink(run))


def _recorded_posting_text(entry: Mapping[str, Any]) -> str:
    """Read the job's stored posting text without writing anything."""
    recorded = entry.get("posting")
    if not recorded:
        return ""
    path = Path(str(recorded))
    if not path.is_absolute():
        path = pipeline.VAULT_ROOT / path
    try:
        return pipeline.read_posting(path)
    except OSError:
        return ""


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
    similar_ids: list[int] | None = None,
    gen_email_letter: bool = True,
    gen_pdf_letter: bool = True,
    gen_cv: bool = True,
    position: int = 1,
) -> None:
    lock = TAILOR_LOCK if action in {"tailor", "letter"} else NOTE_LOCK
    with lock:
        _run_agent_locked(
            config, run, row, body, action, status, applied_date, similar_ids,
            gen_email_letter, gen_pdf_letter, gen_cv, position,
        )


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
    with NOTE_LOCK:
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
            raw_path = str(match.get("path") or "")
            if raw_path:
                run.match_doc = raw_path
            path = raw_path or "(matched note path unavailable)"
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
                    candidate_path = str(candidate.get("path") or "")
                    if candidate_path and candidate_path not in run.match_docs:
                        run.match_docs.append(candidate_path)
                    run.add(
                        "Possible match: "
                        + (candidate_path or "(unknown note)")
                        + " — "
                        + "; ".join(str(reason) for reason in candidate.get("reasons", []))
                    )
        run.ok = True
        run.status = "done"


def _run_tailored_check(
    run: _Run, row: Mapping[str, Any] | None, posting: str
) -> None:
    """List already tailored files for this job without invoking a model."""
    with TAILOR_LOCK:
        run.tailored_check = True
        run.add("Read-only check for already tailored files; no model or writes.")
        try:
            key = _run_state_key(run, row)
            entry = pipeline.entry_for(key) if key else {}
            files, role, organization = pipeline.find_tailored_files(
                posting, entry.get("artifacts") or []
            )
        except Exception as exc:  # noqa: BLE001 - report a failed probe honestly
            run.error = str(exc)
            run.summary = f"Could not check existing tailored files: {exc}"
            run.status = "failed"
            run.add(run.summary)
            return
        run.tailored_files = files
        run.tailored_role = role
        run.tailored_organization = organization
        identity = f"{role} — {organization}"
        if files:
            run.summary = f"Found {len(files)} already tailored file(s) for {identity}."
            run.add(run.summary)
            for item in files:
                run.add(f"  {item}")
            run.add(
                "Tailoring this job again will ask whether to replace these "
                "files or create numbered copies."
            )
        else:
            run.summary = f"No already tailored files found for {identity}."
            run.add(run.summary)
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
        previous_sink = _bind_run_output(run)
        root.addHandler(handler)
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
            console_module.reset_sink(previous_sink)
            root.removeHandler(handler)


def _run_audit_range(config: AppConfig, run: _Run, start: datetime, end: datetime) -> None:
    """Read a historical window from Telegram and record local rule decisions."""
    with FETCH_LOCK:
        handler = _RunLogHandler(run)
        root = logging.getLogger()
        previous_sink = _bind_run_output(run)
        root.addHandler(handler)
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
            console_module.reset_sink(previous_sink)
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
    similar_ids: list[int] | None = None,
    gen_email_letter: bool = True,
    gen_pdf_letter: bool = True,
    gen_cv: bool = True,
    position: int = 1,
) -> None:
    previous_sink: Any = None
    bound = False
    key: str | None = None
    try:
        previous_sink = _bind_run_output(run)
        bound = True
        run.position = max(1, int(position or 1))
        title = _value(row, "chat_title") if row is not None else "pasted post"
        msg_id = _value(row, "message_id") if row is not None else "-"
        pipeline.safe_print("─" * 60)
        pipeline.safe_print(f"▶ {action} · {title} #{msg_id} · position {run.position}")
        key = _run_state_key(run, row) or None
        entry = pipeline.entry_for(key) if key else {}
        multi_position = False
        if row is not None:
            try:
                multi_position = len(pipeline.position_entries(pipeline.state_key(row))) > 1
            except Exception:  # noqa: BLE001
                multi_position = False
        path, error = _resolve_posting(row, entry, body)
        if path is None:
            run.error = error
            pipeline.safe_print(f"[!!] {error}")
            run.status = "failed"
            run.summary = error
            return

        pipeline.safe_print(f"  posting: {pipeline.first_line(pipeline.read_posting(path))}")
        pipeline.safe_print(f"  file:    {pipeline.rel(path)}")

        # Capture the live subprocess so the cancel endpoint can terminate it.
        run.process = None

        def _capture_process(proc: Any) -> None:
            with run.lock:
                run.process = proc

        letter_structure = str((run.task or {}).get("letter_structure") or "")
        gen_email_letter = bool(getattr(run, "gen_email_letter", True))
        gen_pdf_letter = bool(getattr(run, "gen_pdf_letter", True))
        gen_cv = bool(getattr(run, "gen_cv", True))
        letter_only = not gen_cv
        is_note_action = action not in {"tailor", "letter"}
        archive_summary = ""
        archive_error = ""
        archived_count = 0
        if action in ("tailor", "letter"):
            if key:
                pipeline.record(
                    key,
                    posting=pipeline.rel(path),
                    tailored_at=pipeline.now_iso(),
                )
            outcome = pipeline.tailor(
                path,
                letter_only=letter_only,
                letter_structure=letter_structure,
                gen_email_letter=gen_email_letter,
                gen_pdf_letter=gen_pdf_letter,
                gen_cv=gen_cv,
                process_hook=_capture_process,
            )
            if outcome.ok:
                try:
                    filed, role, organization, identity_source = pipeline.archive_tailored_outputs(
                        pipeline.read_posting(path),
                        outcome.changed,
                        letter_only=letter_only,
                        gen_email_letter=gen_email_letter,
                        gen_pdf_letter=gen_pdf_letter,
                        gen_cv=gen_cv,
                        identity_context=str(_value(row, "post_text", "") or ""),
                    )
                    outcome.changed = filed
                    archive_summary = f" · filed as {role} — {organization} ({identity_source})"
                    pipeline.safe_print(f"  application files: {archive_summary.lstrip(' ·')}")
                except Exception as exc:  # noqa: BLE001 - report filing errors without losing the agent output
                    archive_error = str(exc)
                    run.error = archive_error
                    pipeline.safe_print(f"[!!] Could not file tailored outputs: {archive_error}")
            if outcome.ok and key:
                step_limit = _step_limit_outcome(outcome)
                if archive_error:
                    pipeline.record(
                        key, artifacts=outcome.changed, failed=True,
                        incomplete=True, error=archive_error,
                    )
                elif step_limit:
                    # Tailoring ran but stopped at the step limit: it did not
                    # finish normally. Flag it unfinished/incomplete so it shows
                    # as retryable instead of looking like a completed tailor.
                    pipeline.record(
                        key, artifacts=outcome.changed, tailored=False,
                        failed=True, incomplete=True,
                        error="Tailoring stopped at the step limit — unfinished, retryable",
                    )
                else:
                    pipeline.record(
                        key, artifacts=outcome.changed, tailored=True,
                        failed=False, incomplete=False, error="",
                    )
            elif key and not outcome.ok:
                step_limit = _step_limit_outcome(outcome)
                pipeline.record(
                    key,
                    tailored=False,
                    failed=True,
                    incomplete=step_limit or bool(outcome.changed),
                    error=outcome.summary(),
                )
        else:
            applied = action == "note_applied"
            cover_letter_file = ""
            if applied:
                cover_letter_file = pipeline.application_cover_letter(entry) or ""
                if not cover_letter_file:
                    raise RuntimeError(
                        "No job-specific tailored cover letter is saved for this posting. "
                        "Tailor its letter first; nothing was marked applied."
                    )
            outcome = pipeline.note(
                path,
                applied=applied,
                cover_letter_file=cover_letter_file,
                update=(action == "note_update"),
                update_if_exists=action in {"note", "note_applied"},
                status=status,
                applied_date=applied_date,
                process_hook=_capture_process,
            )
            note_success = _note_outcome_succeeded(outcome)
            if note_success and key:
                notes = [
                    item for item in outcome.changed if item.startswith(NOTES_PREFIX)
                ]
                note_fields: dict[str, Any] = {
                    "note": notes[0] if notes else str(entry.get("note") or ""),
                    "applied": status == "applied",
                    "status": status,
                    "applied_date": applied_date,
                    "note_at": pipeline.now_iso(),
                }
                if multi_position and status == "applied":
                    note_fields["archived"] = True
                    note_fields["archived_at"] = pipeline.now_iso()
                pipeline.record(key, **note_fields)
            should_archive_row = True
            if note_success and status == "applied" and row is not None and multi_position:
                records = _position_records(row)
                should_archive_row = all(
                    bool(item.get("archived")) or bool(item.get("applied"))
                    for _number, _item_key, item in records
                )
            if note_success and status == "applied" and row is not None and should_archive_row:
                group_ids: list[int] = []
                for item in similar_ids or []:
                    try:
                        group_ids.append(int(item))
                    except (TypeError, ValueError):
                        continue
                current_id_value = int(row["id"])
                if current_id_value not in group_ids:
                    group_ids.insert(0, current_id_value)
                with Store(config.database) as store:
                    targets = {int(item["id"]): item for item in store.saved_rows_by_ids(group_ids)}
                    if current_id_value not in targets:
                        targets[current_id_value] = row
                    for job_id in group_ids:
                        target = targets.get(job_id)
                        if target is None or _value(target, "deleted_at", None):
                            continue
                        store.archive_saved(target["chat_id"], target["message_id"], archived=True)
                        store.clear_focus(target["chat_id"], target["message_id"])
                        archived_count += 1
                pipeline.safe_print(
                    f"  archived: {archived_count} applied job(s) removed from the active review list"
                )

        operation_ok = note_success if is_note_action else outcome.ok and not archive_error
        run.ok = operation_ok
        run.summary = outcome.summary() + archive_summary
        if archive_error:
            run.summary = f"Tailoring finished, but the generated files could not be filed: {archive_error}"
        if is_note_action and not operation_ok:
            run.summary = (
                f"{outcome.agent}: failed (exit {outcome.exit_code}) in {outcome.seconds:.0f}s"
                if outcome.exit_code != 0
                else f"{outcome.agent}: no note was created or updated in {outcome.seconds:.0f}s"
            )
        if operation_ok and status == "applied" and is_note_action and row is not None:
            if multi_position and not should_archive_row:
                run.summary += (
                    f" · position {run.position} archived; other positions remain "
                    "in Ready to apply"
                )
            elif archived_count > 1:
                run.summary += (
                    f" · moved {archived_count} jobs (the applied post and its "
                    "similar posts) to Archive; removed from the active list"
                )
            else:
                run.summary += " · moved to Archive; removed from the active list"
        run.changed = outcome.changed
        # If the user cancelled, keep "cancelled" instead of done/failed.
        if run.cancelled:
            run.status = "cancelled"
            run.ok = False
            run.summary = (run.summary or "") + " · cancelled by user"
        elif operation_ok:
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
        if key and action in {"tailor", "letter"}:
            pipeline.record(
                key, tailored=False, failed=True, incomplete=True, error=str(exc)
            )
    finally:
        if bound:
            console_module.reset_sink(previous_sink)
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
        # Two separate task queues so tailor (cloud models) and note (local
        # models) runs never block each other.  A long tailoring run never
        # holds up a quick job-note run.
        self.tailor_queue: list[str] = []
        self.note_queue: list[str] = []
        self.active_tailor_run: str | None = None
        self.active_note_run: str | None = None
        self.last_postings: dict[int, str] = {}
        self.runs_lock = threading.Lock()
        self.analysis_lock = threading.Lock()
        self.fetch_run_id: str | None = None
        self.telegram_texts: dict[int, str] = {}
        self.telegram_text_status: dict[int, str] = {}
        self.telegram_text_lock = threading.Lock()


def _promote_queue_locked(
    server: ReviewServer, queue_type: str,
) -> tuple[_Run, Mapping[str, Any]] | None:
    """Claim the next queued task for ``queue_type`` when none is running."""
    queue = server.tailor_queue if queue_type == "tailor" else server.note_queue
    active = server.active_tailor_run if queue_type == "tailor" else server.active_note_run
    if active:
        for position, run_id in enumerate(queue, 1):
            run = server.runs.get(run_id)
            if run is not None:
                run.queue_position = position + 1
                run.status = "queued"
        return None
    while queue:
        run_id = queue.pop(0)
        run = server.runs.get(run_id)
        if run is None or run.task is None:
            continue
        if queue_type == "tailor":
            server.active_tailor_run = run_id
        else:
            server.active_note_run = run_id
        run.queue_position = 0
        run.started = time.monotonic()
        run.status = "running"
        for position, pending_id in enumerate(queue, 1):
            pending = server.runs.get(pending_id)
            if pending is not None:
                pending.queue_position = position + 1
                pending.status = "queued"
        return run, run.task
    return None


def _start_queued_agent(server: ReviewServer, run: _Run, task: Mapping[str, Any]) -> None:
    action = str(task.get("action") or "queued")
    threading.Thread(
        target=_run_queued_agent,
        args=(server, server.config, run, task),
        daemon=True,
        name=f"jobsaver-queued-{action}-{run.id}",
    ).start()


def _run_queued_agent(
    server: ReviewServer, config: AppConfig, run: _Run, task: Mapping[str, Any]
) -> None:
    try:
        _run_agent(
            config, run, task.get("row"), str(task.get("posting") or ""),
            str(task.get("action") or ""), str(task.get("status") or ""),
            str(task.get("applied_date") or ""), list(task.get("similar_ids") or []),
            bool(task.get("gen_email_letter", True)),
            bool(task.get("gen_pdf_letter", True)),
            bool(task.get("gen_cv", True)),
        )
    finally:
        with server.runs_lock:
            queue_type = run.queue_type or ("tailor" if run.action in {"tailor", "letter"} else "note")
            if queue_type == "tailor":
                if server.active_tailor_run == run.id:
                    server.active_tailor_run = None
            else:
                if server.active_note_run == run.id:
                    server.active_note_run = None
            next_task = _promote_queue_locked(server, queue_type)
        if next_task is not None:
            _start_queued_agent(server, *next_task)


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

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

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
            elif method == "GET" and path == "/in-person":
                self._in_person(params, token)
            elif method == "GET" and path == "/ready-to-apply":
                self._ready_to_apply(params, token)
            elif method == "GET" and path == "/runs":
                self._runs(params, token)
            elif method == "GET" and path == "/tailor-models":
                self._tailor_models(params, token)
            elif method == "POST" and path == "/tailor-models/action":
                self._tailor_models_action(form, token)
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
            elif method == "POST" and path == "/cleanup/overdue":
                self._cleanup_overdue(form, token)
            elif method == "POST" and path.startswith("/analysis/item/") and path.endswith("/action"):
                self._analysis_item_action(path, form, token)
            elif method == "POST" and path == "/analysis/promote-by-link/action":
                self._promote_scan_audit_by_link(form, token)
            elif method == "POST" and path.startswith("/job/") and path.endswith("/open-artifact"):
                self._open_saved_artifact(path, form, token)
            elif method == "POST" and path.startswith("/job/") and path.endswith("/clean-artifacts"):
                self._clean_job_artifacts(path, form, token)
            elif method == "POST" and path.startswith("/job/") and path.endswith("/move-to-desktop"):
                self._move_job_artifacts_to_desktop(path, form, token)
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
            elif method == "POST" and path == "/open-by-link":
                self._open_by_link(form, token)
            elif method == "GET" and path.startswith("/run/"):
                self._show_run(path, token)
            elif method == "POST" and path.startswith("/run/") and path.endswith("/open"):
                self._open_run_artifact(path, form, token)
            elif method == "POST" and path.startswith("/run/") and path.endswith("/cancel"):
                self._cancel_queued_run(path, token)
            elif method == "POST" and path.startswith("/run/") and path.endswith("/retry"):
                self._retry_run(path, form, token)
            elif method == "POST" and path.startswith("/run/") and path.endswith("/tailor-choice"):
                self._choose_tailor(path, form, token)
            elif method == "POST" and path.startswith("/run/") and path.endswith("/move-to-desktop"):
                self._move_to_desktop(path, form, token)
            elif method == "POST" and path == "/clean-specific":
                self._clean_specific(form, token)
            elif method == "POST" and path == "/clean-artifact":
                self._clean_artifact(form, token)
            else:
                self._error_page(404, "No such page.", token)
        except ConnectionError:
            return
        except Exception as exc:  # noqa: BLE001 - never take the server down
            self._error_page(500, f"Something went wrong: {exc}", token)

    def _channels(self, rows: list[Any]) -> list[str]:
        return sorted({str(_value(row, "chat_title")) for row in rows if _value(row, "chat_title")})

    def _prepare_agent_run(
        self, run: _Run, row: Mapping[str, Any] | None, posting: str,
        action: str, status: str = "", applied_date: str = "",
        letter_structure: str = "", similar_ids: list[int] | None = None,
        gen_email_letter: bool = True, gen_pdf_letter: bool = True, gen_cv: bool = True,
        position: int = 1,
    ) -> None:
        # Tailor/letter runs use cloud models; note runs use local models.
        # They live in separate queues so a long tailoring job never blocks a
        # quick job-note run.
        if action in {"tailor", "letter"}:
            run.queue_type = "tailor"
        else:
            run.queue_type = "note"
        run.position = max(1, int(position or 1))
        run.task = {
            "row": dict(row) if row is not None else None,
            "posting": posting,
            "action": action,
            "status": status,
            "applied_date": applied_date,
            "letter_structure": letter_structure,
            "similar_ids": list(similar_ids or []),
            "gen_email_letter": gen_email_letter,
            "gen_pdf_letter": gen_pdf_letter,
            "gen_cv": gen_cv,
            "position": run.position,
            "queue_type": run.queue_type,
        }
        run.action = action
        run.posting = posting
        run.run_status = status
        run.applied_date = applied_date
        run.similar_ids = list(similar_ids or [])
        run.gen_email_letter = gen_email_letter
        run.gen_pdf_letter = gen_pdf_letter
        run.gen_cv = gen_cv

    def _queue_agent_run(
        self, run: _Run, row: Mapping[str, Any] | None, posting: str,
        action: str, status: str = "", applied_date: str = "",
        letter_structure: str = "", similar_ids: list[int] | None = None,
        gen_email_letter: bool = True, gen_pdf_letter: bool = True, gen_cv: bool = True,
        position: int = 1,
    ) -> None:
        self._prepare_agent_run(
            run, row, posting, action, status, applied_date, letter_structure,
            similar_ids, gen_email_letter, gen_pdf_letter, gen_cv, position,
        )
        with self.server.runs_lock:
            self.server.runs[run.id] = run
            if run.queue_type == "tailor":
                self.server.tailor_queue.append(run.id)
            else:
                self.server.note_queue.append(run.id)
            next_task = _promote_queue_locked(self.server, run.queue_type)
        if next_task is not None:
            _start_queued_agent(self.server, *next_task)

    def _cancel_queued_run(self, path: str, token: str) -> None:
        run_id = path[len("/run/") : -len("/cancel")]
        proc: Any = None
        with self.server.runs_lock:
            run = self.server.runs.get(run_id)
            if run is None:
                self._json(404, {"ok": False, "error": "That task is no longer available."})
                return
            if run.status in {"done", "failed", "cancelled"}:
                self._json(409, {"ok": False, "error": f"Task already {run.status}."})
                return
            run.cancelled = True
            run.status = "cancelled"
            # Remove from queue if it hasn't started yet.
            queue_type = run.queue_type or ("tailor" if run.action in {"tailor", "letter"} else "note")
            queue = self.server.tailor_queue if queue_type == "tailor" else self.server.note_queue
            if run_id in queue:
                queue.remove(run_id)
            # Keep a handle on the live process so we can terminate it.
            proc = run.process
            next_task = _promote_queue_locked(self.server, queue_type)
        # Terminate the live process outside the lock.
        if proc is not None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if next_task is not None:
            _start_queued_agent(self.server, *next_task)
        self._json(200, {"ok": True, "status": "cancelled", "run_id": run_id})

    def _retry_run(self, path: str, form: Mapping[str, str], token: str) -> None:
        """Re-launch a finished (failed or done) run with the same parameters."""
        run_id = path[len("/run/") : -len("/retry")]
        with self.server.runs_lock:
            run = self.server.runs.get(run_id)
        if run is None:
            self._json(404, {"ok": False, "error": "That run is not in this session."})
            return
        if not run.action:
            self._json(400, {"ok": False, "error": "This run cannot be retried (no action recorded)."})
            return

        # Re-create the row mapping from the stored task if we have a row_id.
        row = None
        if run.row_id is not None:
            row = self._row(str(run.row_id))

        self._launch(
            row,
            run.posting,
            run.action,
            token,
            run.view,
            query=run.query,
            channel=run.channel,
            deadline=run.deadline,
            include_tailored=run.include_tailored,
            status=run.run_status,
            applied_date=run.applied_date,
            letter_structure=str((run.task or {}).get("letter_structure") or ""),
            similar_ids=run.similar_ids,
            gen_email_letter=bool(run.gen_email_letter),
            gen_pdf_letter=bool(run.gen_pdf_letter),
            gen_cv=bool(run.gen_cv),
            position=_run_position(run),
        )
        self._json(200, {"ok": True, "status": "queued", "run_id": run_id, "action": run.action})

    def _choose_tailor(self, path: str, form: Mapping[str, str], token: str) -> None:
        """Handle replace / numbered / cancel for a tailoring confirmation."""
        run_id = path[len("/run/") : -len("/tailor-choice")]
        choice = form.get("choice", "")
        if choice not in {"replace", "numbered", "cancel"}:
            self._json(400, {"ok": False, "error": "Choose replace, numbered, or cancel."})
            return
        with self.server.runs_lock:
            run = self.server.runs.get(run_id)
            if run is None:
                self._json(404, {"ok": False, "error": "That task is no longer available."})
                return
            if run.status != "confirm":
                self._json(409, {"ok": False, "error": f"Task already {run.status}."})
                return
            if run.action not in {"tailor", "letter"} or not run.task:
                self._json(400, {"ok": False, "error": "This task cannot be confirmed."})
                return

        row = self._row(str(run.row_id)) if run.row_id is not None else None
        key = _run_state_key(run, row)
        entry = pipeline.entry_for(key) if key else {}
        existing = list(run.tailored_files or [])

        if choice == "cancel":
            if key:
                # Keep the existing tailored files and record them as this
                # job's tailored output so the review and Ready to apply agree.
                pipeline.record(
                    key,
                    artifacts=existing or list(entry.get("artifacts") or []),
                    tailored=True,
                    tailored_at=str(entry.get("tailored_at") or "") or pipeline.now_iso(),
                )
            with self.server.runs_lock:
                run.status = "done"
                run.ok = True
                run.summary = (
                    "Cancelled. Existing tailored files kept; job marked as tailored."
                )
                run.add(run.summary)
            msg = run.summary
            if run.return_view == "in_person":
                destination = _in_person_query(token)
            elif run.return_view == "ready_to_apply":
                destination = _ready_to_apply_query(token)
            elif run.row_id is not None:
                destination = _review_query(
                    token,
                    view=run.view,
                    query=run.query,
                    channel=run.channel,
                    deadline=run.deadline,
                    include_tailored=run.include_tailored,
                    row_id=int(run.row_id),
                )
            else:
                destination = _review_query(token)
            self._json(
                200,
                {
                    "ok": True,
                    "status": "done",
                    "run_id": run_id,
                    "msg": msg,
                    "redirect": destination + "&" + urlencode({"msg": msg}),
                },
            )
            return

        if choice == "replace":
            deleted = pipeline.delete_tailored_files(existing)
            if key:
                pipeline.record(
                    key, artifacts=[], tailored=False, tailored_at=""
                )
            with self.server.runs_lock:
                run.add(f"Replacing {len(deleted)} existing tailored file(s).")
        # numbered: keep the existing files; filing the new run will append a
        # numeric suffix because the base names are already taken.
        with self.server.runs_lock:
            run.kind = run.action
            run.status = "queued"
            run.queue_type = "tailor"
            self.server.tailor_queue.append(run.id)
            next_task = _promote_queue_locked(self.server, "tailor")
        if next_task is not None:
            _start_queued_agent(self.server, *next_task)
        self._json(
            200,
            {
                "ok": True,
                "status": "queued",
                "run_id": run_id,
                "redirect": f"/run/{quote(run_id)}?t={quote(token)}",
            },
        )

    def _move_to_desktop(self, path: str, form: Mapping[str, str], token: str) -> None:
        """Copy the CV PDF and cover-letter PDF from a finished run to Desktop/tailored."""
        run_id = path[len("/run/") : -len("/move-to-desktop")]
        with self.server.runs_lock:
            run = self.server.runs.get(run_id)
        if run is None or run.status in {"running", "queued"}:
            self._json(404, {"ok": False, "error": "That finished run is not available."})
            return
        changed = run.changed or []
        if not changed:
            self._json(400, {"ok": False, "error": "This run produced no files to copy."})
            return
        try:
            copied, target_dir = pipeline.move_to_desktop_tailored(changed)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"Could not copy to Desktop/tailored: {exc}"})
            return
        msg = (
            f"Copied {len(copied)} file(s) to {target_dir}: " + ", ".join(copied)
            if copied else "No CV or cover-letter PDF was found in this run's output."
        )
        self._json(200, {"ok": True, "msg": msg, "copied": copied, "target_dir": target_dir})

    def _clean_specific(self, form: Mapping[str, str], token: str) -> None:
        """Delete every file under CV/specific, CoverLetters/specific and pdf/specific."""
        deleted = pipeline.clean_specific_folders()
        msg = (
            f"Deleted {len(deleted)} file(s) from the specific folders."
            if deleted else "The specific folders were already empty."
        )
        self._json(200, {"ok": True, "msg": msg, "deleted": deleted})

    def _clean_artifact(self, form: Mapping[str, str], token: str) -> None:
        """Delete a single artifact file."""
        relative = form.get("path", "")
        if not relative:
            self._json(400, {"ok": False, "error": "No file path provided."})
            return
        ok = pipeline.clean_artifact(relative)
        msg = f"Deleted {_e(relative)}." if ok else f"Could not delete {_e(relative)}."
        self._json(200, {"ok": ok, "msg": msg, "path": relative})

    def _clean_job_artifacts(self, path: str, form: Mapping[str, str], token: str) -> None:
        """Delete only the tailored files recorded for this one job.

        ``/clean-specific`` wipes every tailored document in the vault; this is
        the per-job equivalent.  The job note and stored posting stay, because
        they belong to the application record rather than to the generated
        output folders.
        """
        row_id = path[len("/job/") : -len("/clean-artifacts")]
        row = self._row(row_id)
        if row is None:
            self._json(404, {"ok": False, "error": "That saved job is no longer available."})
            return
        key = pipeline.state_key(row)
        entry = pipeline.entry_for(key)
        deleted = pipeline.clean_artifacts_for_entry(entry)
        pipeline.record(key, artifacts=[])
        if form.get("return_view") == "in_person":
            destination = _in_person_query(token)
        else:
            view = form.get("view") if form.get("view") in {"archive", "trash", "focus", "similar", "other", "skills"} else "active"
            destination = _review_query(
                token,
                view=view,
                query=form.get("q", ""),
                channel=form.get("channel", ""),
                deadline=form.get("filter_deadline", ""),
                include_tailored=form.get("filter_include_tailored") == "1",
                row_id=int(row["id"]),
            )
        msg = (
            f"Deleted {len(deleted)} tailored file(s) for this job."
            if deleted else "No tailored files were left for this job."
        )
        self._json(
            200,
            {
                "ok": True,
                "msg": msg,
                "deleted": deleted,
                "redirect": destination + "&" + urlencode({"msg": msg}),
            },
        )

    def _move_job_artifacts_to_desktop(self, path: str, form: Mapping[str, str], token: str) -> None:
        """Copy this job's CV PDF and cover-letter PDF to Desktop/tailored.

        Only those two PDFs are copied, into the ``tailored`` folder on the
        Desktop and renamed to ``cv_dawit_berhan.pdf`` / ``cover_letter_dawit_berhan.pdf``.
        The generated originals stay in the vault (use Clean to remove them).
        """
        row_id = path[len("/job/") : -len("/move-to-desktop")]
        row = self._row(row_id)
        if row is None:
            self._json(404, {"ok": False, "error": "That saved job is no longer available."})
            return
        entry = pipeline.entry_for(pipeline.state_key(row))
        artifacts = _existing_artifacts(entry)
        if not artifacts:
            self._json(400, {"ok": False, "error": "This job has no generated files to copy."})
            return
        try:
            copied, target_dir = pipeline.copy_job_pdfs_to_desktop(artifacts)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"Could not copy to Desktop/tailored: {exc}"})
            return
        names = ", ".join(Path(item).name for item in copied)
        msg = f"Copied to Desktop/tailored: {names}." if copied else "No CV or cover-letter PDF was found for this job."
        self._json(200, {"ok": True, "msg": msg, "copied": copied, "target_dir": target_dir})

    def _cleanup_overdue(self, form: Mapping[str, str], token: str) -> None:
        deadline_before = (form.get("deadline_before") or "").strip()
        try:
            cutoff = date.fromisoformat(deadline_before).isoformat() if deadline_before else ""
        except ValueError:
            self._error_page(400, "Choose a valid date.", token)
            return
        if not cutoff:
            self._error_page(400, "Choose a date before which to trash overdue jobs.", token)
            return
        with self._store() as store:
            moved = store.trash_overdue(cutoff)
        message = (
            f"Moved {moved} overdue job{'s' if moved != 1 else ''} to Trash "
            f"(deadline before {cutoff})."
        )
        destination = _review_query(token, view="active")
        self._json(200, {"ok": True, "msg": message, "redirect": destination + "&" + urlencode({"msg": message})})

    def _queue(
        self, view: str, query: str, channel: str, deadline: str = "",
        selected_id: str = "", include_tailored: bool = False,
        include_in_person: bool = False,
        page: int = 1, page_size: int = 500,
    ) -> tuple[list[Any], int, int, int, int]:
        with self._store() as store:
            active_rows = list(store.review_jobs(
                archived=False, include_in_person=include_in_person,
            ))
            if view == "trash":
                # Window the trash queue so very large trash folders don't
                # load every row at once.
                offset = (max(page, 1) - 1) * max(page_size, 1)
                rows = list(store.trash_jobs(limit=page_size, offset=offset))
            elif view == "focus":
                rows = list(store.focus_jobs())
            elif view == "archive":
                rows = list(store.review_jobs(archived=True))
            elif view == "other":
                rows = list(store.other_jobs(include_in_person=include_in_person))
            elif view == "skills":
                rows = list(store.skills_jobs())
            else:
                rows = active_rows
            total_saved = store.count_saved()
            total_archived = store.count_archived()
            total_trashed = store.count_trashed()
        if view in {"active", "similar"}:
            tailored_keys = None if include_tailored else _tailored_keys(rows)
            filtered = _filter_rows(
                rows, query=query, channel=channel, deadline=deadline,
                include_tailored=include_tailored, tailored_keys=tailored_keys,
            )
            groups = _similarity_groups(filtered)
            representatives: list[dict[str, Any]] = []
            duplicates: list[dict[str, Any]] = []
            for group in groups:
                primary = next((item for item in group if not item.get("_similar_to_id")), group[0])
                group_ids = [_value(primary, "id")] + [
                    _value(item, "id") for item in group if item is not primary
                ]
                for item in group:
                    item["_similar_ids"] = group_ids
                    item["_similar_count"] = len(group_ids) - 1
                representatives.append(primary)
                duplicates.extend(item for item in group if item is not primary)
            rows = duplicates if view == "similar" else representatives
            similar_count = len(duplicates)
        elif view == "other":
            # Other opportunities behave like active jobs for tailoring,
            # in-person, online and open, but stay in their own list and are
            # never hidden by the tailored filter or grouped as similar.
            rows = _filter_rows(rows, query=query, channel=channel, deadline=deadline)
            active_filtered = _filter_rows(active_rows, query=query, channel=channel, deadline=deadline)
            similar_count = sum(len(group) - 1 for group in _similarity_groups(active_filtered))
        elif view == "skills":
            # Skills roadmap posts are kept for studying market skills and
            # planning a learning roadmap.  They stay in their own list and
            # are never hidden by the tailored filter or grouped as similar.
            rows = _filter_rows(rows, query=query, channel=channel, deadline=deadline)
            active_filtered = _filter_rows(active_rows, query=query, channel=channel, deadline=deadline)
            similar_count = sum(len(group) - 1 for group in _similarity_groups(active_filtered))
        else:
            filtered = _filter_rows(rows, query=query, channel=channel, deadline=deadline)
            groups = _similarity_groups(filtered)
            representatives = []
            for group in groups:
                primary = next((item for item in group if not item.get("_similar_to_id")), group[0])
                group_ids = [_value(primary, "id")] + [
                    _value(item, "id") for item in group if item is not primary
                ]
                selected = None
                for item in group:
                    item["_similar_ids"] = group_ids
                    item["_similar_count"] = len(group_ids) - 1
                    if str(_value(item, "id")) == str(selected_id):
                        selected = item
                representatives.append(selected or primary)
            rows = representatives
            active_filtered = _filter_rows(active_rows, query=query, channel=channel, deadline=deadline)
            similar_count = sum(len(group) - 1 for group in _similarity_groups(active_filtered))
        return rows, total_saved, total_archived, total_trashed, similar_count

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

    def _view_ids(
        self, view: str, query: str, channel: str, deadline: str = "",
        selected_id: str = "", include_tailored: bool = False,
    ) -> list[int]:
        """Ids in the given view/filter, in queue order."""
        rows, *_ = self._queue(
            view, query, channel, deadline, selected_id=selected_id,
            include_tailored=include_tailored,
        )
        return [int(_value(item, "id", 0)) for item in rows]

    @staticmethod
    def _neighbor_from_ids(
        current_id: int, before_ids: list[int], after_ids: list[int]
    ) -> Optional[int]:
        """Closest post from ``before_ids`` still present in ``after_ids``.

        Prefers the next post, then the previous one, so a card that leaves the
        view sends the reader forward instead of jumping back to the first row.
        """
        if not after_ids:
            return None
        try:
            position = before_ids.index(current_id)
        except ValueError:
            return after_ids[0]
        for offset in range(1, len(before_ids) + 1):
            for index in (position + offset, position - offset):
                if 0 <= index < len(before_ids) and before_ids[index] in after_ids:
                    return before_ids[index]
        return after_ids[0]

    def _stay_or_next(
        self,
        view: str,
        query: str,
        channel: str,
        deadline: str,
        current_id: int,
        before_ids: list[int],
        include_tailored: bool = False,
    ) -> Optional[int]:
        """Current post if it still matches the view, otherwise its neighbor."""
        after_ids = self._view_ids(
            view, query, channel, deadline, selected_id=str(current_id),
            include_tailored=include_tailored,
        )
        if current_id in after_ids:
            return current_id
        return self._neighbor_from_ids(current_id, before_ids, after_ids)

    def _review_page(
        self,
        token: str,
        *,
        view: str,
        query: str,
        channel: str,
        deadline: str,
        wanted_id: str,
        auto_open: bool,
        message: str = "",
        undo_id: str = "",
        paused: bool = False,
        include_tailored: bool = False,
        include_in_person: bool = False,
        page: int = 1,
        page_size: int = 500,
        apply_error: str = "",
    ) -> None:
        rows, total_saved, total_archived, total_trashed, similar_count = self._queue(
            view, query, channel, deadline, selected_id=wanted_id,
            include_tailored=include_tailored,
            include_in_person=include_in_person,
            page=page, page_size=page_size,
        )
        sidebar_view = "active" if view == "similar" else view
        sidebar_rows, *_ = self._queue(
            sidebar_view, query, channel, deadline,
            include_tailored=include_tailored,
            page=page, page_size=page_size,
        )
        today = datetime.now(self.server.config.scan.tz).date().isoformat()
        with self._store() as store:
            focus_count = store.count_focus()
            focus_due_count = store.count_focus_due(today)
            in_person_count = store.count_in_person()
            other_count = getattr(store, "count_other", lambda: 0)()
            skills_count = getattr(store, "count_skills", lambda: 0)()
            # Candidates for the ready-to-apply tab: active/other,
            # non-in-person jobs.
            candidate_rows = list(store.review_jobs(
                archived=False, include_other=True,
            ))
        # Count active (running / queued) agent runs so the header can show them.
        with self.server.runs_lock:
            active_runs_count = sum(
                1 for run in self.server.runs.values()
                if run.status in {"running", "queued"}
            )
        # The tab counts only jobs whose tailored artifacts still exist on disk.
        state = pipeline.load_state()
        ready_to_apply_count = sum(
            1 for item in candidate_rows if _row_has_ready_position(item, state=state)
        )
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
            posting = _posting_text(
                row, entry, self.server.last_postings.get((int(row["id"]), 1), "")
            )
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
            deadline=deadline,
            include_tailored=include_tailored,
            today=today,
            index=index,
            total=len(rows),
            upcoming=upcoming,
            previous_id=previous_id,
            jobs=sidebar_rows,
            entry=entry,
            posting=posting,
            telegram_text=telegram_text,
            telegram_text_status=telegram_text_status,
            telegram_text_url=telegram_text_url,
            auto_open=auto_open,
            channels=self._channels(sidebar_rows),
            total_saved=total_saved,
            total_archived=total_archived,
            total_trashed=total_trashed,
            focus_count=focus_count,
            focus_due_count=focus_due_count,
            similar_count=similar_count,
            in_person_count=in_person_count,
            ready_to_apply_count=ready_to_apply_count,
            other_count=other_count,
            skills_count=skills_count,
            active_runs_count=active_runs_count,
            page=page,
            page_size=page_size,
            total_pages=max(1, (total_trashed + max(page_size, 1) - 1) // max(page_size, 1)) if view == "trash" else 1,
            message=message,
            undo_id=undo_id,
            paused=paused,
            has_posting=bool(posting),
            has_apply_details=bool(
                row
                and (
                    str(_value(row, "apply_mode", "") or "") != "online"
                    or str(_value(row, "apply_note", "") or "")
                    or str(_value(row, "apply_email", "") or "")
                    or str(_value(row, "apply_link", "") or "")
                    or str(_value(row, "apply_phone", "") or "")
                )
            ),
            apply_message=_build_apply_message(row),
            apply_error=apply_error,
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
        view = params.get("view") if params.get("view") in {"archive", "trash", "focus", "similar", "other", "skills"} else "active"
        wanted_id = params.get("id", "")
        include_tailored = params.get("include_tailored") == "1"
        include_in_person = False
        if not include_tailored and wanted_id and view in {"active", "similar"}:
            # Opening a specific tailored job (e.g. "Open this job" after a
            # tailor run) must not skip it just because Active hides tailored
            # jobs by default.
            target = self._row(wanted_id)
            if target is not None:
                entry = pipeline.entry_for(pipeline.state_key(target))
                if _existing_artifacts(entry):
                    include_tailored = True
        # Opening a specific in-person job must not skip it just because
        # Active hides in-person jobs by default.
        if (
            not include_in_person
            and wanted_id
            and view in {"active", "other", "skills"}
        ):
            target = self._row(wanted_id)
            if target is not None and str(
                _value(target, "apply_mode", "") or ""
            ) == "in_person":
                include_in_person = True
        try:
            page = int(params.get("page", "1") or "1")
        except ValueError:
            page = 1
        try:
            page_size = int(params.get("page_size", "500") or "500")
        except ValueError:
            page_size = 500
        self._review_page(
            token,
            view=view,
            query=params.get("q", ""),
            channel=params.get("channel", ""),
            deadline=params.get("deadline", ""),
            wanted_id=wanted_id,
            auto_open=params.get("open") == "1",
            message=params.get("msg", ""),
            undo_id=params.get("undo", "") if _parse_undo_ids(params.get("undo", "")) else "",
            paused=params.get("done") == "1",
            include_tailored=include_tailored,
            include_in_person=include_in_person,
            page=page,
            page_size=page_size,
            apply_error=params.get("apply_error", ""),
        )

    def _in_person(self, params: Mapping[str, str], token: str) -> None:
        today = datetime.now(self.server.config.scan.tz).date().isoformat()
        with self._store() as store:
            rows = list(store.in_person_jobs())
            total_saved = store.count_saved()
            total_archived = store.count_archived()
            total_trashed = store.count_trashed()
            focus_count = store.count_focus()
            focus_due_count = store.count_focus_due(today)
            in_person_count = store.count_in_person()
            other_count = getattr(store, "count_other", lambda: 0)()
            skills_count = getattr(store, "count_skills", lambda: 0)()
        with self.server.runs_lock:
            active_runs_count = sum(
                1 for run in self.server.runs.values()
                if run.status in {"running", "queued"}
            )
        body = render_in_person(
            token=token,
            rows=rows,
            message=params.get("msg", ""),
            total_saved=total_saved,
            total_archived=total_archived,
            total_trashed=total_trashed,
            focus_count=focus_count,
            focus_due_count=focus_due_count,
            in_person_count=in_person_count,
            other_count=other_count,
            skills_count=skills_count,
            active_runs_count=active_runs_count,
        )
        self._send(200, body)

    def _ready_to_apply(self, params: Mapping[str, str], token: str) -> None:
        today = datetime.now(self.server.config.scan.tz).date().isoformat()
        with self._store() as store:
            rows = list(store.ready_to_apply_jobs())
            # Keep only jobs whose tailored artifacts still exist on disk.
            rows = [row for row in rows if _existing_artifacts(pipeline.entry_for(pipeline.state_key(row)))]
            total_saved = store.count_saved()
            total_archived = store.count_archived()
            total_trashed = store.count_trashed()
            focus_count = store.count_focus()
            focus_due_count = store.count_focus_due(today)
            in_person_count = store.count_in_person()
            other_count = getattr(store, "count_other", lambda: 0)()
            skills_count = getattr(store, "count_skills", lambda: 0)()
            ready_to_apply_count = len(rows)
        with self.server.runs_lock:
            active_runs_count = sum(
                1 for run in self.server.runs.values()
                if run.status in {"running", "queued"}
            )
        body = render_ready_to_apply(
            token=token,
            rows=rows,
            message=params.get("msg", ""),
            total_saved=total_saved,
            total_archived=total_archived,
            total_trashed=total_trashed,
            focus_count=focus_count,
            focus_due_count=focus_due_count,
            in_person_count=in_person_count,
            other_count=other_count,
            skills_count=skills_count,
            ready_to_apply_count=ready_to_apply_count,
            active_runs_count=active_runs_count,
            apply_error=params.get("apply_error", ""),
        )
        self._send(200, body)

    def _runs(self, params: Mapping[str, str], token: str) -> None:
        """List all active (running / queued) agent runs so a reader who
        closed a run tab can reopen it or cancel it."""
        with self.server.runs_lock:
            active = [
                run for run in self.server.runs.values()
                if run.status in {"running", "queued"}
            ]
            active.sort(key=lambda r: r.started, reverse=True)

        body = render_runs(token=token, runs=active)
        self._send(200, body)

    def _tailor_models(
        self, params: Mapping[str, str], token: str, message: str = ""
    ) -> None:
        body = render_tailor_models(
            token=token,
            config=tailor_models.load(),
            status=tailor_models.status_payload(),
            message=message or params.get("msg", ""),
        )
        self._send(200, body)

    def _tailor_models_action(self, form: Mapping[str, str], token: str) -> None:
        action = form.get("action", "save")
        page = "/tailor-models?" + urlencode({"t": token})
        if action == "clear_status":
            tailor_models.clear_status()
            message = "Cleared the last routing status."
            self._json(200, {
                "ok": True,
                "msg": message,
                "redirect": page + "&" + urlencode({"msg": message}),
            })
            return
        if action not in {"save", "test"}:
            self._json(400, {"ok": False, "error": f"Unknown action {action!r}."})
            return

        current = tailor_models.load()
        keys_text = form.get("keys", "").strip()
        if form.get("clear_keys"):
            keys: list[Any] = []
        elif keys_text:
            keys = tailor_models.split_lines(keys_text)
        else:
            keys = list(current.get("keys") or [])
        config = {
            "enabled": bool(form.get("enabled")),
            "mode": form.get("mode", "auto"),
            "base_url": form.get("base_url", ""),
            "models": tailor_models.split_lines(form.get("models", "")),
            "keys": keys,
            "timeout": form.get("timeout", ""),
            "max_tokens": form.get("max_tokens", ""),
            "referer": current.get("referer", ""),
            "title": current.get("title", ""),
        }

        if action == "test":
            results = tailor_models.probe(config)
            ok_count = sum(1 for item in results if item.get("ok"))
            details = "; ".join(
                f"{item.get('label') or item.get('index')}: "
                + ("ok" if item.get("ok") else str(item.get("error") or item.get("status") or "failed")[:120])
                for item in results
            )
            message = f"{ok_count}/{len(results)} online key(s) answered. {details}"
            self._json(200, {"ok": True, "msg": message, "results": results})
            return

        try:
            path = tailor_models.save(config)
        except OSError as exc:
            self._json(500, {"ok": False, "error": f"Could not save {tailor_models.config_path()}: {exc}"})
            return
        tailor_models.clear_status()
        saved = tailor_models.load()
        message = (
            f"Saved {len(saved.get('keys') or [])} key(s) and "
            f"{len(saved.get('models') or [])} model(s) to {path.name}."
        )
        self._json(200, {
            "ok": True,
            "msg": message,
            "redirect": page + "&" + urlencode({"msg": message}),
        })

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
                item["_saved_rules_hidden"] = bool(saved["rules_hidden"]) if saved else False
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
        self._json(200, {"ok": True, "msg": f"Saved {len(rules)} rules and reevaluated {updated} posts.", "redirect": f"/analysis?{urlencode({'t': token, 'msg': f'Saved {len(rules)} rules and reevaluated {updated} posts with keyword fallback.'})}"})

    def _reevaluate_analysis(self, token: str) -> None:
        with self.server.analysis_lock:
            matcher = KeywordMatcher(self.server.config.filters)
            with self._store() as store:
                updated = store.reevaluate_scan_audit(matcher)
        self._json(200, {"ok": True, "msg": f"Reevaluated {updated} posts.", "redirect": f"/analysis?{urlencode({'t': token, 'msg': f'Reevaluated {updated} posts with keyword fallback rules.'})}"})

    def _save_score_threshold(self, form: Mapping[str, str], token: str) -> None:
        try:
            minimum_score = float(form.get("minimum_score", ""))
        except (TypeError, ValueError):
            self._json(400, {"ok": False, "error": "Choose a score from 0.00 to 1.00."})
            return
        if not 0.0 <= minimum_score <= 1.0:
            self._json(400, {"ok": False, "error": "Choose a score from 0.00 to 1.00."})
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
                self._json(400, {"ok": False, "error": f"Score cutoff was not saved: {exc}"})
                return
            self.server.config.ai_filter.minimum_score = minimum_score
            with self._store() as store:
                changed = store.apply_score_threshold(minimum_score)
        msg = (
            f"Cutoff set to {minimum_score:.2f}. Active review list refreshed: "
            f"{changed['active']} jobs ({changed['added']} newly added; "
            f"{changed['hidden']} below cutoff)."
        )
        self._json(200, {"ok": True, "msg": msg, "redirect": f"/?{urlencode({'t': token, 'msg': msg})}"})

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
                msg = "Post added to the active review list." if saved_id else "That post is already active or could not be added."
            elif action == "trash":
                audit = store.get_scan_audit(audit_id)
                saved = (
                    store.find_saved(int(audit["chat_id"]), int(audit["message_id"]))
                    if audit else None
                )
                changed = store.trash_scan_audit_post(audit_id)
                msg = "False positive moved to Trash; audit history was kept." if changed else "No active local job was changed."
                if changed:
                    undo_id = audit_id
                    if saved is not None:
                        _clean_job_generated_files(saved)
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
                self._json(400, {"ok": False, "error": "Unknown analysis action."})
                return
        params = {
            "t": token, "msg": msg,
            "decision": form.get("decision", ""),
            "q": form.get("q", ""),
            "page": form.get("page", "1") if form.get("page", "1").isdigit() else "1",
        }
        if undo_id:
            params["undo"] = str(undo_id)
        self._json(200, {"ok": True, "msg": msg, "redirect": f"/analysis?{urlencode(params)}"})

    def _promote_scan_audit_by_link(self, form: Mapping[str, str], token: str) -> None:
        """Look up an audited post by its Telegram link and add it to active review."""
        link = (form.get("link") or "").strip()
        if not link:
            self._json(400, {"ok": False, "error": "Paste a Telegram link first."})
            return
        with self._store() as store:
            audit = store.find_scan_audit_by_link(link)
            if audit is None:
                params = {
                    "t": token,
                    "msg": "No audited post found with that Telegram link.",
                    "decision": form.get("decision", ""),
                    "q": form.get("q", ""),
                    "page": form.get("page", "1") if form.get("page", "1").isdigit() else "1",
                }
                self._json(200, {"ok": False, "error": params["msg"], "redirect": f"/analysis?{urlencode(params)}"})
                return
            saved_id = store.promote_scan_audit(int(audit["id"]), self.server.config.filters.exclude_symbol)
            msg = "Post added to the active review list." if saved_id else "That post is already active or could not be added."
        params = {
            "t": token, "msg": msg,
            "decision": form.get("decision", ""),
            "q": form.get("q", ""),
            "page": form.get("page", "1") if form.get("page", "1").isdigit() else "1",
        }
        self._json(200, {"ok": True, "msg": msg, "redirect": f"/analysis?{urlencode(params)}"})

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
        self._json(200, {"ok": True, "status": "running", "run_id": run.id, "redirect": f"/run/{quote(run.id)}?t={quote(token)}"})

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
        requested_view = params.get("view", "")
        if requested_view in {"active", "archive", "trash", "focus", "similar", "other", "skills"}:
            view = requested_view
        else:
            view = (
                "trash" if _value(row, "deleted_at", None)
                else "archive" if _value(row, "archived_at", None)
                else "skills" if _value(row, "skills_at", None)
                else "other" if _value(row, "other_at", None)
                else "active"
            )
        include_tailored = params.get("include_tailored") == "1"
        include_in_person = False
        if not include_tailored and view in {"active", "similar"}:
            # A direct link to a tailored job must still open that job even
            # though Active hides tailored jobs by default.
            entry = pipeline.entry_for(pipeline.state_key(row))
            if _existing_artifacts(entry):
                include_tailored = True
        # A direct link to an in-person job must still open that job even
        # though Active hides in-person jobs by default.
        if view in {"active", "other", "skills"} and str(_value(row, "apply_mode", "") or "") == "in_person":
            include_in_person = True
        try:
            page = int(params.get("page", "1") or "1")
        except ValueError:
            page = 1
        try:
            page_size = int(params.get("page_size", "500") or "500")
        except ValueError:
            page_size = 500
        self._review_page(
            token,
            view=view,
            query=params.get("q", ""),
            channel=params.get("channel", ""),
            deadline=params.get("deadline", ""),
            wanted_id=str(_value(row, "id")),
            auto_open=params.get("open") == "1",
            message=params.get("msg", ""),
            include_tailored=include_tailored,
            include_in_person=include_in_person,
            page=page,
            page_size=page_size,
            apply_error=params.get("apply_error", ""),
        )

    # -------------------------------------------------------------- apply type

    def _classify_apply_method(self, posting: str) -> dict[str, str]:
        """Ask the local LLM to classify how this job should be applied.

        Returns a dict with keys: type, message, email, subject, link, phone,
        credentials, single_pdf.
        ``type`` is the single best type chosen by priority:
        email > link > telegram > button > others > in_person.
        ``message`` is a human-readable summary of everything identified
        (e.g. "Apply by email: hr@example.com · Application link: https://...").
        ``credentials``/``single_pdf`` are "1" or "0".
        Falls back to ``online`` with an empty message if the LLM is
        unreachable or returns garbage.
        """
        system = (
            "You classify how a job posting should be applied for. "
            "Return ONLY a JSON object with fields: types, message, email, subject, "
            "link, phone, credentials, single_pdf. "
            "Valid types (in priority order): email, link, telegram, button, others, in_person. "
            "types: a list of all applicable types found, sorted by the priority above. "
            "If the posting contains an email address for applications, always include \"email\" "
            "in types and extract the address. "
            "message: a short human-readable summary of what was identified "
            "(e.g. \"Apply by email: hr@example.com\", \"Application link: https://example.com/apply\", "
            "\"Telegram: +251 91 123 4567\", \"In person at the office\", \"Not applicable\"). "
            "email: the recipient email address if email applies, else empty string. "
            "subject: ONLY if the posting explicitly instructs an email subject line "
            "(e.g. 'use this subject: ...', 'email subject: ...'), copy that exact wording; "
            "otherwise return an empty string. Do not invent a subject. "
            "link: the application/form URL if link applies, else empty string. "
            "phone: the phone number if telegram applies, else empty string. "
            "credentials: true only if the posting asks for credential documents such as "
            "certificates, transcripts, degrees, or licenses; a CV or cover letter alone is "
            "not credentials. "
            "single_pdf: true if the posting asks for one combined/single PDF of the "
            "application documents, else false. "
            "Base your answer only on the posting text. Do not explain outside JSON."
        )
        user = (
            "Job posting text:\n"
            + posting[:12000]
            + '\n\nClassify as JSON: {"types": ["..."], "message": "...", "email": "...", '
            '"subject": "...", "link": "...", "phone": "...", "credentials": false, "single_pdf": false}'
        )
        result: dict[str, str] = {
            "type": "online",
            "message": "",
            "email": "",
            "subject": "",
            "link": "",
            "phone": "",
            "credentials": "0",
            "single_pdf": "0",
        }

        def as_bool_flag(value: Any) -> str:
            if isinstance(value, bool):
                return "1" if value else "0"
            return "1" if str(value or "").strip().lower() in {"true", "yes", "1"} else "0"

        priority = ["email", "link", "telegram", "button", "others", "in_person"]
        try:
            content = pipeline.local_chat_completion(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                max_tokens=400,
                timeout=60.0,
            )
            start = content.find("{")
            if start >= 0:
                extracted, _end = json.JSONDecoder().raw_decode(content[start:])
                types_list = extracted.get("types", []) or []
                if isinstance(types_list, str):
                    types_list = [t.strip() for t in types_list.split(",") if t.strip()]
                # Pick the highest-priority type that the model listed.
                chosen = "online"
                for p in priority:
                    if p in types_list:
                        chosen = p
                        break
                result["type"] = chosen
                result["message"] = str(extracted.get("message", "") or "").strip()
                result["email"] = str(extracted.get("email", "") or "").strip()
                result["subject"] = str(extracted.get("subject", "") or "").strip()
                result["link"] = str(extracted.get("link", "") or "").strip()
                result["phone"] = str(extracted.get("phone", "") or "").strip()
                result["credentials"] = as_bool_flag(extracted.get("credentials", False))
                result["single_pdf"] = as_bool_flag(extracted.get("single_pdf", False))
        except Exception:
            pass
        return result

    def _action(self, path: str, form: Mapping[str, str], token: str) -> None:
        row_id = path[len("/job/") : -len("/action")]
        row = self._row(row_id)
        if row is None:
            self._error_page(404, "That saved post no longer exists.", token)
            return
        view = form.get("view") if form.get("view") in {"archive", "trash", "focus", "similar", "other", "skills"} else "active"
        query = form.get("q", "")
        channel = form.get("channel", "")
        deadline = form.get("filter_deadline", "")
        include_tailored = form.get("filter_include_tailored") == "1"
        action = form.get("action", "")
        current_id = int(row["id"])
        if action in {"keep_separate", "group_similar"}:
            keep_separate = action == "keep_separate"
            with self._store() as store:
                store.set_similarity_exempt(
                    row["chat_id"], row["message_id"], keep_separate
                )
            destination = _review_query(
                token, view="active", query=query, channel=channel,
                deadline=deadline, include_tailored=include_tailored, row_id=current_id,
            )
            msg = (
                "This post will stay separate from similar groups."
                if keep_separate else "Automatic similar-post grouping is back on."
            )
            self._json(200, {"ok": True, "msg": msg, "redirect": destination + "&" + urlencode({"msg": msg})})
            return
        if action == "set_deadline":
            raw_deadline = form.get("deadline", "").strip()
            if raw_deadline:
                try:
                    raw_deadline = date.fromisoformat(raw_deadline).isoformat()
                except ValueError:
                    self._json(400, {"ok": False, "error": "Enter a valid deadline date."})
                    return
            rows, _saved, _archived, _trashed, _similar = self._queue(
                view, query, channel, deadline, selected_id=str(current_id),
                include_tailored=include_tailored,
            )
            before_ids = [int(_value(item, "id", 0)) for item in rows]
            selected_review_row = next(
                (item for item in rows if int(_value(item, "id", 0)) == current_id), row
            )
            group_ids = [
                int(item)
                for item in list(_value(selected_review_row, "_similar_ids", []) or [current_id])
            ]
            with self._store() as store:
                # Similar posts describe the same vacancy: keep their deadlines
                # in sync instead of only updating the visible representative.
                targets = store.saved_rows_by_ids(group_ids) or [row]
                updated = sum(
                    store.update_deadline(
                        item["chat_id"], item["message_id"], raw_deadline or None
                    )
                    for item in targets
                )
            message = (
                f"Deadline updated for {updated} similar posts."
                if len(targets) > 1
                else "Deadline updated."
            )
            target = self._stay_or_next(
                view, query, channel, deadline, current_id, before_ids,
                include_tailored=include_tailored,
            )
            destination = _review_query(
                token, view=view, query=query, channel=channel, deadline=deadline,
                include_tailored=include_tailored, row_id=target
            )
            self._json(200, {"ok": True, "msg": message, "redirect": destination + "&" + urlencode({"msg": message + " The review order is refreshed."})})
            return
        if action == "set_reminder":
            raw_reminder = form.get("remind_on", "").strip()
            if raw_reminder:
                try:
                    raw_reminder = date.fromisoformat(raw_reminder).isoformat()
                except ValueError:
                    self._json(400, {"ok": False, "error": "Enter a valid reminder date."})
                    return
            before_ids = self._view_ids(
                view, query, channel, deadline, selected_id=str(current_id),
                include_tailored=include_tailored,
            )
            with self._store() as store:
                store.set_focus_reminder(row["chat_id"], row["message_id"], raw_reminder or None)
            target = self._stay_or_next(
                view, query, channel, deadline, current_id, before_ids,
                include_tailored=include_tailored,
            )
            msg = "Reminder updated." if raw_reminder else "Reminder cleared."
            self._json(200, {"ok": True, "msg": msg, "redirect": _review_query(token, view=view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored, row_id=target) + "&" + urlencode({"msg": msg})})
            return
        if action == "toggle_focus":
            currently_focused = bool(row["focus_at"])
            before_ids = (
                self._view_ids(
                    view, query, channel, deadline, selected_id=str(current_id),
                    include_tailored=include_tailored,
                )
                if view == "focus" and currently_focused else []
            )
            with self._store() as store:
                store.set_focus(row["chat_id"], row["message_id"], not currently_focused)
            if view == "focus" and currently_focused:
                target = self._stay_or_next(
                    "focus", query, channel, deadline, current_id, before_ids,
                    include_tailored=include_tailored,
                )
                destination = _review_query(token, view="focus", query=query, channel=channel, deadline=deadline, include_tailored=include_tailored, row_id=target)
            else:
                destination = _review_query(token, view=view, query=query, channel=channel, deadline=deadline, include_tailored=include_tailored, row_id=current_id)
            msg = "Removed from Focus." if currently_focused else "Added to Focus."
            self._json(200, {"ok": True, "msg": msg, "redirect": destination + "&" + urlencode({"msg": msg})})
            return
        if action in {"mark_other", "unmark_other"}:
            mark = action == "mark_other"
            before_ids = self._view_ids(
                view, query, channel, deadline, selected_id=str(current_id),
                include_tailored=include_tailored,
            )
            with self._store() as store:
                store.set_other(row["chat_id"], row["message_id"], mark)
            msg = (
                "Moved to Other opportunities."
                if mark else "Moved back to Active."
            )
            return_view = form.get("return_view", "")
            if return_view == "in_person":
                destination = _in_person_query(token)
            elif return_view == "ready_to_apply":
                destination = _ready_to_apply_query(token)
            else:
                # The post leaves the current list (Active or Other), so move
                # to its neighbour instead of falling back to the first card.
                target = self._stay_or_next(
                    view, query, channel, deadline, current_id, before_ids,
                    include_tailored=include_tailored,
                )
                destination = _review_query(
                    token, view=view, query=query, channel=channel,
                    deadline=deadline, include_tailored=include_tailored,
                    row_id=target,
                )
            self._json(200, {"ok": True, "msg": msg, "redirect": destination + "&" + urlencode({"msg": msg})})
            return
        if action in {"mark_skills", "unmark_skills"}:
            mark = action == "mark_skills"
            before_ids = self._view_ids(
                view, query, channel, deadline, selected_id=str(current_id),
                include_tailored=include_tailored,
            )
            with self._store() as store:
                store.set_skills(row["chat_id"], row["message_id"], mark)
            msg = (
                "Saved for skills roadmap."
                if mark else "Removed from skills roadmap."
            )
            return_view = form.get("return_view", "")
            if return_view == "in_person":
                destination = _in_person_query(token)
            elif return_view == "ready_to_apply":
                destination = _ready_to_apply_query(token)
            else:
                # The post leaves the current list (Active, Other, or Skills),
                # so move to its neighbour instead of falling back to the first card.
                target = self._stay_or_next(
                    view, query, channel, deadline, current_id, before_ids,
                    include_tailored=include_tailored,
                )
                destination = _review_query(
                    token, view=view, query=query, channel=channel,
                    deadline=deadline, include_tailored=include_tailored,
                    row_id=target,
                )
            self._json(200, {"ok": True, "msg": msg, "redirect": destination + "&" + urlencode({"msg": msg})})
            return
        if action in {"set_in_person", "set_online"}:
            mode = "in_person" if action == "set_in_person" else "online"
            before_ids = self._view_ids(
                view, query, channel, deadline, selected_id=str(current_id),
                include_tailored=include_tailored,
            )
            with self._store() as store:
                # These are explicit single-mode choices: "in person only" or
                # "online only", so clear the dual-mode flag as well.  Clear
                # the flag before setting the mode, because clearing converts
                # an in-person-only row to online.
                store.set_in_person_flag(row["chat_id"], row["message_id"], False)
                store.set_apply_mode(row["chat_id"], row["message_id"], mode)
            msg = (
                "Marked as an in-person application."
                if mode == "in_person"
                else "Marked as an online application."
            )
            if form.get("return_view") == "in_person":
                destination = _in_person_query(token)
            elif form.get("return_view") == "ready_to_apply":
                destination = _ready_to_apply_query(token)
            else:
                # In-person jobs leave the active review, so go to the next
                # card instead of falling back to the first one.
                target = self._stay_or_next(
                    view, query, channel, deadline, current_id, before_ids
                )
                destination = _review_query(
                    token, view=view, query=query, channel=channel,
                    deadline=deadline, include_tailored=include_tailored, row_id=target,
                )
            self._json(200, {"ok": True, "msg": msg, "redirect": destination + "&" + urlencode({"msg": msg})})
            return
        if action == "also_in_person":
            # Keep the online application method and add the in-person
            # opportunity, so the job appears in both Ready to apply and
            # In person.
            with self._store() as store:
                store.set_in_person_flag(row["chat_id"], row["message_id"], True)
            msg = "Also marked as an in-person application."
            if form.get("return_view") == "ready_to_apply":
                destination = _ready_to_apply_query(token)
            else:
                destination = _review_query(
                    token, view=view, query=query, channel=channel,
                    deadline=deadline, include_tailored=include_tailored,
                    row_id=current_id,
                )
            self._json(200, {"ok": True, "msg": msg, "redirect": destination + "&" + urlencode({"msg": msg})})
            return
        if action == "clear_in_person":
            with self._store() as store:
                store.set_in_person_flag(row["chat_id"], row["message_id"], False)
            msg = "Removed from the in-person list."
            if form.get("return_view") == "in_person":
                destination = _in_person_query(token)
            elif form.get("return_view") == "ready_to_apply":
                destination = _ready_to_apply_query(token)
            else:
                destination = _review_query(
                    token, view=view, query=query, channel=channel,
                    deadline=deadline, include_tailored=include_tailored,
                    row_id=current_id,
                )
            self._json(200, {"ok": True, "msg": msg, "redirect": destination + "&" + urlencode({"msg": msg})})
            return
        if action == "in_person_applied":
            # Explicitly finish the in-person opportunity.  Only this action
            # removes a job from the In person window; marking the online
            # application applied (which archives the job) leaves it there.
            with self._store() as store:
                store.mark_in_person_applied(row["chat_id"], row["message_id"])
            msg = "Marked applied in person — removed from the in-person list and archived."
            destination = _in_person_query(token)
            self._json(200, {"ok": True, "msg": msg, "redirect": destination + "&" + urlencode({"msg": msg})})
            return
        if action == "add_position":
            position = _position_from_form(form)
            key = pipeline.state_key(row)
            _child_key, number = pipeline.add_position(key)
            destination = _review_query(
                token, view=view, query=query, channel=channel,
                deadline=deadline, include_tailored=include_tailored,
                row_id=current_id,
            )
            msg = f"Added position {number} to this post."
            self._json(
                200, {"ok": True, "msg": msg,
                      "redirect": destination + "&" + urlencode({"msg": msg})})
            return
        if action in {"archive_position", "restore_position"}:
            position = _position_from_form(form)
            item_key = _position_state_key(row, position)
            entry = pipeline.entry_for(item_key)
            now = pipeline.now_iso()
            if action == "archive_position":
                pipeline.record(item_key, archived=True, archived_at=now)
                msg = f"Position {position} archived."
            else:
                pipeline.record(item_key, archived=False, archived_at="")
                msg = f"Position {position} restored."
            if form.get("return_view") == "in_person":
                destination = _in_person_query(token)
            elif form.get("return_view") == "ready_to_apply":
                destination = _ready_to_apply_query(token)
            else:
                destination = _review_query(
                    token, view=view, query=query, channel=channel,
                    deadline=deadline, include_tailored=include_tailored,
                    row_id=current_id,
                )
            self._json(200, {"ok": True, "msg": msg,
                             "redirect": destination + "&" + urlencode({"msg": msg})})
            return
        if action == "combine_print":
            # In-person page: prepare Desktop/tailored copies and combine
            # cover letter + CV (+ credentials) into one print-ready PDF named
            # with the job's role and organization.
            key = pipeline.state_key(row)
            entry = pipeline.entry_for(key)
            posting = _posting_text(
                row, entry, self.server.last_postings.get(int(row["id"]), "")
            ).strip()
            try:
                copied, target_dir = pipeline.copy_job_pdfs_to_desktop(
                    entry.get("artifacts") or []
                )
            except Exception:
                copied, target_dir = [], ""
            copied_by_name = {Path(p).name.casefold(): p for p in copied}
            cv_path = copied_by_name.get("cv_dawit_berhan.pdf", "")
            letter_path = copied_by_name.get("cover_letter_dawit_berhan.pdf", "")
            if not cv_path or not letter_path:
                self._json(400, {
                    "ok": False,
                    "error": "Not tailored yet — CV and cover letter PDFs were not found. Run Tailor for this job first.",
                })
                return
            credentials_path = _find_credentials_pdf(target_dir)
            ordered = [letter_path, cv_path]
            if credentials_path:
                ordered.append(credentials_path)
            role, organization = pipeline.application_identity(
                entry.get("artifacts") or [], posting
            )
            stem = (
                f"{pipeline._filename_part(role)} — "
                f"{pipeline._filename_part(organization)}"
            )
            out_path = Path(target_dir) / f"{stem}.pdf"
            if not _combine_pdfs(ordered, out_path):
                self._json(400, {
                    "ok": False,
                    "error": "Could not combine the PDFs — is pdfunite installed and on PATH?",
                })
                return
            note = "" if credentials_path else " Credentials PDF was not found, so it was left out."
            msg = f"Saved combined PDF: {out_path}{note}"
            self._json(200, {"ok": True, "msg": msg})
            return
        if action == "apply_identify":
            key = pipeline.state_key(row)
            entry = pipeline.entry_for(key)
            posting = _posting_text(
                row, entry, self.server.last_postings.get(int(row["id"]), "")
            ).strip()
            if not posting:
                error_msg = "Paste the full job posting first before identifying."
                if form.get("return_view") == "ready_to_apply":
                    self._json(200, {
                        "ok": True,
                        "msg": error_msg,
                        "redirect": _ready_to_apply_query(token) + "&" + urlencode({"apply_error": error_msg}),
                    })
                    return
                self._json(400, {"ok": False, "error": error_msg})
                return
            details = self._classify_apply_method(posting)
            before_ids = self._view_ids(
                view, query, channel, deadline, selected_id=str(current_id),
                include_tailored=include_tailored,
            )
            with self._store() as store:
                store.set_apply_details(
                    row["chat_id"], row["message_id"],
                    details["type"], details["message"],
                    details["email"], details["subject"],
                    details["link"], details["phone"],
                    details["credentials"] == "1",
                    details["single_pdf"] == "1",
                )
            type_labels = {
                "email": "by email",
                "link": "via application link",
                "button": "via Apply button (manual)",
                "telegram": "via Telegram",
                "others": "by other method",
                "in_person": "in person",
                "online": "online",
            }
            msg = f"Identified: {type_labels.get(details['type'], details['type'])}."
            if form.get("return_view") == "ready_to_apply":
                destination = _ready_to_apply_query(token)
            else:
                destination = _review_query(
                    token, view=view, query=query, channel=channel,
                    deadline=deadline, include_tailored=include_tailored,
                    row_id=current_id,
                )
            self._json(200, {
                "ok": True,
                "msg": msg,
                "apply_type": details["type"],
                "apply_message": details["message"],
                "apply_email": details["email"],
                "apply_subject": details["subject"],
                "apply_link": details["link"],
                "apply_phone": details["phone"],
                "apply_credentials": details["credentials"],
                "apply_single_pdf": details["single_pdf"],
                "redirect": destination,
            })
            return
        if action == "apply_this_job":
            apply_mode = str(_value(row, "apply_mode", "") or "online")
            apply_note = str(_value(row, "apply_note", "") or "")
            apply_email = str(_value(row, "apply_email", "") or "").strip()
            apply_subject = str(_value(row, "apply_subject", "") or "").strip()
            apply_link = str(_value(row, "apply_link", "") or "").strip()
            apply_phone = str(_value(row, "apply_phone", "") or "").strip()
            apply_credentials = bool(int(_value(row, "apply_credentials", 0) or 0))
            apply_single_pdf = bool(int(_value(row, "apply_single_pdf", 0) or 0))
            key = pipeline.state_key(row)
            entry = pipeline.entry_for(key)
            # The email body is the job's tailored Markdown cover letter.
            body = ""
            letter_rel = pipeline.application_cover_letter(entry)
            if letter_rel:
                candidate = Path(letter_rel)
                if not candidate.is_absolute():
                    candidate = pipeline.VAULT_ROOT / candidate
                try:
                    body = candidate.read_text(encoding="utf-8")
                except OSError:
                    body = ""
            # Prepare renamed copies in Desktop/tailored (cv_dawit_berhan.pdf,
            # cover_letter_dawit_berhan.pdf) from this job's tailored PDFs.
            # If the job has not been tailored, stop here.
            try:
                copied, target_dir = pipeline.copy_job_pdfs_to_desktop(
                    entry.get("artifacts") or []
                )
            except Exception:
                copied, target_dir = [], ""
            copied_by_name = {Path(p).name.casefold(): p for p in copied}
            cv_path = copied_by_name.get("cv_dawit_berhan.pdf", "")
            letter_path = copied_by_name.get("cover_letter_dawit_berhan.pdf", "")
            if not cv_path or not letter_path:
                self._json(400, {
                    "ok": False,
                    "error": "Not tailored yet — CV and cover letter PDFs were not found. Run Tailor for this job first.",
                })
                return
            credentials_path = _find_credentials_pdf(target_dir)
            attachments: list[str] = [letter_path, cv_path]
            if apply_credentials and credentials_path:
                attachments.append(credentials_path)
            if apply_single_pdf:
                combined_path = Path(target_dir) / "dawit_berhan_application.pdf"
                ordered = [letter_path, cv_path]
                if apply_credentials and credentials_path:
                    ordered.append(credentials_path)
                # Order for the combined PDF: cover letter, CV, credentials.
                if _combine_pdfs(ordered, combined_path):
                    attachments = [str(combined_path)]
            if apply_mode == "email":
                if not apply_email:
                    self._json(400, {"ok": False, "error": "No recipient email was identified. Click Identify application first."})
                    return
                if not apply_subject:
                    title = str(entry.get("role") or entry.get("title") or "").strip()
                    org = str(entry.get("organization") or entry.get("org") or "").strip()
                    apply_subject = f"Application for {title or org or 'the advertised position'}"
                # Prepare a draft with attachments in Outlook when possible;
                # never send — the user reviews and clicks Send.
                if _open_outlook_draft(apply_email, apply_subject, body, attachments):
                    msg = (
                        f"Opened an Outlook draft to {apply_email} with subject "
                        f"\"{apply_subject}\""
                        + (" and attachments" if attachments else "")
                        + ". Review it and click Send."
                    )
                    self._json(200, {"ok": True, "msg": msg})
                    return
                mailto = (
                    "mailto:" + quote(apply_email)
                    + "?subject=" + quote(apply_subject)
                    + "&body=" + quote(body)
                )
                try:
                    webbrowser.open(mailto)
                except Exception:
                    pass
                msg = (
                    f"Opened an email draft to {apply_email} with subject "
                    f"\"{apply_subject}\". Review it and click Send."
                )
                if attachments:
                    msg += " Attach: " + ", ".join(Path(p).name for p in attachments) + "."
                if not body:
                    msg += " (No cover-letter body was found.)"
                self._json(200, {"ok": True, "msg": msg})
                return
            if apply_mode == "link":
                if not apply_link:
                    self._json(400, {"ok": False, "error": "No application link was identified."})
                    return
                try:
                    webbrowser.open(apply_link)
                except Exception:
                    pass
                self._json(200, {"ok": True, "msg": f"Opened application link: {apply_link}"})
                return
            if apply_mode == "telegram":
                # Put the cover-letter text on the clipboard so the user can
                # paste it straight into the Telegram chat.
                copied = False
                if body:
                    try:
                        import tkinter
                        root = tkinter.Tk()
                        root.withdraw()
                        root.clipboard_clear()
                        root.clipboard_append(body)
                        root.update()
                        root.destroy()
                        copied = True
                    except Exception:
                        copied = False
                try:
                    webbrowser.open("https://web.telegram.org/")
                except Exception:
                    pass
                target = apply_phone or "the contact"
                msg = (
                    f"Opened Telegram. Message {target} "
                    + ("— the cover letter text is on your clipboard." if copied else "— copy the cover letter text into the chat.")
                )
                self._json(200, {"ok": True, "msg": msg})
                return
            # For button / in_person / others / online: open the posting or
            # application link if we have one so the user can continue.
            manual_link = apply_link or str(_value(row, "link", "") or "").strip()
            if manual_link:
                try:
                    webbrowser.open(manual_link)
                except Exception:
                    pass
            opened = f" Opened: {manual_link}" if manual_link else ""
            if apply_mode == "button":
                self._json(200, {
                    "ok": True,
                    "msg": "This job uses an Apply button on a site/bot. JobSaver cannot click it for you — apply manually." + opened,
                })
                return
            if apply_mode == "in_person":
                self._json(200, {
                    "ok": True,
                    "msg": "This is an in-person application. JobSaver cannot apply for you — visit the employer to apply." + opened,
                })
                return
            # others / online / anything else
            extra = f" Note: {apply_note}" if apply_note else ""
            self._json(200, {
                "ok": True,
                "msg": "JobSaver cannot apply automatically for this job — do it manually." + extra + opened,
            })
            return
        if action == "undo_trash":
            # A single trash carries just this row id; "Trash all similar"
            # (d) sends the whole group in undo_ids so one undo brings all
            # of them back.
            undo_ids = _parse_undo_ids(form.get("undo_ids", "")) or [current_id]
            targets = []
            seen_ids: set[int] = set()
            for item_id in undo_ids:
                target = row if item_id == current_id else self._row(str(item_id))
                if target is None or item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                targets.append(target)
            restored_rows = []
            with self._store() as store:
                for target in targets:
                    if store.restore_deleted(target["chat_id"], target["message_id"]):
                        restored_rows.append(target)
            if not restored_rows:
                self._json(409, {"ok": False, "error": "This job is no longer in Trash."})
                return
            msg = (
                "Trash undone. Job restored."
                if len(restored_rows) == 1
                else f"Trash undone. {len(restored_rows)} posts restored."
            )
            first = restored_rows[0]
            restore_view = (
                "focus" if first["focus_at"] and not first["archived_at"]
                else "archive" if first["archived_at"]
                else "skills" if first["skills_at"]
                else "other" if first["other_at"]
                else "active"
            )
            self._json(200, {"ok": True, "msg": msg, "redirect": _review_query(token, view=restore_view, query=form.get("q", ""), channel=form.get("channel", ""), deadline=deadline, include_tailored=include_tailored, row_id=current_id) + "&" + urlencode({"msg": msg})})
            return
        rows, _saved, _archived, _trashed, _similar = self._queue(
            view, query, channel, deadline, selected_id=str(current_id),
            include_tailored=include_tailored,
        )
        before_ids = [int(_value(item, "id", 0)) for item in rows]
        following = _next_id(rows, current_id)
        selected_review_row = next(
            (item for item in rows if int(_value(item, "id", 0)) == current_id), row
        )
        group_ids = list(_value(selected_review_row, "_similar_ids", []) or [current_id])
        group_rows = [self._row(str(item_id)) for item_id in group_ids]
        group_rows = [item for item in group_rows if item is not None]
        open_next = action in {"next_open", "delete_open", "archive_open", "restore_open", "restore_trash_open"}
        message = ""
        undo_id = ""

        with self._store() as store:
            if action == "trash_similar":
                changed = 0
                cleaned = 0
                trashed_ids: list[int] = []
                for item in group_rows:
                    if store.delete_saved(item["chat_id"], item["message_id"]):
                        changed += 1
                        trashed_ids.append(int(item["id"]))
                        cleaned += len(_clean_job_generated_files(item))
                if trashed_ids:
                    # One undo must bring the whole group back.
                    undo_id = ",".join(str(item_id) for item_id in trashed_ids)
                message = f"Moved {changed} similar post(s) to Trash."
                if cleaned:
                    message += f" Removed {cleaned} generated file(s)."
            elif action == "archive_similar":
                changed = sum(
                    store.archive_saved(item["chat_id"], item["message_id"], archived=True)
                    for item in group_rows
                )
                message = f"Archived {changed} similar post(s)."
            elif action == "restore_similar":
                if view == "trash":
                    changed = sum(
                        store.restore_deleted(item["chat_id"], item["message_id"])
                        for item in group_rows
                    )
                    message = f"Restored {changed} similar post(s) from Trash."
                else:
                    changed = sum(
                        store.archive_saved(item["chat_id"], item["message_id"], archived=False)
                        for item in group_rows
                    )
                    message = f"Restored {changed} similar post(s) from Archive."
            elif action in {"archive", "archive_open"}:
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
                    cleaned = len(_clean_job_generated_files(row))
                    if cleaned:
                        message += f" Removed {cleaned} generated file(s)."
            elif action in {"restore_trash", "restore_trash_open"}:
                store.restore_deleted(row["chat_id"], row["message_id"])
                message = "Restored from Trash."
            elif action in {"next", "next_open"}:
                message = ""
            else:
                self._json(400, {"ok": False, "error": f"Unknown action {action!r}."})
                return

        # Removing a job from Ready to apply or In person should return to
        # that list, not to the Active review card of a neighbouring post.
        return_view = form.get("return_view", "")
        if return_view in {"ready_to_apply", "in_person"} and action in {
            "delete", "delete_open", "archive", "archive_open"
        }:
            list_url = (
                _ready_to_apply_query(token)
                if return_view == "ready_to_apply"
                else _in_person_query(token)
            )
            list_name = (
                "Ready to apply" if return_view == "ready_to_apply" else "the in-person list"
            )
            query_args = {"msg": message or f"Removed from {list_name}."}
            destination = list_url + "&" + urlencode(query_args)
            self._json(200, {"ok": True, "msg": message, "redirect": destination})
            return

        # A multi-post action can remove the next post as well (it was part of
        # the same similar group).  Resolve to whatever is still in the view so
        # the reader does not fall back to the first card.
        if action in {"trash_similar", "archive_similar", "restore_similar"}:
            after_ids = self._view_ids(
                view, query, channel, deadline, selected_id=str(current_id),
                include_tailored=include_tailored,
            )
            if following is None or following not in after_ids:
                following = self._neighbor_from_ids(current_id, before_ids, after_ids)

        # Build the destination URL for the client to navigate to.
        if following is None:
            query_args = {"msg": message or "End of the queue."}
            if undo_id:
                query_args["undo"] = undo_id
            destination = (
                _review_query(
                    token,
                    view=view,
                    query=query,
                    channel=channel,
                    deadline=deadline,
                    include_tailored=include_tailored,
                    done=True,
                )
                + "&"
                + urlencode(query_args)
            )
        else:
            query_args = {"msg": message} if message else {}
            if undo_id:
                query_args["undo"] = undo_id
            destination = (
                _review_query(
                    token,
                    view=view,
                    query=query,
                    channel=channel,
                    deadline=deadline,
                    include_tailored=include_tailored,
                    row_id=following,
                    open_next=open_next,
                )
                + (("&" + urlencode(query_args)) if query_args else "")
            )
        self._json(200, {"ok": True, "msg": message, "redirect": destination})

    def _start_run(self, path: str, form: Mapping[str, str], token: str) -> None:
        row_id = path[len("/job/") : -len("/run")]
        row = self._row(row_id)
        if row is None:
            self._error_page(404, "That saved post no longer exists.", token)
            return

        action = form.get("action", "")
        if action in {"check_existing", "check_tailored"}:
            key = pipeline.state_key(row)
            entry = pipeline.entry_for(key)
            posting = form.get("posting", "").strip() or _recorded_posting_text(entry)
            if not posting.strip() and not (
                action == "check_tailored" and (entry.get("artifacts") or [])
            ):
                self._error_page(
                    400,
                    "Paste the full job description into the shared text box before checking; the Telegram teaser alone may not be enough.",
                    token,
                )
                return
            run = _Run(
                "Read-only documented check"
                if action == "check_existing"
                else "Read-only tailored files check",
                row_id,
            )
            run.view = form.get("view", "active")
            run.query = form.get("q", "")
            run.channel = form.get("channel", "")
            run.deadline = form.get("filter_deadline", "")
            run.include_tailored = form.get("filter_include_tailored") == "1"
            with self.server.runs_lock:
                self.server.runs[run.id] = run
            target = (
                _run_existing_check if action == "check_existing" else _run_tailored_check
            )
            args = (run, posting) if action == "check_existing" else (run, row, posting)
            threading.Thread(
                target=target,
                args=args,
                daemon=True,
                name=(
                    "jobsaver-check-documented"
                    if action == "check_existing"
                    else "jobsaver-check-tailored"
                ),
            ).start()
            self._json(200, {"ok": True, "status": "queued", "run_id": run.id, "redirect": f"/run/{quote(run.id)}?t={quote(token)}"})
            return

        if action == "apply":
            # Placeholder: future automation will detect how to apply (email,
            # form link, Telegram, apply button) and act accordingly. For now
            # it does nothing but acknowledge the click.
            self._json(200, {"ok": True, "msg": "Apply automation not wired up yet — click does nothing for now."})
            return

        if action not in {"tailor", "letter", "note", "note_applied", "note_update"}:
            self._json(400, {"ok": False, "error": f"Unknown action {action!r}."})
            return

        posting = form.get("posting", "")
        letter_structure = form.get("letter_structure", "").strip()
        position = _position_from_form(form)
        # Store the pasted posting per position so each position's textarea
        # shows its own text when the page is reloaded.
        self.server.last_postings[(int(row["id"]), position)] = posting
        status = form.get("status", "researching")
        applied_date = form.get("applied_date", "").strip()
        if action == "note_applied":
            status = "applied"
            if not applied_date:
                applied_date = date.today().isoformat()
        if action in {"note", "note_applied", "note_update"}:
            allowed_statuses = pipeline.note_status_options()
            if status not in allowed_statuses:
                self._json(400, {"ok": False, "error": "Choose a job note status from the list."})
                return
            if status in SUBMITTED_STATUSES:
                if not applied_date:
                    self._json(400, {"ok": False, "error": "Choose the application date for this submitted status."})
                    return
                try:
                    if date.fromisoformat(applied_date).isoformat() != applied_date:
                        raise ValueError
                except ValueError:
                    self._json(400, {"ok": False, "error": "Enter a valid application date."})
                    return
            else:
                applied_date = ""

        gen_email_letter = form.get("gen_email_letter") == "on"
        gen_pdf_letter = form.get("gen_pdf_letter") == "on"
        gen_cv = form.get("gen_cv") == "on"
        if action == "letter":
            # The legacy "letter" action is cover-letter only by definition.
            gen_cv = False
        if action in {"tailor", "letter"} and not (
            gen_cv or gen_email_letter or gen_pdf_letter
        ):
            self._json(
                400,
                {
                    "ok": False,
                    "error": "Select at least one document to generate: Email cover letter, "
                    "PDF cover letter, or CV.",
                },
            )
            return

        if action in {"tailor", "letter"} and not form.get("tailor_choice"):
            # Before invoking the model, check for tailored files that already
            # exist for this position.  Position 1 uses the parent key; every
            # later position has its own key so one position's files never
            # block another position's tailoring.
            key = _position_state_key(row, position)
            entry = pipeline.entry_for(key)
            posting_text = posting.strip() or _recorded_posting_text(entry)
            existing, role, organization = pipeline.find_tailored_files(
                posting_text, entry.get("artifacts") or []
            )
            if existing:
                run = _Run("Confirm tailoring", row["id"])
                view = form.get("view", "active")
                run.view = view if view in {"archive", "focus", "similar", "other", "skills"} else "active"
                run.query = form.get("q", "")
                run.channel = form.get("channel", "")
                run.deadline = form.get("filter_deadline", "")
                run.include_tailored = form.get("filter_include_tailored") == "1"
                run.return_view = form.get("return_view", "")
                self._prepare_agent_run(
                    run,
                    row,
                    posting,
                    action,
                    status=status,
                    applied_date=applied_date,
                    letter_structure=letter_structure,
                    similar_ids=_parse_similar_ids(form.get("similar_ids", "")),
                    gen_email_letter=gen_email_letter,
                    gen_pdf_letter=gen_pdf_letter,
                    gen_cv=gen_cv,
                    position=position,
                )
                run.position = position
                run.status = "confirm"
                run.tailored_files = existing
                run.tailored_role = role
                run.tailored_organization = organization
                with self.server.runs_lock:
                    self.server.runs[run.id] = run
                self._json(
                    200,
                    {
                        "ok": True,
                        "status": "confirm",
                        "run_id": run.id,
                        "redirect": f"/run/{quote(run.id)}?t={quote(token)}",
                    },
                )
                return

        self._launch(
            row,
            posting,
            action,
            token,
            form.get("view", "active"),
            query=form.get("q", ""),
            channel=form.get("channel", ""),
            deadline=form.get("filter_deadline", ""),
            include_tailored=form.get("filter_include_tailored") == "1",
            status=status,
            applied_date=applied_date,
            letter_structure=letter_structure,
            similar_ids=_parse_similar_ids(form.get("similar_ids", "")),
            gen_email_letter=gen_email_letter,
            gen_pdf_letter=gen_pdf_letter,
            gen_cv=gen_cv,
            position=position,
        )

    def _start_paste(self, form: Mapping[str, str], token: str) -> None:
        action = form.get("action", "")
        if action not in {"tailor", "letter", "note", "note_applied", "note_update"}:
            self._json(400, {"ok": False, "error": f"Unknown action {action!r}."})
            return
        posting = form.get("posting", "")
        letter_structure = form.get("letter_structure", "").strip()
        if not posting.strip():
            self._json(400, {"ok": False, "error": "Paste a posting first."})
            return
        gen_email_letter = form.get("gen_email_letter") == "on"
        gen_pdf_letter = form.get("gen_pdf_letter") == "on"
        gen_cv = form.get("gen_cv") == "on"
        if action == "letter":
            gen_cv = False
        if action in {"tailor", "letter"} and not (
            gen_cv or gen_email_letter or gen_pdf_letter
        ):
            self._json(
                400,
                {
                    "ok": False,
                    "error": "Select at least one document to generate: Email cover letter, "
                    "PDF cover letter, or CV.",
                },
            )
            return
        # Same as CLI p: not tied to the current saved row. Keep id only so
        # "back to the review" returns to the post you were looking at.
        run = _Run(action, form.get("id") or None)
        run.view = form.get("view") if form.get("view") in {"archive", "focus", "similar", "other", "skills"} else "active"
        run.query = form.get("q", "")
        run.channel = form.get("channel", "")
        run.deadline = form.get("filter_deadline", "")
        run.include_tailored = form.get("filter_include_tailored") == "1"
        self._queue_agent_run(
            run, None, posting, action, letter_structure=letter_structure,
            gen_email_letter=gen_email_letter, gen_pdf_letter=gen_pdf_letter,
            gen_cv=gen_cv,
        )
        self._json(200, {"ok": True, "status": "queued", "run_id": run.id, "redirect": f"/run/{quote(run.id)}?t={quote(token)}"})

    def _start_fetch(self, token: str) -> None:
        with self.server.runs_lock:
            existing = self.server.runs.get(self.server.fetch_run_id or "")
            if existing is not None and existing.status == "running":
                self._json(200, {"ok": True, "status": "running", "run_id": existing.id, "redirect": f"/run/{quote(existing.id)}?t={quote(token)}"})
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
        self._json(200, {"ok": True, "status": "running", "run_id": run.id, "redirect": f"/run/{quote(run.id)}?t={quote(token)}"})

    def _open_by_link(self, form: Mapping[str, str], token: str) -> None:
        """Open a job by pasting its Telegram link.

        Looks the link up across all saved states (active, archived, trashed)
        and redirects to the job card in the tab where it currently lives.  If
        the post is not saved at all (ignored / unmatched), checks the scan
        audit and offers to promote it to active review.
        """
        link = (form.get("link") or "").strip()
        if not link:
            self._json(400, {"ok": False, "error": "Paste a Telegram link first."})
            return

        # 1. Look up the post among all saved jobs (active, archived, trashed).
        with self._store() as store:
            saved = store.find_saved_by_link(link)
            if saved is not None:
                chat_id = int(saved["chat_id"])
                message_id = int(saved["message_id"])
                row_id = int(saved["id"])
                # Determine which tab the job currently lives in.
                deleted_at = saved["deleted_at"]
                archived_at = saved["archived_at"]
                other_at = saved["other_at"] if "other_at" in saved.keys() else None
                skills_at = saved["skills_at"] if "skills_at" in saved.keys() else None
                if deleted_at:
                    view = "trash"
                elif archived_at:
                    view = "archive"
                elif skills_at:
                    view = "skills"
                elif other_at:
                    view = "other"
                else:
                    view = "active"
                msg = f"Opened post {chat_id}/{message_id} in the {view} tab."
                destination = _review_query(
                    token, view=view, row_id=row_id, open_next=True,
                ) + "&" + urlencode({"msg": msg})
                self._json(200, {"ok": True, "msg": msg, "redirect": destination})
                return

        # 2. Not saved: check the scan audit (ignored / unmatched / excluded posts).
        with self._store() as store:
            audit = store.find_scan_audit_by_link(link)
            if audit is None:
                self._json(
                    404,
                    {"ok": False, "error": "No saved or audited post found with that Telegram link."},
                )
                return
            # Promote it to active review so the user can open it there.
            saved_id = store.promote_scan_audit(
                int(audit["id"]), self.server.config.filters.exclude_symbol
            )
            if saved_id is None:
                self._json(
                    400,
                    {"ok": False, "error": "That post is already active or could not be added."},
                )
                return
            msg = (
                "Post was not saved; added it to the active review list and opened it."
            )
            destination = _review_query(
                token, view="active", row_id=saved_id, open_next=True,
            ) + "&" + urlencode({"msg": msg})
            self._json(200, {"ok": True, "msg": msg, "redirect": destination})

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
        deadline: str = "",
        include_tailored: bool = False,
        status: str = "",
        applied_date: str = "",
        letter_structure: str = "",
        similar_ids: list[int] | None = None,
        gen_email_letter: bool = True,
        gen_pdf_letter: bool = True,
        gen_cv: bool = True,
        position: int = 1,
    ) -> None:
        run = _Run(action, _value(row, "id") if row is not None else None)
        run.position = max(1, int(position or 1))
        run.view = view if view in {"archive", "focus", "similar", "other", "skills"} else "active"
        run.query = query
        run.channel = channel
        run.deadline = deadline
        run.include_tailored = include_tailored
        self._queue_agent_run(
            run, row, posting, action, status, applied_date, letter_structure,
            similar_ids, gen_email_letter, gen_pdf_letter, gen_cv, run.position,
        )
        self._json(200, {"ok": True, "status": "queued", "run_id": run.id, "redirect": f"/run/{quote(run.id)}?t={quote(token)}"})

    def _show_run(self, path: str, token: str) -> None:
        run_id = path[len("/run/") :]
        with self.server.runs_lock:
            run = self.server.runs.get(run_id)
        if run is None:
            self._error_page(404, "That run is not in this session.", token)
            return
        snapshot = run.snapshot()
        if str(run.kind or "") in {"tailor", "letter"}:
            payload = tailor_models.status_payload()
            snapshot["tailor_status"] = payload
            snapshot["tailor_summary"] = tailor_models.status_summary(payload)
            snapshot["tailor_class"] = tailor_models.status_class(payload)
            snapshot["tailor_activity"] = tailor_models.activity_summary(payload)
        accept = (self.headers.get("Accept") or "")
        if "application/json" in accept:
            self._json(200, snapshot)
            return
        self._send(
            200,
            render_run(
                snapshot, token=token, row_id=run.row_id, view=run.view,
                query=run.query, channel=run.channel,
                deadline=run.deadline,
                include_tailored=run.include_tailored,
            ),
        )

    def _open_run_artifact(self, path: str, form: Mapping[str, str], token: str) -> None:
        """Open a file from this completed run in Obsidian or its folder in Explorer."""
        run_id = path[len("/run/") : -len("/open")]
        with self.server.runs_lock:
            run = self.server.runs.get(run_id)
        if run is None or run.status in {"running", "queued"}:
            self._json(404, {"ok": False, "error": "That finished run is not available."})
            return

        relative = form.get("path", "")
        action = form.get("action", "")
        if not relative or relative not in run.changed or action not in {"file", "folder"}:
            self._json(400, {"ok": False, "error": "Choose a file produced by this run."})
            return

        target = self._resolve_artifact_path(relative, token)
        if target is None:
            return
        if not self._launch_artifact(target, action, token):
            return
        self._json(200, {"ok": True, "msg": "Opened file.", "redirect": f"/run/{quote(run_id)}?t={quote(token)}"})

    def _open_saved_artifact(self, path: str, form: Mapping[str, str], token: str) -> None:
        """Open a saved artifact listed in this job's Last run produced section."""
        row_id = path[len("/job/") : -len("/open-artifact")]
        row = self._row(row_id)
        if row is None:
            self._json(404, {"ok": False, "error": "That saved job is no longer available."})
            return
        entry = pipeline.entry_for(pipeline.state_key(row))
        relative = form.get("path", "")
        action = form.get("action", "")
        if not relative or relative not in (entry.get("artifacts") or []) or action not in {"file", "folder"}:
            self._json(400, {"ok": False, "error": "Choose a file listed under Last run produced."})
            return
        target = self._resolve_artifact_path(relative, token)
        if target is None:
            return
        if not self._launch_artifact(target, action, token):
            return
        view = form.get("view", "")
        if form.get("return_view") == "in_person":
            destination = _in_person_query(token)
        elif form.get("return_view") == "ready_to_apply":
            destination = _ready_to_apply_query(token)
        elif view in {"active", "archive", "trash", "focus", "similar", "other", "skills"}:
            destination = _review_query(
                token,
                view=view,
                query=form.get("q", ""),
                channel=form.get("channel", ""),
                deadline=form.get("filter_deadline", ""),
                include_tailored=form.get("filter_include_tailored") == "1",
                row_id=int(row["id"]),
            )
        else:
            destination = f"/job/{quote(row_id)}?t={quote(token)}"
        self._json(200, {"ok": True, "msg": "Opened file.", "redirect": destination})

    def _resolve_artifact_path(self, relative: str, token: str) -> Path | None:
        candidate = Path(relative).expanduser()
        if not candidate.is_absolute():
            candidate = pipeline.VAULT_ROOT / candidate
        try:
            target = candidate.resolve(strict=True)
        except OSError:
            self._error_page(404, "That file no longer exists.", token)
            return None
        vault_root = pipeline.VAULT_ROOT.resolve()
        if vault_root not in target.parents or not target.is_file():
            self._error_page(400, "That file is outside the vault or is not a file.", token)
            return None
        return target

    def _launch_artifact(self, target: Path, action: str, token: str) -> bool:
        if action == "folder":
            folder = str(target.parent)
            if hasattr(os, "startfile"):
                os.startfile(folder)
            elif not webbrowser.open(target.parent.as_uri(), new=1):
                self._error_page(500, "Could not open the containing folder.", token)
                return False
            return True
        if action == "file":
            suffix = target.suffix.casefold()
            if suffix == ".md":
                uri = "obsidian://open?path=" + quote(target.as_posix(), safe="/:") + "&paneType=tab"
                if not webbrowser.open(uri, new=1):
                    self._error_page(500, "Could not open the file in Obsidian.", token)
                    return
            elif suffix == ".tex":
                nvim = shutil.which("nvim")
                if not nvim:
                    self._error_page(500, "Neovim (nvim) was not found on PATH.", token)
                    return
                flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if os.name == "nt" else 0
                subprocess.Popen([nvim, "--", str(target)], creationflags=flags)
            elif suffix == ".pdf" and hasattr(os, "startfile"):
                os.startfile(str(target))
            else:
                if not webbrowser.open(target.as_uri(), new=1):
                    self._error_page(500, "Could not open the file with its default app.", token)
                    return False
            return True
        return False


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
