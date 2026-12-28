"""Tests for the review -> tailor -> job-note bridge (no Telegram, no model)."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from jobsaver import pipeline, web  # noqa: E402
from jobsaver.store import Store  # noqa: E402

POSTING = """Senior Backend Developer - Acme PLC

Requirements:
- Python, FastAPI and PostgreSQL
- 3 years of experience

Apply: jobs@acme.example
"""

ROWS = [
    {
        "id": 42,
        "chat_id": -1001,
        "chat_title": "Alpha Jobs",
        "message_id": 7,
        "match_score": 0.9,
        "deadline": "2026-11-20",
        "message_date": "2026-11-16T09:00:00+00:00",
        "link": "https://t.me/alpha/7",
    }
]


class TempWork(unittest.TestCase):
    """Point the bridge's inbox/state at a throw-away directory."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        patcher = patch.multiple(
            pipeline,
            INBOX_DIR=root / "inbox",
            WORK_DIR=root,
            STATE_FILE=root / "state.json",
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class PostingFileTests(TempWork):
    def test_slugify(self):
        self.assertEqual(
            pipeline.slugify("Senior Full-Stack Engineer — Acme, Inc.!"),
            "senior-full-stack-engineer-acme-inc",
        )
        self.assertEqual(pipeline.slugify("!!!"), "posting")

    def test_clean_posting_normalises_newlines_only(self):
        self.assertEqual(
            pipeline.clean_posting("  Title\r\n\r\nBody\r\n"),
            "  Title\n\nBody",
        )

    def test_write_posting_keeps_the_body_and_appends_provenance(self):
        path = pipeline.write_posting(
            POSTING,
            link="https://t.me/alpha/7",
            channel="Alpha Jobs",
            posted="2026-11-16T09:00:00+00:00",
        )
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("Senior Backend Developer - Acme PLC"))
        self.assertIn("Requirements:", text)
        self.assertIn("Posting: https://t.me/alpha/7", text)
        self.assertIn("Channel: Alpha Jobs", text)
        self.assertIn("Posted: 2026-11-16", text)
        self.assertNotIn("\r", text)

    def test_write_posting_never_overwrites_an_existing_file(self):
        first = pipeline.write_posting(POSTING)
        second = pipeline.write_posting(POSTING)
        self.assertNotEqual(first, second)
        self.assertTrue(first.is_file() and second.is_file())

    def test_write_posting_rejects_empty_text(self):
        with self.assertRaises(ValueError):
            pipeline.write_posting("   \n\n ")


class StateTests(TempWork):
    def test_record_merges_and_badges(self):
        key = pipeline.state_key({"chat_id": -1001, "message_id": 7})
        pipeline.record(key, tailored_at="2026-11-17T10:00:00")
        pipeline.record(key, note="Jobs & Internships/Acme.md", applied=True)

        entry = pipeline.entry_for(key)
        self.assertEqual(entry["tailored_at"], "2026-11-17T10:00:00")
        self.assertEqual(entry["note"], "Jobs & Internships/Acme.md")
        self.assertTrue(entry["applied"])
        self.assertIn("noted", pipeline.badge(entry))
        self.assertIn("applied", pipeline.badge(entry))

        stored = json.loads(Path(pipeline.STATE_FILE).read_text(encoding="utf-8"))
        self.assertIn(key, stored)

    def test_missing_state_is_empty(self):
        self.assertEqual(pipeline.load_state(), {})
        self.assertEqual(pipeline.badge({}), "")

    def test_looks_like_posting(self):
        self.assertTrue(main._looks_like_posting(POSTING))
        self.assertFalse(main._looks_like_posting("oo"))
        self.assertFalse(main._looks_like_posting("n"))


# --------------------------------------------------------------------------- #
# The review loop
# --------------------------------------------------------------------------- #
def make_saver():
    class FakeStore:
        def review_jobs(self, null_first=False, archived=False):
            return ROWS

        def delete_saved(self, chat_id, message_id):
            return True

        def archive_saved(self, chat_id, message_id, archived=True):
            return True

        def count_archived(self):
            return 0

        def get_saved(self, row_id):
            return ROWS[0] if row_id == 42 else None

        def close(self):
            return None

    class FakeClient:
        async def get_messages(self, entity, ids=None):
            return type("Message", (), {"text": POSTING, "message": POSTING})()

    class FakeSaver:
        def __init__(self, _config):
            self.store = FakeStore()
            self.client = FakeClient()

        async def connect(self):
            return True

        async def disconnect(self):
            return None

        async def resolve(self, _ref):
            return object()

    return FakeSaver


class ReviewPipelineTests(TempWork):
    def run_review(self, keys, note_outcome=None, existing=None):
        tailor = patch.object(
            pipeline, "tailor", return_value=pipeline.RunOutcome("agent_tailer", [], 0, 1.0, [])
        ).start()
        self.addCleanup(patch.stopall)
        note = patch.object(
            pipeline,
            "note",
            return_value=note_outcome
            or pipeline.RunOutcome("agent_jobnote", [], 0, 1.0, ["25 - Opportunities Pipeline/Jobs & Internships/Acme.md"]),
        ).start()
        find = patch.object(pipeline, "find_existing", return_value=existing).start()
        record = patch.object(pipeline, "record", return_value={}).start()
        write = patch.object(pipeline, "write_posting", return_value=Path("/tmp/posting.md")).start()
        patcher = (
            patch.object(pipeline, "state_key", return_value="key"),
            patch.object(pipeline, "entry_for", return_value={}),
            patch.object(pipeline, "badge", return_value=""),
            patch.object(main, "JobSaver", make_saver()),
            patch.object(main, "open_in_telegram", return_value=True),
            patch("builtins.input", side_effect=keys),
        )
        for item in patcher:
            item.start()
            self.addCleanup(item.stop)

        result = asyncio.run(main.cmd_review(object()))
        return result, {"tailor": tailor, "note": note, "record": record, "write": write, "find": find}

    def test_t_tailors_and_skips_the_note_when_asked(self):
        result, calls = self.run_review(["t", "Full pasted posting", "EOF", "", "s", "q"])

        self.assertEqual(result, 0)
        calls["tailor"].assert_called_once()
        self.assertFalse(calls["tailor"].call_args.kwargs.get("letter_only", False))
        calls["write"].assert_called_once()
        calls["note"].assert_not_called()

    def test_a_asks_about_tailoring_then_documents_as_applied(self):
        _result, calls = self.run_review(["a", "Full pasted posting", "EOF", "", "a", "q"])

        calls["tailor"].assert_called_once()
        calls["note"].assert_called_once()
        self.assertTrue(calls["note"].call_args.kwargs["applied"])

    def test_the_pasted_full_posting_wins_over_the_telegram_text(self):
        _result, calls = self.run_review(
            ["a", "Full posting from the link", "second line", "EOF", "n", "s", "q"]
        )

        body = calls["write"].call_args.args[0]
        self.assertIn("Full posting from the link", body)
        self.assertIn("second line", body)
        self.assertNotIn("Acme PLC", body)

    def test_an_empty_paste_falls_back_to_the_telegram_text(self):
        _result, calls = self.run_review(["a", "EOF", "n", "s", "q"])

        self.assertIn("Senior Backend Developer", calls["write"].call_args.args[0])

    def test_a_without_tailoring_documents_as_research(self):
        _result, calls = self.run_review(["a", "Full posted", "EOF", "n", "r", "q"])

        calls["tailor"].assert_not_called()
        calls["note"].assert_called_once()
        self.assertFalse(calls["note"].call_args.kwargs["applied"])

    def test_applied_without_a_fresh_letter_needs_confirmation(self):
        # a -> no tailor -> a -> decline copying the old letter -> research note
        _result, calls = self.run_review(["a", "Full posted", "EOF", "n", "a", "", "q"])

        calls["note"].assert_called_once()
        self.assertFalse(calls["note"].call_args.kwargs["applied"])

    def test_t_then_applied_runs_the_note_with_the_letter(self):
        result, calls = self.run_review(["t", "Full posted", "EOF", "", "a", "q"])

        self.assertEqual(result, 0)
        calls["note"].assert_called_once()
        self.assertTrue(calls["note"].call_args.kwargs["applied"])

    def test_l_runs_the_tailor_in_letter_only_mode(self):
        _result, calls = self.run_review(["l", "Full posted", "EOF", "", "s", "q"])

        calls["tailor"].assert_called_once()
        self.assertTrue(calls["tailor"].call_args.kwargs["letter_only"])

    def test_j_writes_the_note_without_tailoring(self):
        _result, calls = self.run_review(["j", "Full posted", "EOF", "r", "q"])

        calls["tailor"].assert_not_called()
        calls["note"].assert_called_once()
        self.assertFalse(calls["note"].call_args.kwargs["applied"])

    # -- existing-note detection (agent_jobnote --match) --------------------
    EXISTING = {
        "path": "25 - Opportunities Pipeline/Jobs & Internships/Senior Backend Developer — Acme PLC.md",
        "org": "Acme PLC",
        "role": "Senior Backend Developer",
        "status": "researching",
        "deadline": "2026-11-20",
        "score": 9,
    }

    def test_a_known_posting_is_checked_and_announced(self):
        _result, calls = self.run_review(
            ["j", "Full posted", "EOF", "n", "q"], existing=self.EXISTING
        )

        calls["find"].assert_called_once()
        calls["note"].assert_not_called()

    def test_a_on_a_known_posting_writes_nothing_and_records_the_match(self):
        _result, calls = self.run_review(
            ["j", "Full posted", "EOF", "a", "q"], existing=self.EXISTING
        )

        calls["note"].assert_not_called()
        dup_calls = [
            call for call in calls["record"].call_args_list if call.kwargs.get("duplicate")
        ]
        self.assertTrue(dup_calls)
        self.assertEqual(dup_calls[-1].kwargs["duplicate"], self.EXISTING["path"])

    def test_u_rewrites_the_existing_note(self):
        _result, calls = self.run_review(
            ["j", "Full posted", "EOF", "u", "q"], existing=self.EXISTING
        )

        calls["note"].assert_called_once()
        self.assertTrue(calls["note"].call_args.kwargs["update"])
        self.assertFalse(calls["note"].call_args.kwargs["applied"])

    def test_u_with_a_fresh_letter_marks_the_note_applied(self):
        _result, calls = self.run_review(
            ["t", "Full posted", "EOF", "", "u", "q"], existing=self.EXISTING
        )

        self.assertTrue(calls["note"].call_args.kwargs["update"])
        self.assertTrue(calls["note"].call_args.kwargs["applied"])

    def test_updating_an_applied_note_without_a_letter_needs_confirmation(self):
        applied = dict(self.EXISTING, status="applied")
        # u -> decline ("" is the default "no") -> nothing happens
        _result, calls = self.run_review(
            ["j", "Full posted", "EOF", "u", "", "q"], existing=applied
        )

        calls["note"].assert_not_called()

    def test_an_exists_verdict_is_recorded_even_without_a_precheck(self):
        exists = pipeline.RunOutcome("agent_jobnote", [], 0, 1.0, [])
        exists.output = ["EXISTS - 25 - Opportunities Pipeline/Jobs & Internships/Acme.md"]
        _result, calls = self.run_review(
            ["j", "Full posted", "EOF", "r", "q"], note_outcome=exists
        )

        dup_calls = [
            call for call in calls["record"].call_args_list if call.kwargs.get("duplicate")
        ]
        self.assertTrue(dup_calls)
        self.assertIn("Acme.md", dup_calls[-1].kwargs["duplicate"])

    def test_a_pasted_posting_at_the_prompt_starts_the_tailor(self):
        pasted = "Junior Software Developer at Example PLC, Addis Ababa. Apply to hr@example.com."
        _result, calls = self.run_review([pasted, "EOF", "", "s", "q"])

        calls["tailor"].assert_called_once()
        self.assertIn(pasted, str(calls["write"].call_args))

    def test_unknown_short_input_does_not_start_anything(self):
        _result, calls = self.run_review(["oo", "q"])

        calls["tailor"].assert_not_called()
        calls["note"].assert_not_called()

    def test_a_failed_tailor_stops_before_the_note(self):
        failed = pipeline.RunOutcome("agent_tailer", [], 2, 1.0, [])
        with patch.object(pipeline, "tailor", return_value=failed) as tailor:
            self.addCleanup(patch.stopall)
            note = patch.object(pipeline, "note").start()
            patch.object(pipeline, "record", return_value={}).start()
            patch.object(pipeline, "write_posting", return_value=Path("/tmp/posting.md")).start()
            patch.object(pipeline, "state_key", return_value="key").start()
            patch.object(pipeline, "entry_for", return_value={}).start()
            patch.object(pipeline, "badge", return_value="").start()
            patch.object(main, "JobSaver", make_saver()).start()
            patch.object(main, "open_in_telegram", return_value=True).start()
            patch("builtins.input", side_effect=["t", "Full posted", "EOF", "", "q"]).start()

            result = asyncio.run(main.cmd_review(object()))

        self.assertEqual(result, 0)
        tailor.assert_called_once()
        note.assert_not_called()


class AgentInvocationTests(TempWork):
    """The bridge must run each agent's own run.py, in that agent's folder."""

    def stub(self, body: str) -> Path:
        agent = Path(self._tmp.name) / "agent"
        agent.mkdir(exist_ok=True)
        (agent / "run.py").write_text(body, encoding="utf-8")
        return agent

    def test_tailor_passes_the_posting_and_runs_in_the_agent_folder(self):
        agent = self.stub("import sys\nprint('args', sys.argv[1:])\nraise SystemExit(3)\n")
        with patch.multiple(
            pipeline,
            TAILER_DIR=agent,
            python_executable=lambda: sys.executable,
        ):
            outcome = pipeline.tailor(Path("posting.md"), letter_only=True)

        self.assertEqual(outcome.exit_code, 3)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.command[1], "run.py")
        self.assertIn("--posting", outcome.command)
        self.assertEqual(outcome.command[-1], "--letter-only")

    def test_tailor_passes_granular_generation_flags(self):
        agent = self.stub("print('ok')\n")
        with patch.multiple(
            pipeline,
            TAILER_DIR=agent,
            python_executable=lambda: sys.executable,
        ):
            outcome = pipeline.tailor(
                Path("posting.md"),
                gen_cv=False,
                gen_email_letter=True,
                gen_pdf_letter=False,
                letter_structure="body_only",
            )
        self.assertIn("--no-gen-cv", outcome.command)
        self.assertNotIn("--no-gen-email-letter", outcome.command)
        self.assertIn("--no-gen-pdf-letter", outcome.command)
        self.assertIn("--letter-structure", outcome.command)
        self.assertIn("body_only", outcome.command)

    def test_note_passes_cover_letter_and_today(self):
        agent = self.stub("print('note')\n")
        with patch.multiple(
            pipeline,
            JOBNOTE_DIR=agent,
            python_executable=lambda: sys.executable,
        ):
            outcome = pipeline.note(Path("posting.md"), applied=True, today="2026-11-17")

        self.assertEqual(outcome.exit_code, 0)
        self.assertTrue(outcome.ok)
        self.assertIn("--cover-letter", outcome.command)
        self.assertEqual(outcome.command[-2:], ["--today", "2026-11-17"])

    def test_note_passes_update_when_asked(self):
        agent = self.stub("print('note')\n")
        with patch.multiple(
            pipeline,
            JOBNOTE_DIR=agent,
            python_executable=lambda: sys.executable,
        ):
            outcome = pipeline.note(Path("posting.md"), update=True)

        self.assertIn("--update", outcome.command)

    def test_note_passes_user_selected_status_and_date(self):
        agent = self.stub("print('note')\n")
        with patch.multiple(
            pipeline,
            JOBNOTE_DIR=agent,
            python_executable=lambda: sys.executable,
        ):
            outcome = pipeline.note(
                Path("posting.md"),
                update_if_exists=True,
                status="applied",
                applied_date="2026-11-20",
            )
        self.assertIn("--update-if-exists", outcome.command)
        self.assertIn("--status", outcome.command)
        self.assertIn("applied", outcome.command)
        self.assertEqual(outcome.command[-2:], ["--applied-date", "2026-11-20"])


class WebReviewRenderTests(unittest.TestCase):
    def test_review_has_status_date_and_explicit_cover_letter_choices(self):
        row = {
            "id": 42,
            "chat_id": -1001,
            "message_id": 7,
            "chat_title": "Alpha Jobs",
            "deadline": None,
            "message_date": None,
            "matched": "Acme",
            "link": "https://t.me/alpha/7",
        }
        page = web.render_review(
            row=row, token="test", view="active", query="", channel="",
            deadline="", today="2026-11-25",
            index=1, total=1, upcoming=[], previous_id=None, jobs=[row], entry={},
            posting="", telegram_text="", telegram_text_status="ready",
            telegram_text_url="", auto_open=False, channels=[], total_saved=1,
            total_archived=0, total_trashed=0,
        ).decode()
        self.assertIn('name="status"', page)
        self.assertIn('name="applied_date"', page)
        self.assertIn('value="applied">Applied', page)
        self.assertIn("Note only", page)
        self.assertIn("Mark applied + include cover letter", page)
        self.assertIn("Applied jobs move to Archive", page)
        self.assertIn('<form method="post" action="/job/42/action" class="danger-actions"', page)
        self.assertEqual(page.count("<textarea"), 1)

    def test_applied_note_moves_saved_job_from_active_to_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1001, chat_title="Alpha Jobs", message_id=7,
                    message_date="2026-11-16T09:00:00+00:00", matched=["Acme"],
                    mode="copy", link="https://t.me/alpha/7",
                )
                row = dict(store.find_saved(-1001, 7))

            outcome = pipeline.RunOutcome(
                "agent_jobnote", [], 0, 0.1,
                ["25 - Opportunities Pipeline/Jobs & Internships/Acme.md"],
            )
            with patch.object(pipeline, "note", return_value=outcome), patch.object(
                pipeline, "safe_print", lambda *args, **kwargs: None
            ), patch.object(pipeline, "WORK_DIR", Path(tmp) / "pipeline"), patch.object(
                pipeline, "STATE_FILE", Path(tmp) / "state.json"
            ), patch.object(pipeline, "INBOX_DIR", Path(tmp) / "inbox"):
                run = web._Run("note", row["id"])
                web._run_agent_locked(
                    SimpleNamespace(database=str(database)), run, row, POSTING,
                    "note", "applied", "2026-11-20",
                )

            with Store(database) as store:
                self.assertEqual(store.review_jobs(null_first=True), [])
                self.assertEqual(len(store.review_jobs(null_first=True, archived=True)), 1)
            self.assertEqual(run.status, "done")
            self.assertIn("moved to Archive", run.summary)

    def test_failed_applied_note_keeps_saved_job_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1001, chat_title="Alpha Jobs", message_id=7,
                    message_date="2026-11-16T09:00:00+00:00", matched=["Acme"],
                    mode="copy", link="https://t.me/alpha/7",
                )
                row = dict(store.find_saved(-1001, 7))

            outcome = pipeline.RunOutcome("agent_jobnote", [], 1, 0.1, [])
            outcome.output = ["Traceback (most recent call last):", "NameError: template"]
            with patch.object(pipeline, "note", return_value=outcome), patch.object(
                pipeline, "safe_print", lambda *args, **kwargs: None
            ), patch.object(pipeline, "WORK_DIR", Path(tmp) / "pipeline"), patch.object(
                pipeline, "STATE_FILE", Path(tmp) / "state.json"
            ), patch.object(pipeline, "INBOX_DIR", Path(tmp) / "inbox"):
                run = web._Run("note", row["id"])
                web._run_agent_locked(
                    SimpleNamespace(database=str(database)), run, row, POSTING,
                    "note", "applied", "2026-11-20",
                )

            with Store(database) as store:
                self.assertEqual(len(store.review_jobs(null_first=True)), 1)
                self.assertEqual(store.review_jobs(null_first=True, archived=True), [])
            self.assertEqual(run.status, "failed")
            self.assertEqual(run.ok, False)

    def _render_review_row(self, **overrides):
        row = {
            "id": 42, "chat_id": -1001, "message_id": 7,
            "chat_title": "Alpha Jobs", "deadline": None, "message_date": None,
            "matched": "Acme", "link": "https://t.me/alpha/7",
            "apply_mode": None, "_similar_ids": [42, 43],
        }
        row.update(overrides)
        return web.render_review(
            row=row, token="test", view="active", query="", channel="",
            deadline="", today="2026-11-25",
            index=1, total=1, upcoming=[], previous_id=None, jobs=[row], entry={},
            posting="", telegram_text="", telegram_text_status="ready",
            telegram_text_url="", auto_open=False, channels=[], total_saved=1,
            total_archived=0, total_trashed=0, similar_count=1, in_person_count=0,
        ).decode()

    def test_review_can_mark_in_person_and_exposes_the_group_ids(self):
        page = self._render_review_row()
        self.assertIn("Mark as in-person application", page)
        self.assertIn("In person (0)", page)
        self.assertIn("/in-person?t=test", page)
        self.assertIn('name="similar_ids" value="42,43"', page)
        self.assertIn('action="/clean-specific"', page)
        self.assertIn("Clean all specific folders", page)

    def test_d_trashes_all_similar_and_t_trashes_only_this_post(self):
        page = self._render_review_row()
        d_button = page.split('id="act-d"', 1)[1].split("</button>", 1)[0]
        self.assertIn('value="trash_similar"', d_button)
        self.assertIn("Trash all similar (2) (d)", page)
        t_button = page.split('id="act-t"', 1)[1].split("</button>", 1)[0]
        self.assertIn('value="delete"', t_button)
        self.assertIn("Trash this post only (t)", page)
        self.assertNotIn("act-trash-similar", page)
        self.assertIn('t: "act-t"', web.SCRIPT)
        self.assertNotIn("act-trash-similar", web.SCRIPT)

    def test_single_post_d_trashes_only_this_post_and_has_no_t_button(self):
        page = self._render_review_row(_similar_ids=[42])
        self.assertIn('id="act-d"', page)
        d_button = page.split('id="act-d"', 1)[1].split("</button>", 1)[0]
        self.assertIn('value="delete"', d_button)
        self.assertIn("Trash (d)", page)
        self.assertNotIn('id="act-t"', page)
        self.assertNotIn('value="trash_similar"', page)

    def test_deadline_editor_mentions_similar_posts(self):
        page = self._render_review_row()
        self.assertIn("Applies to all 2 similar posts.", page)

    def test_archive_all_similar_lives_in_job_status_group(self):
        page = self._render_review_row()
        status_group = page.split(">Job status</span>", 1)[1].split("</section>", 1)[0]
        self.assertIn("Archive all similar (2)", status_group)
        self.assertNotIn(">Similar posts</span>", page)

    def test_review_uses_three_column_layout_with_splitter_controls(self):
        page = self._render_review_row()
        self.assertIn('class="review-layout"', page)
        self.assertIn('class="review-left"', page)
        self.assertIn('class="review-middle"', page)
        self.assertIn('class="review-right"', page)
        self.assertEqual(page.count('class="review-splitter"'), 2)
        self.assertIn('<div class="review-tabs-fullwidth">', page)

    def test_tab_hover_expansion_is_overlay_and_does_not_reserve_margin(self):
        view_tabs_rule = web.CSS.split(".view-tabs {", 1)[1].split("}", 1)[0]
        self.assertNotIn("300px", view_tabs_rule)
        self.assertIn("flex-wrap: wrap", view_tabs_rule)
        self.assertIn(".view-tabs .btn:hover:not(.active-filter) .tab-text", web.CSS)
        self.assertIn("position: absolute", web.CSS)

    def test_review_tabs_and_buttons_use_inline_svg_icons(self):
        page = self._render_review_row()
        self.assertIn('<svg class="icon" viewBox="0 0 256 256"', page)
        self.assertIn('<span class="tab-icon"><svg class="icon"', page)
        self.assertIn('data-view="active"', page)
        for emoji in ("📋", "🗑", "🎯", "📦", "🚶", "✅", "🔍"):
            self.assertNotIn(emoji, page)
        self.assertNotIn("__CHECK_ICON__", web.SCRIPT)
        self.assertIn('<svg class="icon"', web.SCRIPT)

    def test_action_icon_map_uses_known_phosphor_icons(self):
        for name in web._ACTION_ICONS.values():
            self.assertIn('<svg class="icon"', web.icon(name))
        with self.assertRaises(KeyError):
            web.icon("not-a-real-icon")

    def test_splitter_script_persists_sizes_and_clamps_to_minimums(self):
        script = web.SCRIPT
        self.assertIn("pointerdown", script)
        self.assertIn("localStorage.getItem(storageKey)", script)
        self.assertIn("--col-left-min", script)
        self.assertNotIn("getComputedStyle(layout).gridTemplateColumns", script)

    def test_sidebar_sticky_offset_tracks_measured_header_height(self):
        self.assertIn("--header-h", web.CSS)
        self.assertIn("syncHeaderHeight", web.SCRIPT)
        self.assertIn("--header-h", web.SCRIPT)

    def test_sidebar_anchors_to_telegram_post_in_narrow_layout(self):
        css = web.CSS
        self.assertIn("grid-row: 1 / span 2", css)
        self.assertIn("grid-template-columns: minmax(0, 1fr) minmax(260px, 340px)", css)

    def test_review_offers_a_no_deadline_quick_filter(self):
        page = self._render_review_row()
        self.assertIn("No deadline", page)
        self.assertIn("deadline=unknown", page)

    def test_no_deadline_filter_is_active_and_clears_the_date_box(self):
        row = {
            "id": 42, "chat_id": -1001, "message_id": 7,
            "chat_title": "Alpha Jobs", "deadline": None, "message_date": None,
            "matched": "Acme", "link": "https://t.me/alpha/7",
            "apply_mode": None, "_similar_ids": [42],
        }
        page = web.render_review(
            row=row, token="test", view="active", query="", channel="",
            deadline=web.NO_DEADLINE, today="2026-11-25",
            index=1, total=1, upcoming=[], previous_id=None, jobs=[row], entry={},
            posting="", telegram_text="", telegram_text_status="ready",
            telegram_text_url="", auto_open=False, channels=[], total_saved=1,
            total_archived=0, total_trashed=0, similar_count=0, in_person_count=0,
        ).decode()
        self.assertIn('title="Show jobs whose deadline is unknown"', page)
        self.assertIn('id="deadline-filter" type="date" name="deadline" value=""', page)

    def test_review_shows_in_person_chip_and_toggle_when_marked(self):
        page = self._render_review_row(apply_mode="in_person")
        self.assertIn('<span class="chip warn">in person</span>', page)
        self.assertIn("Mark as online application", page)

    def test_job_page_can_clean_only_this_jobs_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "letter.pdf"
            doc.write_bytes(b"x")
            with patch.object(web, "_existing_artifacts", return_value=[str(doc)]):
                page = self._render_review_row()
        self.assertIn('action="/job/42/clean-artifacts"', page)
        self.assertIn("Clean this job's files", page)
        self.assertIn("Only this job", page)
        self.assertIn('action="/job/42/move-to-desktop"', page)
        self.assertIn("Copy CV + cover letter to Desktop/tailored", page)

    def test_render_in_person_lists_the_tailored_documents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / "cv.pdf"
            doc.write_bytes(b"%PDF-1.4")
            row = {
                "id": 9, "chat_id": -1, "message_id": 2, "chat_title": "Alpha",
                "deadline": "2026-12-01", "message_date": "2026-11-20T00:00:00+00:00",
                "link": "https://t.me/alpha/2", "apply_mode": "in_person",
                "matched": "Engineer", "archived_at": None,
            }
            with patch.object(pipeline, "VAULT_ROOT", root), patch.object(
                pipeline, "entry_for", return_value={"artifacts": [str(doc)]}
            ):
                page = web.render_in_person(
                    token="test", rows=[row], in_person_count=1, total_saved=1,
                ).decode()
        self.assertIn("In-person applications", page)
        self.assertIn("Tailored documents", page)
        self.assertIn(str(doc), page)
        self.assertIn('action="/job/9/clean-artifacts"', page)
        self.assertIn("Mark as online", page)
        # Multi-card lists must not claim the single-job keyboard shortcut:
        # "o" would otherwise open the first card's post.
        self.assertIn("Open in Telegram", page)
        self.assertNotIn("Open in Telegram (o)", page)
        self.assertNotIn('id="act-open"', page)
        self.assertIn('name="action" value="delete"', page)
        self.assertIn("Trash job (not applying)", page)
        self.assertIn('href="tg://resolve?domain=alpha&amp;post=2"', page)
        self.assertIn('href="/job/9?t=test"', page)
        self.assertIn("Job page", page)
        self.assertIn("Combine all for printing (PDF)", page)
        self.assertIn('name="action" value="combine_print"', page)

    def test_render_in_person_offers_explicit_applied_button(self):
        row = {
            "id": 9, "chat_id": -1, "message_id": 2, "chat_title": "Alpha",
            "deadline": "2026-12-01", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/2", "apply_mode": "email",
            "in_person": 1, "matched": "Engineer", "archived_at": "2026-12-01T00:00:00+00:00",
        }
        page = web.render_in_person(
            token="test", rows=[row], in_person_count=1, total_saved=1,
        ).decode()
        self.assertIn('name="action" value="in_person_applied"', page)
        self.assertIn("Mark applied (in person)", page)
        self.assertIn('name="action" value="clear_in_person"', page)
        self.assertIn("Remove from in-person list", page)
        self.assertIn("online applied", page)

    def test_render_ready_to_apply_offers_dual_in_person_controls(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": "email",
            "apply_email": "hr@example.com", "matched": "Engineer",
            "in_person": 1, "archived_at": None,
        }
        page = web.render_ready_to_apply(
            token="test", rows=[row], ready_to_apply_count=1, total_saved=1,
        ).decode()
        self.assertIn("Remove from in-person list", page)
        self.assertIn("in person", page)
        self.assertNotIn("Also list in person (keep online)", page)

    def test_review_dual_job_shows_in_person_chip_and_remove_control(self):
        page = self._render_review_row()
        self.assertIn("Also list in person (keep online)", page)
        page = self._render_review_row(apply_mode="email", in_person=1)
        self.assertIn('<span class="chip warn">in person</span>', page)
        self.assertIn("Remove from in-person list", page)
        self.assertNotIn("Mark as in-person application", page)

    def test_render_in_person_offers_paste_and_tailor(self):
        row = {
            "id": 9, "chat_id": -1, "message_id": 2, "chat_title": "Alpha",
            "deadline": "2026-12-01", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/2", "apply_mode": "in_person",
            "matched": "Engineer", "archived_at": None,
        }
        page = web.render_in_person(
            token="test", rows=[row], in_person_count=1, total_saved=1,
        ).decode()
        self.assertIn('action="/job/9/run"', page)
        self.assertIn('name="posting"', page)
        self.assertIn('name="position" value="1"', page)
        self.assertIn('id="posting-input-inp-1"', page)
        self.assertIn("Tailor selected", page)
        self.assertIn("Create/update job note (position 1)", page)
        self.assertIn("Not pasted", page)

    def test_render_ready_to_apply_lists_tailored_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / "cover_letter_Dawit_Berhan.md"
            doc.write_text("# Hiring Manager", encoding="utf-8")
            row = {
                "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
                "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
                "link": "https://t.me/alpha/3", "apply_mode": "email",
                "apply_email": "hr@example.com", "matched": "Engineer",
                "archived_at": None,
            }
            with patch.object(pipeline, "VAULT_ROOT", root), patch.object(
                pipeline, "entry_for", return_value={"artifacts": [str(doc)]}
            ):
                page = web.render_ready_to_apply(
                    token="test", rows=[row], ready_to_apply_count=1, total_saved=1,
                ).decode()
        self.assertIn("Ready to apply", page)
        self.assertIn("Tailored documents", page)
        self.assertIn(str(doc), page)
        self.assertIn("Open in Obsidian", page)
        self.assertIn("Apply this job", page)
        self.assertIn('name="action" value="apply_this_job"', page)
        self.assertIn("Mark as in-person application", page)
        self.assertIn("Open in Telegram", page)
        self.assertNotIn("Open in Telegram (o)", page)
        self.assertNotIn('id="act-open"', page)
        self.assertIn('href="tg://resolve?domain=alpha&amp;post=3"', page)
        self.assertIn("Job page", page)

    def test_render_ready_to_apply_has_identify_button(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": "email",
            "apply_email": "hr@example.com", "matched": "Engineer",
            "archived_at": None,
        }
        page = web.render_ready_to_apply(
            token="test", rows=[row], ready_to_apply_count=1, total_saved=1,
        ).decode()
        self.assertIn('action="/job/11/action"', page)
        self.assertIn('name="action" value="apply_identify"', page)
        self.assertIn('name="return_view" value="ready_to_apply"', page)
        self.assertIn("Identify application", page)

    def test_render_ready_to_apply_shows_identified_method(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": "email",
            "apply_email": "hr@example.com", "matched": "Engineer",
            "archived_at": None,
        }
        page = web.render_ready_to_apply(
            token="test", rows=[row], ready_to_apply_count=1, total_saved=1,
        ).decode()
        self.assertIn("hr@example.com", page)
        self.assertIn("Copy", page)

    def test_render_ready_to_apply_shows_apply_online(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": "online",
            "matched": "Engineer", "archived_at": None,
        }
        page = web.render_ready_to_apply(
            token="test", rows=[row], ready_to_apply_count=1, total_saved=1,
        ).decode()
        self.assertIn("Apply online", page)

    def test_render_ready_to_apply_shows_not_identified(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": None,
            "matched": "Engineer", "archived_at": None,
        }
        page = web.render_ready_to_apply(
            token="test", rows=[row], ready_to_apply_count=1, total_saved=1,
        ).decode()
        self.assertIn("Not identified", page)

    def test_render_ready_to_apply_shows_error(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": "email",
            "apply_email": "hr@example.com", "matched": "Engineer",
            "archived_at": None,
        }
        page = web.render_ready_to_apply(
            token="test", rows=[row], ready_to_apply_count=1, total_saved=1,
            apply_error="Paste the full job posting first before identifying.",
        ).decode()
        self.assertIn("Error: Paste the full job posting first before identifying.", page)

    def test_apply_details_html_not_identified(self):
        html = web._apply_details_html({})
        self.assertIn("Not identified", html)

    def test_apply_details_html_with_message(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "apply_mode": "email", "apply_email": "hr@example.com",
            "apply_subject": "Application", "apply_phone": "+251 91 123 4567",
            "matched": "Engineer",
        }
        html = web._apply_details_html(row)
        self.assertIn("hr@example.com", html)
        self.assertIn("Application</span>", html)
        self.assertIn("+251 91 123 4567", html)
        self.assertIn("Copy", html)
        self.assertNotIn("Not identified", html)

    def test_apply_details_html_with_error(self):
        html = web._apply_details_html({}, "Something went wrong")
        self.assertIn("Error: Something went wrong", html)
        self.assertNotIn("Not identified", html)

    def test_build_apply_message_online_with_link(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "apply_mode": "online", "apply_link": "https://example.com/apply",
            "matched": "Engineer",
        }
        msg = web._build_apply_message(row)
        self.assertIn("Apply via link: https://example.com/apply", msg)

    def test_build_apply_message_online_with_phone(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "apply_mode": "online", "apply_phone": "+251 91 123 4567",
            "matched": "Engineer",
        }
        msg = web._build_apply_message(row)
        self.assertIn("Apply via Telegram: +251 91 123 4567", msg)

    def test_build_apply_message_online_plain(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "apply_mode": "online", "matched": "Engineer",
        }
        msg = web._build_apply_message(row)
        self.assertIn("Apply online", msg)

    def test_render_ready_to_apply_has_mark_applied_button(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": "email",
            "apply_email": "hr@example.com", "matched": "Engineer",
            "archived_at": None,
        }
        page = web.render_ready_to_apply(
            token="test", rows=[row], ready_to_apply_count=1, total_saved=1,
        ).decode()
        self.assertIn('action="/job/11/run"', page)
        self.assertIn('name="action" value="note_applied"', page)
        self.assertIn('formtarget="_blank"', page)
        self.assertIn("Mark applied + cover letter", page)

    def test_render_ready_to_apply_has_trash_job_button(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": "email",
            "apply_email": "hr@example.com", "matched": "Engineer",
            "archived_at": None,
        }
        page = web.render_ready_to_apply(
            token="test", rows=[row], ready_to_apply_count=1, total_saved=1,
        ).decode()
        self.assertIn('name="action" value="delete"', page)
        self.assertIn("Trash job (not applying)", page)
        self.assertIn('name="return_view" value="ready_to_apply"', page)
        self.assertIn("Move this job to Trash?", page)

    def test_view_tabs_includes_ready_to_apply(self):
        tabs = web._view_tabs(
            token="tok", view="active", ready_to_apply_count=3,
        )
        self.assertIn("Ready to apply (3)", tabs)
        self.assertIn("/ready-to-apply?t=tok", tabs)

    def test_layout_has_ready_to_apply_link(self):
        page = web._layout("x", "<p>y</p>", token="test", ready_to_apply_count=2).decode()
        self.assertIn('action="/clean-specific"', page)
        self.assertIn("Clean all specific folders", page)

    def test_layout_has_clean_all_and_in_person_link_everywhere(self):
        page = web._layout("x", "<p>y</p>", token="test").decode()
        self.assertIn('action="/clean-specific"', page)
        self.assertIn("Clean all specific folders", page)

    def test_applied_note_archives_the_similar_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1001, chat_title="Alpha Jobs", message_id=7,
                    message_date="2026-11-16T09:00:00+00:00", matched=["Acme"],
                    mode="copy", link="https://t.me/alpha/7",
                )
                store.record_saved(
                    chat_id=-1001, chat_title="Alpha Jobs", message_id=8,
                    message_date="2026-11-16T09:00:00+00:00", matched=["Acme"],
                    mode="copy", link="https://t.me/alpha/8",
                )
                row = dict(store.find_saved(-1001, 7))
                other = dict(store.find_saved(-1001, 8))

            outcome = pipeline.RunOutcome(
                "agent_jobnote", [], 0, 0.1,
                ["25 - Opportunities Pipeline/Jobs & Internships/Acme.md"],
            )
            with patch.object(pipeline, "note", return_value=outcome), patch.object(
                pipeline, "safe_print", lambda *args, **kwargs: None
            ), patch.object(pipeline, "WORK_DIR", Path(tmp) / "pipeline"), patch.object(
                pipeline, "STATE_FILE", Path(tmp) / "state.json"
            ), patch.object(pipeline, "INBOX_DIR", Path(tmp) / "inbox"):
                run = web._Run("note", row["id"])
                web._run_agent_locked(
                    SimpleNamespace(database=str(database)), run, row, POSTING,
                    "note", "applied", "2026-11-20", [other["id"]],
                )

            with Store(database) as store:
                self.assertEqual(store.review_jobs(null_first=True), [])
                archived = store.review_jobs(null_first=True, archived=True)
                self.assertEqual(
                    {int(item["id"]) for item in archived},
                    {int(row["id"]), int(other["id"])},
                )
            self.assertEqual(run.status, "done")
            self.assertIn("2 jobs", run.summary)


class InPersonStoreTests(unittest.TestCase):
    def test_apply_mode_round_trip_and_online_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=1, message_date=None,
                    matched=[], mode="copy", link=None,
                )
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=2, message_date=None,
                    matched=[], mode="copy", link=None,
                )
                first = store.find_saved(-1, 1)
                self.assertEqual(store.count_in_person(), 0)
                self.assertEqual(store.in_person_jobs(), [])

                store.set_apply_mode(first["chat_id"], first["message_id"], "in_person")
                self.assertEqual(store.count_in_person(), 1)
                self.assertEqual(
                    [int(item["id"]) for item in store.in_person_jobs()],
                    [int(first["id"])],
                )

                store.set_apply_mode(first["chat_id"], first["message_id"], None)
                self.assertEqual(store.count_in_person(), 0)

    def test_marking_an_in_person_job_applied_keeps_it_until_in_person_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1001, chat_title="Alpha Jobs", message_id=7,
                    message_date="2026-11-16T09:00:00+00:00", matched=["Acme"],
                    mode="copy", link="https://t.me/alpha/7",
                )
                store.set_apply_mode(-1001, 7, "in_person")
                row = dict(store.find_saved(-1001, 7))

            outcome = pipeline.RunOutcome(
                "agent_jobnote", [], 0, 0.1,
                ["25 - Opportunities Pipeline/Jobs & Internships/Acme.md"],
            )
            with patch.object(pipeline, "note", return_value=outcome), patch.object(
                pipeline, "safe_print", lambda *args, **kwargs: None
            ), patch.object(pipeline, "WORK_DIR", Path(tmp) / "pipeline"), patch.object(
                pipeline, "STATE_FILE", Path(tmp) / "state.json"
            ), patch.object(pipeline, "INBOX_DIR", Path(tmp) / "inbox"):
                run = web._Run("note", row["id"])
                web._run_agent_locked(
                    SimpleNamespace(database=str(database)), run, row, POSTING,
                    "note", "applied", "2026-11-20",
                )

            with Store(database) as store:
                # Online/note applied archives the job, but does not remove it
                # from the in-person window: only the explicit in-person done
                # action does that.
                self.assertEqual(
                    [int(item["id"]) for item in store.review_jobs(archived=True)],
                    [row["id"]],
                )
                self.assertEqual(
                    [int(item["id"]) for item in store.in_person_jobs()],
                    [row["id"]],
                )
                self.assertEqual(store.count_in_person(), 1)

                store.mark_in_person_applied(row["chat_id"], row["message_id"])
                self.assertEqual(store.in_person_jobs(), [])
                self.assertEqual(store.count_in_person(), 0)
            self.assertEqual(run.status, "done")
            self.assertIn("moved to Archive", run.summary)

    def test_explicit_in_person_applied_archives_and_hides_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=1, message_date=None,
                    matched=[], mode="copy", link=None,
                )
                row = store.find_saved(-1, 1)
                store.set_apply_mode(row["chat_id"], row["message_id"], "in_person")
                self.assertEqual(store.count_in_person(), 1)
                self.assertEqual(
                    [int(item["id"]) for item in store.in_person_jobs()],
                    [int(row["id"])],
                )

                # Archiving alone (for example after applying online) must not
                # hide it from the in-person window.
                store.archive_saved(row["chat_id"], row["message_id"], archived=True)
                self.assertEqual(store.count_in_person(), 1)
                self.assertEqual(
                    [int(item["id"]) for item in store.in_person_jobs()],
                    [int(row["id"])],
                )

                # Only the explicit in-person applied action removes it.
                store.mark_in_person_applied(row["chat_id"], row["message_id"])
                self.assertEqual(store.count_in_person(), 0)
                self.assertEqual(store.in_person_jobs(), [])
                archived_ids = {
                    int(item["id"]) for item in store.review_jobs(archived=True)
                }
                self.assertIn(int(row["id"]), archived_ids)

                # Restoring from Archive brings it back to the in-person list.
                store.archive_saved(row["chat_id"], row["message_id"], archived=False)
                self.assertEqual(
                    [int(item["id"]) for item in store.in_person_jobs()],
                    [int(row["id"])],
                )
                self.assertEqual(store.count_in_person(), 1)

    def test_dual_job_is_listed_in_both_ready_to_apply_and_in_person(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=1, message_date=None,
                    matched=[], mode="copy", link="https://t.me/a/1",
                )
                row = store.find_saved(-1, 1)
                store.set_apply_details(
                    row["chat_id"], row["message_id"], "email",
                    email="hr@example.com", subject="Application",
                )
                store.set_in_person_flag(row["chat_id"], row["message_id"], True)

                self.assertEqual(
                    [int(item["id"]) for item in store.ready_to_apply_jobs()],
                    [int(row["id"])],
                )
                self.assertEqual(store.count_ready_to_apply(), 1)
                self.assertEqual(
                    [int(item["id"]) for item in store.in_person_jobs()],
                    [int(row["id"])],
                )
                self.assertEqual(store.count_in_person(), 1)
                self.assertIn(
                    int(row["id"]),
                    {int(item["id"]) for item in store.review_jobs()},
                )

                # Applying online archives it out of Ready to apply, but it
                # stays in the in-person window until done explicitly.
                store.archive_saved(row["chat_id"], row["message_id"], archived=True)
                self.assertEqual(store.ready_to_apply_jobs(), [])
                self.assertEqual(store.count_ready_to_apply(), 0)
                self.assertEqual(
                    [int(item["id"]) for item in store.in_person_jobs()],
                    [int(row["id"])],
                )

                # Removing the in-person flag keeps the online application.
                store.set_in_person_flag(row["chat_id"], row["message_id"], False)
                self.assertEqual(store.in_person_jobs(), [])
                self.assertEqual(store.count_in_person(), 0)
                self.assertEqual(
                    store.find_saved(-1, 1)["apply_mode"], "email"
                )

    def test_identifying_online_method_on_in_person_only_job_makes_it_dual(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=1, message_date=None,
                    matched=[], mode="copy", link="https://t.me/a/1",
                )
                row = store.find_saved(-1, 1)
                store.set_apply_mode(row["chat_id"], row["message_id"], "in_person")
                store.set_apply_details(
                    row["chat_id"], row["message_id"], "email",
                    email="hr@example.com",
                )
                updated = store.find_saved(-1, 1)
                self.assertEqual(updated["apply_mode"], "email")
                self.assertEqual(updated["in_person"], 1)
                self.assertEqual(
                    [int(item["id"]) for item in store.in_person_jobs()],
                    [int(row["id"])],
                )
                self.assertEqual(
                    [int(item["id"]) for item in store.ready_to_apply_jobs()],
                    [int(row["id"])],
                )

    def test_in_person_jobs_are_hidden_from_active_review_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=1, message_date=None,
                    matched=[], mode="copy", link=None,
                )
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=2, message_date=None,
                    matched=[], mode="copy", link=None,
                )
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=3, message_date=None,
                    matched=[], mode="copy", link=None,
                )
                online = store.find_saved(-1, 1)
                in_person = store.find_saved(-1, 2)
                unset = store.find_saved(-1, 3)
                store.set_apply_mode(
                    in_person["chat_id"], in_person["message_id"], "in_person"
                )
                active_ids = {int(item["id"]) for item in store.review_jobs()}
                self.assertIn(int(online["id"]), active_ids)
                self.assertIn(int(unset["id"]), active_ids)
                self.assertNotIn(int(in_person["id"]), active_ids)
                self.assertEqual(
                    [int(item["id"]) for item in store.in_person_jobs()],
                    [int(in_person["id"])],
                )

    def test_ready_to_apply_counts_and_lists_active_non_in_person_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=1, message_date=None,
                    matched=[], mode="copy", link="https://t.me/a/1",
                )
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=2, message_date=None,
                    matched=[], mode="copy", link="https://t.me/a/2",
                )
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=3, message_date=None,
                    matched=[], mode="copy", link="https://t.me/a/3",
                )
                online = store.find_saved(-1, 1)
                later = store.find_saved(-1, 2)
                archived = store.find_saved(-1, 3)
                store.archive_saved(
                    archived["chat_id"], archived["message_id"], archived=True
                )

                # Archived jobs are excluded; in-person jobs are excluded too.
                self.assertEqual(store.count_ready_to_apply(), 2)
                ids = {int(item["id"]) for item in store.ready_to_apply_jobs()}
                self.assertEqual(ids, {int(online["id"]), int(later["id"])})
                self.assertNotIn(int(archived["id"]), ids)

                store.set_apply_mode(
                    later["chat_id"], later["message_id"], "in_person"
                )
                self.assertEqual(store.count_ready_to_apply(), 1)
                self.assertEqual(
                    [int(item["id"]) for item in store.ready_to_apply_jobs()],
                    [int(online["id"])],
                )

    def test_review_jobs_includes_in_person_when_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=1, message_date=None,
                    matched=[], mode="copy", link="https://t.me/a/1",
                )
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=2, message_date=None,
                    matched=[], mode="copy", link="https://t.me/a/2",
                )
                store.set_apply_mode(-1, 2, "in_person")
                # Default: in-person jobs are hidden from Active.
                active_ids = {int(item["id"]) for item in store.review_jobs()}
                self.assertEqual(active_ids, {1})
                # With include_in_person=True, the in-person job shows too.
                all_ids = {
                    int(item["id"]) for item in store.review_jobs(include_in_person=True)
                }
                self.assertEqual(all_ids, {1, 2})


class GeneratedFileCleanupTests(TempWork):
    def test_clean_artifacts_for_entry_keeps_note_and_posting(self):
        root = Path(self._tmp.name)
        artifact = root / "cv.pdf"
        artifact.write_bytes(b"x")
        note = root / "note.md"
        note.write_text("n", encoding="utf-8")
        posting = root / "posting.md"
        posting.write_text("p", encoding="utf-8")
        with patch.object(pipeline, "VAULT_ROOT", root):
            deleted = pipeline.clean_artifacts_for_entry(
                {
                    "artifacts": [str(artifact)],
                    "note": str(note),
                    "posting": str(posting),
                }
            )
        self.assertFalse(artifact.exists())
        self.assertTrue(note.exists())
        self.assertTrue(posting.exists())
        self.assertEqual(len(deleted), 1)

    def test_review_handler_cleans_only_the_selected_job(self):
        root = Path(self._tmp.name)
        artifact = root / "letter.pdf"
        artifact.write_bytes(b"x")
        note = root / "note.md"
        note.write_text("n", encoding="utf-8")
        row = {"id": 5, "chat_id": -1, "message_id": 2}

        class FakeHandler:
            def _row(self, row_id):
                return row if str(row_id) == "5" else None

            def _json(self, code, payload):
                self.code, self.payload = code, payload

        fake = FakeHandler()
        recorded = {}
        key = pipeline.state_key(row)
        with patch.object(pipeline, "VAULT_ROOT", root), patch.object(
            pipeline,
            "entry_for",
            return_value={"artifacts": [str(artifact)], "note": str(note)},
        ), patch.object(
            pipeline,
            "record",
            side_effect=lambda state_key, **fields: recorded.update({state_key: fields}),
        ):
            web.ReviewHandler._clean_job_artifacts(
                fake, "/job/5/clean-artifacts", {"view": "active"}, "tok"
            )
        self.assertEqual(fake.code, 200)
        self.assertTrue(fake.payload["ok"])
        self.assertFalse(artifact.exists())
        self.assertTrue(note.exists())
        self.assertEqual(recorded[key]["artifacts"], [])
        self.assertIn("redirect", fake.payload)

    def test_clean_generated_for_entry_deletes_artifacts_note_and_posting(self):
        root = Path(self._tmp.name)
        artifact = root / "cv.pdf"
        artifact.write_bytes(b"x")
        note = root / "note.md"
        note.write_text("n", encoding="utf-8")
        posting = root / "posting.md"
        posting.write_text("p", encoding="utf-8")
        with patch.object(pipeline, "VAULT_ROOT", root):
            deleted = pipeline.clean_generated_for_entry(
                {
                    "artifacts": [str(artifact)],
                    "note": str(note),
                    "posting": str(posting),
                    "duplicate": str(root / "other.md"),
                }
            )
        self.assertFalse(artifact.exists())
        self.assertFalse(note.exists())
        self.assertFalse(posting.exists())
        self.assertEqual(len(deleted), 3)

    def test_clean_job_generated_files_clears_the_state_entry(self):
        root = Path(self._tmp.name)
        artifact = root / "letter.md"
        artifact.write_text("x", encoding="utf-8")
        row = {"id": 5, "chat_id": -1, "message_id": 2}
        key = pipeline.state_key(row)
        pipeline.record(
            key,
            artifacts=[str(artifact)],
            posting=str(root / "posting.md"),
            note=str(root / "note.md"),
        )
        with patch.object(pipeline, "VAULT_ROOT", root):
            deleted = web._clean_job_generated_files(row)
        self.assertEqual(len(deleted), 1)
        self.assertFalse(artifact.exists())
        entry = pipeline.entry_for(key)
        self.assertEqual(entry.get("artifacts"), [])
        self.assertIsNone(entry.get("posting"))
        self.assertIsNone(entry.get("note"))


class CopyToDesktopTests(TempWork):
    def test_only_cv_and_cover_letter_pdfs_are_copied_with_fixed_names(self):
        root = Path(self._tmp.name)
        home = root / "home"
        desktop = home / "Desktop" / "tailored"
        desktop.mkdir(parents=True)
        # The agent names the PDFs after the job title: the CV has no "cv" in
        # its name (it is the plain <Title>.pdf under pdf/specific) and the
        # letter is <Title> (PDF letter).pdf.
        specific = root / "pdf" / "specific"
        specific.mkdir(parents=True)
        cv_pdf = specific / "Junior Electrician - AZ PLC.pdf"
        cv_pdf.write_bytes(b"cv")
        letter_pdf = specific / "Junior Electrician - AZ PLC (PDF letter).pdf"
        letter_pdf.write_bytes(b"letter")
        email_md = root / "cover_letter_email.md"
        email_md.write_text("mail", encoding="utf-8")
        cv_tex = root / "CV_specific.tex"
        cv_tex.write_text("tex", encoding="utf-8")
        template_pdf = root / "pdf_template_common.pdf"
        template_pdf.write_bytes(b"tpl")
        with patch.object(Path, "home", return_value=home):
            copied, target_dir = pipeline.copy_job_pdfs_to_desktop(
                [str(cv_tex), str(email_md), str(template_pdf), str(letter_pdf), str(cv_pdf)]
            )
        self.assertEqual(target_dir, str(desktop))
        names = {Path(item).name for item in copied}
        self.assertEqual(names, {"cv_dawit_berhan.pdf", "cover_letter_dawit_berhan.pdf"})
        self.assertEqual((desktop / "cv_dawit_berhan.pdf").read_bytes(), b"cv")
        self.assertEqual((desktop / "cover_letter_dawit_berhan.pdf").read_bytes(), b"letter")
        # The email letter, the .tex and templates are left behind, and the
        # generated originals stay put.
        self.assertFalse((desktop / "cover_letter_email.md").exists())
        self.assertFalse((desktop / "pdf_template_common.pdf").exists())
        self.assertTrue(cv_pdf.exists())
        self.assertTrue(letter_pdf.exists())

    def test_missing_files_are_skipped(self):
        root = Path(self._tmp.name)
        home = root / "home"
        (home / "Desktop").mkdir(parents=True)
        with patch.object(Path, "home", return_value=home):
            copied, _ = pipeline.copy_job_pdfs_to_desktop([str(root / "nope.pdf")])
        self.assertEqual(copied, [])

    def test_pdf_kind_comes_from_its_source_folder_not_the_title(self):
        # "Newsletter" contains "letter", so a name heuristic would call the CV
        # PDF a cover letter.  Matching each PDF to its .tex source (CV/ for
        # the CV, CoverLetters/ for the letter) keeps them straight.
        root = Path(self._tmp.name)
        home = root / "home"
        desktop = home / "Desktop" / "tailored"
        desktop.mkdir(parents=True)
        cv_tex = root / "documents" / "CV" / "specific" / "Newsletter Editor - Acme.tex"
        letter_tex = (
            root / "documents" / "CoverLetters" / "specific"
            / "Newsletter Editor - Acme (PDF letter).tex"
        )
        cv_pdf = root / "documents" / "pdf" / "specific" / "Newsletter Editor - Acme.pdf"
        letter_pdf = (
            root / "documents" / "pdf" / "specific" / "Newsletter Editor - Acme (PDF letter).pdf"
        )
        for path, data in (
            (cv_tex, "cv tex"), (letter_tex, "letter tex"),
            (cv_pdf, "CVPDF"), (letter_pdf, "LETTERPDF"),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data.encode("utf-8"))
        with patch.object(Path, "home", return_value=home):
            copied, _ = pipeline.copy_job_pdfs_to_desktop(
                [str(letter_tex), str(cv_pdf), str(letter_pdf), str(cv_tex)]
            )
        self.assertEqual(
            {Path(item).name for item in copied},
            {"cv_dawit_berhan.pdf", "cover_letter_dawit_berhan.pdf"},
        )
        self.assertEqual((desktop / "cv_dawit_berhan.pdf").read_bytes(), b"CVPDF")
        self.assertEqual((desktop / "cover_letter_dawit_berhan.pdf").read_bytes(), b"LETTERPDF")


class DuplicateCheckTests(TempWork):
    """The bridge asks agent_jobnote about existing notes; it never re-implements it."""

    def stub(self, body: str) -> Path:
        agent = Path(self._tmp.name) / "notes"
        agent.mkdir(exist_ok=True)
        (agent / "run.py").write_text(body, encoding="utf-8")
        return agent

    def test_find_existing_returns_the_strong_match(self):
        agent = self.stub(
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'strong': True, 'match': {'path': 'n.md', 'score': 9}}))\n"
            "sys.exit(3)\n"
        )
        with patch.object(pipeline, "JOBNOTE_DIR", agent):
            found = pipeline.find_existing("a posting")

        self.assertEqual(found["path"], "n.md")
        self.assertEqual(found["score"], 9)

    def test_find_existing_returns_none_without_a_strong_match(self):
        agent = self.stub(
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'strong': False, 'match': None, 'matches': []}))\n"
        )
        with patch.object(pipeline, "JOBNOTE_DIR", agent):
            self.assertIsNone(pipeline.find_existing("a posting"))

    def test_find_existing_never_raises_on_a_broken_probe(self):
        agent = self.stub("raise SystemExit(9)\n")
        with patch.object(pipeline, "JOBNOTE_DIR", agent):
            self.assertIsNone(pipeline.find_existing("a posting"))

        agent = self.stub("this is not python(\n")
        with patch.object(pipeline, "JOBNOTE_DIR", agent):
            self.assertIsNone(pipeline.find_existing("a posting"))

    def test_find_existing_ignores_junk_before_the_json(self):
        agent = self.stub(
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print('[warn] something')\n"
            "print(json.dumps({'strong': True, 'match': {'path': 'n.md'}}))\n"
            "sys.exit(3)\n"
        )
        with patch.object(pipeline, "JOBNOTE_DIR", agent):
            self.assertEqual(pipeline.find_existing("a posting")["path"], "n.md")

    def test_check_existing_returns_the_read_only_match_payload(self):
        agent = self.stub(
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'strong': False, 'match': None, 'matches': []}))\n"
        )
        with patch.object(pipeline, "JOBNOTE_DIR", agent):
            result = pipeline.check_existing("a posting")
        self.assertFalse(result["strong"])
        self.assertEqual(result["matches"], [])

    def test_check_existing_surfaces_matcher_failures(self):
        agent = self.stub("import sys\nprint('matcher unavailable')\nsys.exit(2)\n")
        with patch.object(pipeline, "JOBNOTE_DIR", agent):
            with self.assertRaisesRegex(RuntimeError, "matcher unavailable"):
                pipeline.check_existing("a posting")

    def test_duplicate_path_reads_the_exists_banner(self):
        outcome = pipeline.RunOutcome("agent_jobnote", [], 0, 1.0, [])
        outcome.output = ["EXISTS - 25 - Notes/x.md", "No note was written."]
        self.assertEqual(pipeline.duplicate_path(outcome), "25 - Notes/x.md")

    def test_duplicate_path_reads_the_model_line(self):
        outcome = pipeline.RunOutcome("agent_jobnote", [], 0, 1.0, [])
        outcome.output = ["ACTION: exists", "DUPLICATE: 25 - Notes/y.md"]
        self.assertEqual(pipeline.duplicate_path(outcome), "25 - Notes/y.md")

    def test_duplicate_path_ignores_none(self):
        outcome = pipeline.RunOutcome("agent_jobnote", [], 0, 1.0, [])
        outcome.output = ["DUPLICATE: NONE", "FILES: none"]
        self.assertIsNone(pipeline.duplicate_path(outcome))


class DocumentedCheckOpenTests(TempWork):
    """A matched documented post offers an Open in Obsidian button on its run page."""

    def test_existing_check_records_the_strong_match_path(self):
        run = web._Run("Read-only documented check", None)
        payload = {
            "strong": True,
            "match": {
                "path": "25 - Opportunities Pipeline/Jobs & Internships/Acme.md",
                "role": "Engineer",
                "org": "Acme",
                "status": "applied",
                "reasons": ["same org"],
            },
        }
        with patch.object(pipeline, "check_existing", return_value=payload):
            web._run_existing_check(run, "a posting")
        self.assertEqual(run.match_doc, "25 - Opportunities Pipeline/Jobs & Internships/Acme.md")
        self.assertTrue(run.ok)
        snapshot = run.snapshot()
        self.assertEqual(snapshot["match_doc"], run.match_doc)

    def test_existing_check_records_possible_match_paths(self):
        run = web._Run("Read-only documented check", None)
        payload = {
            "strong": False,
            "match": None,
            "matches": [{"path": "25 - Opportunities Pipeline/Jobs & Internships/Maybe.md", "reasons": []}],
        }
        with patch.object(pipeline, "check_existing", return_value=payload):
            web._run_existing_check(run, "a posting")
        self.assertEqual(run.match_doc, "")
        self.assertEqual(run.match_docs, ["25 - Opportunities Pipeline/Jobs & Internships/Maybe.md"])

    def test_run_page_has_open_in_obsidian_button_for_matched_document(self):
        root = Path(self._tmp.name)
        note = root / "25 - Opportunities Pipeline" / "Jobs & Internships" / "Acme.md"
        note.parent.mkdir(parents=True)
        note.write_text("# Acme\n", encoding="utf-8")
        run = {
            "id": "run1",
            "kind": "Read-only documented check",
            "status": "done",
            "lines": ["Already documented"],
            "summary": "Already documented: 25 - Opportunities Pipeline/Jobs & Internships/Acme.md",
            "changed": [],
            "ok": True,
            "match_doc": "25 - Opportunities Pipeline/Jobs & Internships/Acme.md",
            "match_docs": [],
        }
        with patch.object(pipeline, "VAULT_ROOT", root):
            page = web.render_run(run, token="tok", row_id=None).decode("utf-8")
        self.assertIn("Matched document found", page)
        self.assertIn("Open in Obsidian", page)
        self.assertIn("obsidian://open?path=", page)

    def test_run_page_has_open_buttons_for_possible_matches(self):
        root = Path(self._tmp.name)
        note = root / "25 - Opportunities Pipeline" / "Jobs & Internships" / "Maybe.md"
        note.parent.mkdir(parents=True)
        note.write_text("# Maybe\n", encoding="utf-8")
        run = {
            "id": "run2",
            "kind": "Read-only documented check",
            "status": "done",
            "lines": ["Possible match"],
            "summary": "No strong match found",
            "changed": [],
            "ok": True,
            "match_doc": "",
            "match_docs": ["25 - Opportunities Pipeline/Jobs & Internships/Maybe.md"],
        }
        with patch.object(pipeline, "VAULT_ROOT", root):
            page = web.render_run(run, token="tok", row_id=None).decode("utf-8")
        self.assertIn("Possible matching documents", page)
        self.assertIn("Open in Obsidian", page)
        self.assertIn("obsidian://open?path=", page)


class TailoredFilesDiscoveryTests(unittest.TestCase):
    """Finding and replacing tailored files that already exist for a job."""

    POSTING = "Job Title: Backend Engineer\nOrganization: Acme PLC\nApply by email."

    def test_find_lists_named_files_including_numbered_and_pdf_letter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cv = root / "CV" / "specific"
            letter = root / "CoverLetters" / "specific"
            pdf = root / "pdf" / "specific"
            for directory in (cv, letter, pdf):
                directory.mkdir(parents=True)
            stem = "Backend Engineer — Acme PLC"
            (letter / f"{stem}.md").write_text("letter", encoding="utf-8")
            (letter / f"{stem} (PDF letter).tex").write_text("tex", encoding="utf-8")
            (pdf / f"{stem} (PDF letter).pdf").write_bytes(b"%PDF-1.4")
            (cv / f"{stem}.tex").write_text("cv", encoding="utf-8")
            (pdf / f"{stem}.pdf").write_bytes(b"%PDF-1.4")
            (pdf / f"{stem} (2).pdf").write_bytes(b"%PDF-1.4")
            (pdf / "Another Role — Other Org.pdf").write_bytes(b"%PDF-1.4")
            with patch.multiple(
                pipeline,
                VAULT_ROOT=root,
                SPECIFIC_CV_DIR=cv,
                SPECIFIC_LETTER_DIR=letter,
                SPECIFIC_PDF_DIR=pdf,
            ):
                files, role, organization = pipeline.find_tailored_files(self.POSTING)
            self.assertEqual(role, "Backend Engineer")
            self.assertEqual(organization, "Acme PLC")
            names = [Path(item).name for item in files]
            self.assertIn(f"{stem}.md", names)
            self.assertIn(f"{stem} (PDF letter).tex", names)
            self.assertIn(f"{stem} (PDF letter).pdf", names)
            self.assertIn(f"{stem}.tex", names)
            self.assertIn(f"{stem}.pdf", names)
            self.assertIn(f"{stem} (2).pdf", names)
            self.assertNotIn("Another Role — Other Org.pdf", names)
            self.assertEqual(len(files), 6)

    def test_find_lists_recorded_artifacts_even_when_names_do_not_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "custom" / "output.pdf"
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b"%PDF-1.4")
            with patch.multiple(
                pipeline,
                VAULT_ROOT=root,
                SPECIFIC_CV_DIR=root / "cv",
                SPECIFIC_LETTER_DIR=root / "letter",
                SPECIFIC_PDF_DIR=root / "pdf",
            ):
                files, _role, _organization = pipeline.find_tailored_files(
                    "", ["custom/output.pdf"]
                )
            self.assertEqual(files, ["custom/output.pdf"])

    def test_delete_only_removes_files_inside_the_specific_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            specific = root / "specific"
            specific.mkdir()
            inside = specific / "Backend Engineer — Acme PLC.pdf"
            inside.write_bytes(b"%PDF-1.4")
            outside = root / "keep.pdf"
            outside.write_bytes(b"%PDF-1.4")
            with patch.multiple(
                pipeline,
                VAULT_ROOT=root,
                SPECIFIC_CV_DIR=specific,
                SPECIFIC_LETTER_DIR=specific,
                SPECIFIC_PDF_DIR=specific,
            ):
                deleted = pipeline.delete_tailored_files(
                    [str(inside), str(outside)]
                )
            self.assertEqual(deleted, ["specific/Backend Engineer — Acme PLC.pdf"])
            self.assertFalse(inside.exists())
            self.assertTrue(outside.exists())


class TailoredCheckAndConfirmTests(TempWork):
    """Read-only tailored check, and the replace/numbered/cancel prompt."""

    class FakeHandler:
        _prepare_agent_run = web.ReviewHandler._prepare_agent_run
        _queue_agent_run = web.ReviewHandler._queue_agent_run
        _launch = web.ReviewHandler._launch

        def __init__(self, database, row, runs=None):
            self.database = database
            self.row = row
            self.server = SimpleNamespace(
                runs={} if runs is None else runs,
                runs_lock=threading.Lock(),
                last_postings={},
                tailor_queue=[],
                note_queue=[],
                active_tailor_run=None,
                active_note_run=None,
            )
            self.code = None
            self.payload = None

        def _row(self, row_id):
            if self.row is None:
                return None
            return self.row if str(row_id) == str(self.row["id"]) else None

        def _store(self):
            return Store(self.database)

        def _json(self, code, payload):
            self.code, self.payload = code, payload

        def _error_page(self, code, message, token):
            self.code, self.message = code, message

    def _row(self):
        return {
            "id": 42, "chat_id": -1001, "message_id": 7,
            "chat_title": "Alpha Jobs", "deadline": None, "message_date": None,
            "matched": "Acme", "link": "https://t.me/alpha/7",
            "apply_mode": None, "_similar_ids": [42],
        }

    def test_run_tailored_check_records_files_and_snapshot(self):
        run = web._Run("Read-only tailored files check", 42)
        with patch.object(pipeline, "entry_for", return_value={"artifacts": ["a.pdf"]}), patch.object(
            pipeline,
            "find_tailored_files",
            return_value=(["a.pdf", "b.pdf"], "Backend Engineer", "Acme PLC"),
        ) as find:
            web._run_tailored_check(run, self._row(), "a posting")
        find.assert_called_once_with("a posting", ["a.pdf"])
        self.assertTrue(run.ok)
        self.assertEqual(run.status, "done")
        self.assertTrue(run.tailored_check)
        self.assertEqual(run.tailored_files, ["a.pdf", "b.pdf"])
        self.assertEqual(run.tailored_role, "Backend Engineer")
        self.assertEqual(run.tailored_organization, "Acme PLC")
        self.assertIn("Found 2 already tailored file(s)", run.summary)
        snapshot = run.snapshot()
        self.assertTrue(snapshot["tailored_check"])
        self.assertEqual(snapshot["tailored_files"], ["a.pdf", "b.pdf"])

    def test_run_tailored_check_failure_is_reported(self):
        run = web._Run("Read-only tailored files check", 42)
        with patch.object(pipeline, "find_tailored_files", side_effect=RuntimeError("boom")):
            web._run_tailored_check(run, self._row(), "a posting")
        self.assertFalse(run.ok)
        self.assertEqual(run.status, "failed")
        self.assertIn("boom", run.error)
        self.assertIn("boom", run.summary)

    def test_check_run_page_lists_already_tailored_files(self):
        run = {
            "id": "r1", "kind": "Read-only tailored files check", "status": "done",
            "lines": ["Found 2 already tailored file(s)"],
            "summary": "Found 2 already tailored file(s) for Backend Engineer — Acme PLC.",
            "changed": [], "ok": True, "tailored_check": True,
            "tailored_role": "Backend Engineer", "tailored_organization": "Acme PLC",
            "tailored_files": [
                "15 - Career & Portfolio/documents/CV/specific/Backend Engineer — Acme PLC.tex",
                "15 - Career & Portfolio/documents/pdf/specific/Backend Engineer — Acme PLC.pdf",
            ],
        }
        page = web.render_run(run, token="tok", row_id=42).decode("utf-8")
        self.assertIn("Already tailored files found", page)
        self.assertIn("Backend Engineer — Acme PLC", page)
        self.assertIn("Backend Engineer — Acme PLC.pdf", page)
        self.assertIn("numbered copies", page)

    def test_confirm_run_page_offers_replace_numbered_and_cancel(self):
        run = {
            "id": "r2", "kind": "Confirm tailoring", "status": "confirm",
            "lines": [], "summary": "", "changed": [], "ok": False,
            "tailored_role": "Backend Engineer", "tailored_organization": "Acme PLC",
            "tailored_files": [
                "x/Backend Engineer — Acme PLC.pdf",
                "x/Backend Engineer — Acme PLC (2).pdf",
            ],
            "posting": "Job Title: Backend Engineer", "action": "tailor",
        }
        page = web.render_run(run, token="tok", row_id=42).decode("utf-8")
        self.assertIn("Tailored files already exist", page)
        self.assertIn('action="/run/r2/tailor-choice"', page)
        self.assertIn('name="choice" value="replace"', page)
        self.assertIn('name="choice" value="numbered"', page)
        self.assertIn('name="choice" value="cancel"', page)
        self.assertIn("Continue — replace existing files", page)
        self.assertIn("create numbered copies", page)
        self.assertIn("keep existing files and mark as tailored", page)
        self.assertIn('form[action$="/tailor-choice"]', web.SCRIPT)

    def test_review_page_offers_check_tailored_button(self):
        row = self._row()
        page = web.render_review(
            row=row, token="test", view="active", query="", channel="",
            deadline="", today="2026-11-25", index=1, total=1, upcoming=[],
            previous_id=None, jobs=[row], entry={}, posting="",
            telegram_text="", telegram_text_status="ready", telegram_text_url="",
            auto_open=False, channels=[], total_saved=1, total_archived=0,
            total_trashed=0,
        ).decode("utf-8")
        self.assertIn('name="action" value="check_tailored"', page)
        self.assertIn("Check tailored files (read-only)", page)

    def test_check_tailored_action_starts_the_read_only_check(self):
        row = self._row()
        fake = self.FakeHandler(None, row)
        started = []

        class FakeThread:
            def __init__(self, *, target, args, daemon, name):
                started.append((target, args, name))

            def start(self):
                pass

        with patch.object(pipeline, "entry_for", return_value={}), patch.object(
            web.threading, "Thread", FakeThread
        ):
            web.ReviewHandler._start_run(
                fake,
                "/job/42/run",
                {
                    "action": "check_tailored", "posting": "a posting",
                    "view": "active",
                },
                "tok",
            )
        self.assertEqual(fake.code, 200)
        self.assertEqual(fake.payload["status"], "queued")
        run_id = fake.payload["run_id"]
        self.assertIn(run_id, fake.server.runs)
        run = fake.server.runs[run_id]
        self.assertEqual(run.kind, "Read-only tailored files check")
        self.assertEqual(run.view, "active")
        self.assertEqual(started[0][0], web._run_tailored_check)
        self.assertEqual(started[0][1], (run, row, "a posting"))
        self.assertIn(f"/run/{run_id}", fake.payload["redirect"])

    def test_tailor_action_with_existing_files_asks_before_queueing(self):
        row = self._row()
        fake = self.FakeHandler(None, row)
        form = {
            "action": "tailor", "posting": "a posting", "view": "active",
            "gen_cv": "on", "gen_email_letter": "on", "gen_pdf_letter": "on",
        }
        with patch.object(pipeline, "entry_for", return_value={}), patch.object(
            pipeline,
            "find_tailored_files",
            return_value=(["a/Backend Engineer — Acme PLC.pdf"], "Backend Engineer", "Acme PLC"),
        ) as find:
            web.ReviewHandler._start_run(fake, "/job/42/run", form, "tok")
        self.assertEqual(fake.code, 200)
        self.assertEqual(fake.payload["status"], "confirm")
        run = fake.server.runs[fake.payload["run_id"]]
        self.assertEqual(run.status, "confirm")
        self.assertEqual(run.kind, "Confirm tailoring")
        self.assertEqual(run.tailored_files, ["a/Backend Engineer — Acme PLC.pdf"])
        self.assertEqual(run.tailored_role, "Backend Engineer")
        self.assertEqual(run.tailored_organization, "Acme PLC")
        self.assertEqual(run.action, "tailor")
        self.assertEqual(run.task["action"], "tailor")
        self.assertEqual(run.task["posting"], "a posting")
        self.assertTrue(run.gen_cv)
        self.assertEqual(fake.server.tailor_queue, [])
        self.assertIsNone(fake.server.active_tailor_run)
        find.assert_called_once_with("a posting", [])

    def test_tailor_action_without_existing_files_queues_normally(self):
        row = self._row()
        fake = self.FakeHandler(None, row)
        form = {
            "action": "tailor", "posting": "a posting", "view": "active",
            "gen_cv": "on",
        }
        with patch.object(pipeline, "entry_for", return_value={}), patch.object(
            pipeline, "find_tailored_files", return_value=([], "Backend Engineer", "Acme PLC")
        ), patch.object(web, "_start_queued_agent") as start:
            web.ReviewHandler._start_run(fake, "/job/42/run", form, "tok")
        self.assertEqual(fake.code, 200)
        self.assertEqual(fake.payload["status"], "queued")
        run = fake.server.runs[fake.payload["run_id"]]
        self.assertEqual(run.action, "tailor")
        start.assert_called_once()
        self.assertIn(run.id, fake.server.runs)

    def _confirm_run(self, files):
        run = web._Run("Confirm tailoring", 42)
        run.status = "confirm"
        run.action = "tailor"
        run.task = {"action": "tailor", "posting": "a posting"}
        run.tailored_files = list(files)
        run.return_view = "ready_to_apply"
        return run

    def test_cancel_choice_marks_job_tailored_and_keeps_files(self):
        from urllib.parse import parse_qs, urlparse

        row = self._row()
        run = self._confirm_run(["a/Backend Engineer — Acme PLC.pdf"])
        fake = self.FakeHandler(None, row, {run.id: run})
        with patch.object(pipeline, "entry_for", return_value={}), patch.object(
            pipeline, "record"
        ) as record:
            web.ReviewHandler._choose_tailor(
                fake, f"/run/{run.id}/tailor-choice", {"choice": "cancel"}, "tok"
            )
        self.assertEqual(fake.code, 200)
        self.assertEqual(run.status, "done")
        self.assertTrue(run.ok)
        self.assertIn("marked as tailored", run.summary)
        redirect = fake.payload["redirect"]
        self.assertTrue(redirect.startswith("/ready-to-apply?"))
        self.assertIn("marked as tailored", parse_qs(urlparse(redirect).query)["msg"][0])
        record.assert_called_once()
        args, kwargs = record.call_args
        self.assertEqual(args[0], "-1001:7")
        self.assertEqual(kwargs["artifacts"], ["a/Backend Engineer — Acme PLC.pdf"])
        self.assertTrue(kwargs["tailored"])

    def test_replace_choice_deletes_existing_files_and_queues(self):
        row = self._row()
        files = ["a/Backend Engineer — Acme PLC.pdf"]
        run = self._confirm_run(files)
        fake = self.FakeHandler(None, row, {run.id: run})
        with patch.object(
            pipeline, "entry_for", return_value={"artifacts": files}
        ), patch.object(
            pipeline, "delete_tailored_files", return_value=files
        ) as delete, patch.object(pipeline, "record") as record, patch.object(
            web, "_start_queued_agent"
        ) as start:
            web.ReviewHandler._choose_tailor(
                fake, f"/run/{run.id}/tailor-choice", {"choice": "replace"}, "tok"
            )
        self.assertEqual(fake.code, 200)
        self.assertEqual(fake.payload["status"], "queued")
        self.assertEqual(fake.payload["redirect"], f"/run/{run.id}?t=tok")
        delete.assert_called_once_with(files)
        record.assert_called_once()
        kwargs = record.call_args.kwargs
        self.assertEqual(kwargs["artifacts"], [])
        self.assertFalse(kwargs["tailored"])
        self.assertEqual(run.status, "running")
        self.assertEqual(run.kind, "tailor")
        start.assert_called_once()

    def test_numbered_choice_keeps_existing_files_and_queues(self):
        row = self._row()
        files = ["a/Backend Engineer — Acme PLC.pdf"]
        run = self._confirm_run(files)
        fake = self.FakeHandler(None, row, {run.id: run})
        with patch.object(
            pipeline, "entry_for", return_value={"artifacts": files}
        ), patch.object(pipeline, "delete_tailored_files") as delete, patch.object(
            pipeline, "record"
        ) as record, patch.object(web, "_start_queued_agent") as start:
            web.ReviewHandler._choose_tailor(
                fake, f"/run/{run.id}/tailor-choice", {"choice": "numbered"}, "tok"
            )
        self.assertEqual(fake.code, 200)
        self.assertEqual(fake.payload["status"], "queued")
        delete.assert_not_called()
        record.assert_not_called()
        self.assertEqual(run.tailored_files, files)
        self.assertEqual(run.status, "running")
        self.assertEqual(run.kind, "tailor")
        start.assert_called_once()

    def test_finished_tailor_run_marks_job_tailored(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = self._row()
            outcome = pipeline.RunOutcome("agent_tailor", [], 0, 0.1, ["filed.pdf"])
            with patch.object(pipeline, "tailor", return_value=outcome), patch.object(
                pipeline,
                "archive_tailored_outputs",
                return_value=(
                    ["15 - Career & Portfolio/documents/pdf/specific/Backend Engineer — Acme PLC.pdf"],
                    "Backend Engineer", "Acme PLC", "generated documents",
                ),
            ), patch.object(pipeline, "record") as record, patch.object(
                pipeline, "safe_print", lambda *args, **kwargs: None
            ), patch.object(pipeline, "WORK_DIR", Path(tmp) / "pipeline"), patch.object(
                pipeline, "STATE_FILE", Path(tmp) / "state.json"
            ), patch.object(pipeline, "INBOX_DIR", Path(tmp) / "inbox"):
                run = web._Run("tailor", row["id"])
                web._run_agent_locked(
                    SimpleNamespace(database=str(Path(tmp) / "jobs.sqlite3")),
                    run, row, POSTING, "tailor",
                )
            self.assertTrue(run.ok)
            self.assertEqual(run.status, "done")
            tailored_calls = [
                call.kwargs for call in record.call_args_list
                if call.kwargs.get("tailored") is True
            ]
            self.assertTrue(tailored_calls)
            self.assertEqual(
                tailored_calls[-1]["artifacts"],
                ["15 - Career & Portfolio/documents/pdf/specific/Backend Engineer — Acme PLC.pdf"],
            )


class ObsidianOpenTests(TempWork):
    """Verifying that Markdown artifacts open in Obsidian and other files open
    with their default app / folder."""

    def test_obsidian_uri_builds_a_file_uri_for_existing_markdown(self):
        root = Path(self._tmp.name)
        note = root / "25 - Opportunities Pipeline" / "Jobs & Internships" / "Acme.md"
        note.parent.mkdir(parents=True)
        note.write_text("# Acme\n", encoding="utf-8")
        with patch.object(pipeline, "VAULT_ROOT", root):
            uri = web._obsidian_uri("25 - Opportunities Pipeline/Jobs & Internships/Acme.md")
        self.assertTrue(uri.startswith("obsidian://open?path="))
        self.assertIn("&paneType=tab", uri)

    def test_obsidian_uri_returns_empty_for_missing_or_non_markdown(self):
        root = Path(self._tmp.name)
        pdf = root / "file.pdf"
        pdf.write_bytes(b"%PDF")
        with patch.object(pipeline, "VAULT_ROOT", root):
            self.assertEqual(web._obsidian_uri("does-not-exist.md"), "")
            self.assertEqual(web._obsidian_uri("file.pdf"), "")

    def test_launch_artifact_opens_folder(self):
        root = Path(self._tmp.name)
        folder = root / "some-folder"
        folder.mkdir()
        target = folder / "anything.md"
        with patch.object(web.os, "startfile") as startfile, patch.object(
            web, "webbrowser"
        ) as browser:
            result = web.ReviewHandler._launch_artifact(
                SimpleNamespace(), target, "folder", "tok"
            )
        self.assertTrue(result)
        startfile.assert_called_once_with(str(folder))

    def test_launch_artifact_opens_markdown_in_obsidian(self):
        root = Path(self._tmp.name)
        note = root / "letter.md"
        note.write_text("# x\n", encoding="utf-8")
        opened = []
        with patch.object(web, "webbrowser") as browser:
            browser.open.side_effect = lambda uri, **kw: opened.append(uri) or True
            result = web.ReviewHandler._launch_artifact(
                SimpleNamespace(), note, "file", "tok"
            )
        self.assertTrue(result)
        self.assertTrue(any("obsidian://open?path=" in u for u in opened))

    def test_ready_to_apply_route_lists_tailored_jobs(self):
        from datetime import timezone
        root = Path(self._tmp.name)
        doc = root / "cover_letter_Dawit_Berhan.md"
        doc.write_text("# Hiring Manager", encoding="utf-8")
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": "email",
            "matched": "Engineer", "archived_at": None,
        }

        class FakeStore:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def ready_to_apply_jobs(self):
                return [row]
            def count_saved(self): return 1
            def count_archived(self): return 0
            def count_trashed(self): return 0
            def count_focus(self): return 0
            def count_focus_due(self, today): return 0
            def count_in_person(self): return 0

        class FakeHandler:
            def __init__(self):
                self.code = None
                self.body = None
                self.server = SimpleNamespace(
                    config=SimpleNamespace(scan=SimpleNamespace(tz=timezone.utc)),
                    runs={},
                    runs_lock=threading.Lock(),
                )
            def _store(self):
                return FakeStore()
            def _send(self, code, body):
                self.code, self.body = code, body

        with patch.object(pipeline, "VAULT_ROOT", root), patch.object(
            pipeline, "entry_for", return_value={"artifacts": [str(doc)]}
        ):
            fake = FakeHandler()
            web.ReviewHandler._ready_to_apply(fake, {}, "tok")
        self.assertEqual(fake.code, 200)
        html = fake.body.decode()
        self.assertIn("Ready to apply", html)
        self.assertIn(str(doc), html)
        self.assertIn("Open in Obsidian", html)


class CliFlagTests(unittest.TestCase):
    def test_new_flags_parse(self):
        parser = main.build_parser()
        args = parser.parse_args(["--tailor", "42", "--letter-only", "--note-mode", "applied"])
        self.assertEqual(args.tailor, 42)
        self.assertTrue(args.letter_only)
        self.assertEqual(args.note_mode, "applied")

        args = parser.parse_args(["--note", "7"])
        self.assertEqual(args.note, 7)
        self.assertEqual(args.note_mode, "research")

        args = parser.parse_args(["--pipeline-check"])
        self.assertTrue(args.pipeline_check)

    def test_posting_source_flags_parse(self):
        parser = main.build_parser()
        args = parser.parse_args(["--tailor", "42", "--posting-file", "posting.txt"])
        self.assertEqual(args.posting_file, "posting.txt")
        self.assertFalse(args.from_telegram)

        args = parser.parse_args(["--note", "7", "--posting-file", "-"])
        self.assertEqual(args.posting_file, "-")

        args = parser.parse_args(["--tailor", "42", "--from-telegram"])
        self.assertTrue(args.from_telegram)
        self.assertIsNone(args.posting_file)

    def test_posting_source_flags_default_off(self):
        args = main.build_parser().parse_args(["--review"])
        self.assertIsNone(args.posting_file)
        self.assertFalse(args.from_telegram)
        self.assertFalse(args.update)

    def test_update_flag_parses(self):
        args = main.build_parser().parse_args(["--note", "7", "--update"])
        self.assertTrue(args.update)


class CliDispatchTests(unittest.TestCase):
    """main() must forward the posting source to the one-shot commands."""

    def dispatch(self, argv):
        with (
            patch.object(
                main, "load_config",
                return_value=SimpleNamespace(ai_filter=SimpleNamespace(enabled=False)),
            ),
            patch.object(main, "apply_cli_overrides"),
            patch.object(main, "setup_logging"),
        ):
            return main.main(argv)

    def test_tailor_receives_the_posting_source_flags(self):
        with patch.object(main, "cmd_tailor", new=AsyncMock(return_value=0)) as tailor:
            code = self.dispatch(
                ["--tailor", "42", "--posting-file", "full.txt", "--from-telegram"]
            )

        self.assertEqual(code, 0)
        kwargs = tailor.call_args.kwargs
        self.assertEqual(kwargs["posting_file"], "full.txt")
        self.assertTrue(kwargs["from_telegram"])

    def test_note_receives_the_posting_source_flags(self):
        with patch.object(main, "cmd_note", new=AsyncMock(return_value=0)) as note:
            code = self.dispatch(
                ["--note", "7", "--posting-file", "-", "--note-mode", "applied"]
            )

        self.assertEqual(code, 0)
        kwargs = note.call_args.kwargs
        self.assertEqual(kwargs["posting_file"], "-")
        self.assertTrue(kwargs["applied"])


class PostingSourceTests(TempWork):
    """The one-shot commands must not touch Telegram before they have the text."""

    def test_posting_from_file_reads_a_file(self):
        path = Path(self._tmp.name) / "posting.txt"
        path.write_text("Full listing\nsecond line\n", encoding="utf-8")

        self.assertEqual(main._posting_from_file(str(path)), "Full listing\nsecond line\n")

    def test_tailor_explains_the_teaser_before_connecting(self):
        boom = patch.object(main, "JobSaver", side_effect=AssertionError("connected too early"))
        with boom:
            code = asyncio.run(main.cmd_tailor(object(), 42))

        self.assertEqual(code, 2)

    def test_note_explains_the_teaser_before_connecting(self):
        boom = patch.object(main, "JobSaver", side_effect=AssertionError("connected too early"))
        with boom:
            code = asyncio.run(main.cmd_note(object(), 7))

        self.assertEqual(code, 2)


class ApplicationIdentityTests(TempWork):
    """Filing names come from the posting: local model first, then labelled fallback."""

    LABELLED = """Job Summary

Job Title: Electrical Engineer
Organization: Ethiopian Construction Works Corporation
Job Category: Engineering

Apply via the portal.
"""

    GENERIC_HEADING = """WE ARE HIRING

Job Title: Junior Network Administrator
Company Name: Asku PLC

Requirements:
- CCNA
"""

    def _model_response(self, role: str, organization: str):
        body = json.dumps({
            "choices": [{
                "message": {
                    "content": json.dumps({"role": role, "organization": organization}),
                }
            }]
        }).encode("utf-8")

        class FakeResponse:
            def read(self):
                return body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return FakeResponse()

    def test_generic_heading_helper_is_defined(self):
        self.assertTrue(pipeline._is_generic_heading("Job Summary"))
        self.assertTrue(pipeline._is_generic_heading("WE ARE HIRING"))
        self.assertFalse(pipeline._is_generic_heading("Electrical Engineer"))

    def test_fallback_uses_labelled_title_and_organization(self):
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            role, organization, source = pipeline.identify_application(self.LABELLED)
        self.assertEqual(role, "Electrical Engineer")
        self.assertEqual(organization, "Ethiopian Construction Works Corporation")
        self.assertEqual(source, "posting fallback")

    def test_fallback_skips_generic_first_line(self):
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            role, organization, source = pipeline.identify_application(self.GENERIC_HEADING)
        self.assertEqual(role, "Junior Network Administrator")
        self.assertEqual(organization, "Asku PLC")
        self.assertEqual(source, "posting fallback")

    def test_model_identity_wins_when_grounded_in_the_posting(self):
        response = self._model_response(
            "Electrical Engineer", "Ethiopian Construction Works Corporation"
        )
        with patch("urllib.request.urlopen", return_value=response):
            role, organization, source = pipeline.identify_application(self.LABELLED)
        self.assertEqual(role, "Electrical Engineer")
        self.assertEqual(organization, "Ethiopian Construction Works Corporation")
        self.assertEqual(source, "local model")

    def test_local_model_call_disables_reasoning_for_short_json(self):
        response = self._model_response(
            "Electrical Engineer", "Ethiopian Construction Works Corporation"
        )
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            pipeline.identify_application(self.LABELLED)
        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertGreaterEqual(payload["max_tokens"], 300)

    def test_model_role_can_mix_with_fallback_organization(self):
        response = self._model_response("Electrical Engineer", "")
        with patch("urllib.request.urlopen", return_value=response):
            role, organization, source = pipeline.identify_application(self.LABELLED)
        self.assertEqual(role, "Electrical Engineer")
        self.assertEqual(organization, "Ethiopian Construction Works Corporation")
        self.assertEqual(source, "local model + posting fallback")

    def test_archive_files_under_role_and_organization(self):
        root = Path(self._tmp.name)
        letter = root / "cover.md"
        letter.write_text("letter", encoding="utf-8")
        dest = root / "specific"
        patcher = patch.multiple(
            pipeline,
            LETTER=letter,
            LETTER_TEX=root / "missing.tex",
            LETTER_PDF=root / "missing.pdf",
            CV_TEX=root / "missing-cv.tex",
            CV_PDF=root / "missing-cv.pdf",
            SPECIFIC_LETTER_DIR=dest,
            SPECIFIC_CV_DIR=dest,
            SPECIFIC_PDF_DIR=dest,
            VAULT_ROOT=root,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            filed, role, organization, source = pipeline.archive_tailored_outputs(
                self.LABELLED,
                [str(letter)],
                letter_only=True,
            )
        self.assertEqual(role, "Electrical Engineer")
        self.assertEqual(organization, "Ethiopian Construction Works Corporation")
        self.assertEqual(source, "posting fallback")
        expected = dest / "Electrical Engineer — Ethiopian Construction Works Corporation.md"
        self.assertTrue(expected.is_file())
        self.assertEqual(filed, [pipeline.rel(expected)])

    AFRIWORK = """Temporary Product Data Assistants

Data Science & Analytics

Private Client

Addis Ababa, Ethiopia

Work Address
Urael
Job Description

We're looking for 4 junior/fresh graduates for an on-site temporary product catalog project.
"""

    LETTER = """Subject: Application for Product Data Assistant — Dawit Berhan

Dear Hiring Manager,

I am applying for the Product Data Assistant role at Urael. I have hands-on experience identifying products.
"""

    CV_TARGET = """%%  CV_Dawit_Berhan.tex  -  Dawit Berhan
%%  TARGET: Product Data Assistant - Urael
%%  Baseline: CV_electrical_engineering.tex
"""

    def test_posting_without_employer_stays_unknown_until_files_are_read(self):
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            role, organization, source = pipeline.identify_application(self.AFRIWORK)
        self.assertEqual(role, "Temporary Product Data Assistants")
        self.assertEqual(organization, "Unknown organization")
        self.assertEqual(source, "posting fallback")

    def test_archive_uses_cover_letter_employer_when_posting_has_none(self):
        root = Path(self._tmp.name)
        letter = root / "cover.md"
        letter.write_text(self.LETTER, encoding="utf-8")
        dest = root / "specific"
        patcher = patch.multiple(
            pipeline,
            LETTER=letter,
            LETTER_TEX=root / "missing.tex",
            LETTER_PDF=root / "missing.pdf",
            CV_TEX=root / "missing-cv.tex",
            CV_PDF=root / "missing-cv.pdf",
            SPECIFIC_LETTER_DIR=dest,
            SPECIFIC_CV_DIR=dest,
            SPECIFIC_PDF_DIR=dest,
            VAULT_ROOT=root,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            filed, role, organization, source = pipeline.archive_tailored_outputs(
                self.AFRIWORK,
                [str(letter)],
                letter_only=True,
            )
        self.assertEqual(role, "Temporary Product Data Assistants")
        self.assertEqual(organization, "Urael")
        self.assertEqual(source, "generated documents")
        expected = dest / "Temporary Product Data Assistants — Urael.md"
        self.assertTrue(expected.is_file())
        self.assertEqual(filed, [pipeline.rel(expected)])

    def test_identity_from_cv_target_line(self):
        role, organization = pipeline._identity_from_generated_text(self.CV_TARGET)
        self.assertEqual(role, "Product Data Assistant")
        self.assertEqual(organization, "Urael")


class ArtifactFilterPreservationTests(TempWork):
    def test_artifact_buttons_carry_the_active_filters(self):
        filters = web._filter_inputs("active", "data", "Alpha", "2026-11-20")
        html = web._artifact_action_items(
            ["15 - Career & Portfolio/documents/CV/specific/x.pdf"],
            "tok",
            "/job/5/open-artifact",
            filters=filters,
        )
        self.assertEqual(html.count('name="view" value="active"'), 2)
        self.assertEqual(html.count('name="q" value="data"'), 2)
        self.assertEqual(html.count('name="channel" value="Alpha"'), 2)
        self.assertEqual(html.count('name="filter_deadline" value="2026-11-20"'), 2)

    def test_open_artifact_redirect_keeps_the_filters(self):
        root = Path(self._tmp.name)
        artifact = root / "letter.pdf"
        artifact.write_bytes(b"x")
        row = {"id": 5, "chat_id": -1, "message_id": 2}

        class FakeHandler:
            def _row(self, row_id):
                return row if str(row_id) == "5" else None

            def _json(self, code, payload):
                self.code, self.payload = code, payload

            def _resolve_artifact_path(self, relative, token):
                return artifact

            def _launch_artifact(self, target, action, token):
                return True

        fake = FakeHandler()
        with patch.object(
            pipeline, "entry_for", return_value={"artifacts": ["letter.pdf"]}
        ):
            web.ReviewHandler._open_saved_artifact(
                fake,
                "/job/5/open-artifact",
                {
                    "path": "letter.pdf",
                    "action": "file",
                    "view": "active",
                    "q": "data",
                    "channel": "Alpha",
                    "filter_deadline": "2026-11-20",
                },
                "tok",
            )
        self.assertEqual(fake.code, 200)
        self.assertTrue(fake.payload["ok"])
        redirect = fake.payload["redirect"]
        self.assertTrue(redirect.startswith("/?"), redirect)
        self.assertIn("view=active", redirect)
        self.assertIn("q=data", redirect)
        self.assertIn("channel=Alpha", redirect)
        self.assertIn("deadline=2026-11-20", redirect)
        self.assertIn("id=5", redirect)


class ScrollRestoreTests(unittest.TestCase):
    def test_user_scroll_cancels_pending_restores(self):
        script = web.SCRIPT
        self.assertIn("cancelPendingScroll", script)
        self.assertIn(
            '["wheel", "touchstart", "touchmove", "pointerdown", "mousedown", "keydown"]',
            script,
        )
        self.assertNotIn("[0, 100, 300, 750, 1400]", script)

    def test_loading_post_text_compensates_growth_above_viewport(self):
        script = web.SCRIPT
        self.assertIn("getBoundingClientRect().bottom < 0", script)
        self.assertIn("window.scrollBy(0, grew)", script)

    def test_sidebar_reveals_the_selected_job(self):
        script = web.SCRIPT
        self.assertIn("revealCurrentSidebarJob", script)
        self.assertIn(".job-list .queue li.current", script)
        self.assertIn("jobList.scrollTop", script)

    def test_sidebar_keeps_its_scroll_and_leaves_visible_jobs_alone(self):
        script = web.SCRIPT
        # The list is rebuilt on every swap, so its scrollTop has to be
        # remembered instead of starting from 0 (which pinned the selected
        # job to the bottom edge even when it was already visible).
        self.assertIn("sidebarScroll", script)
        self.assertIn("jobList.scrollTop = sidebarScroll.top", script)
        self.assertIn("sidebarScroll.top = jobList.scrollTop", script)
        self.assertIn("itemRect.top >= listRect.top + margin", script)
        # Moving down reveals at the bottom edge, moving up at the top edge.
        self.assertIn("jobList.scrollTop += itemRect.bottom - (listRect.bottom - margin)", script)
        self.assertIn("jobList.scrollTop -= (listRect.top + margin) - itemRect.top", script)


class ActionNavigateNextTests(unittest.TestCase):
    """Actions that remove a job from the current view advance to the next one."""

    class FakeHandler:
        _queue = web.ReviewHandler._queue
        _view_ids = web.ReviewHandler._view_ids
        _neighbor_from_ids = staticmethod(web.ReviewHandler._neighbor_from_ids)
        _stay_or_next = web.ReviewHandler._stay_or_next

        def __init__(self, database, rows):
            self.database = database
            self.rows = rows

        def _row(self, row_id):
            for row in self.rows:
                if str(row["id"]) == str(row_id):
                    return row
            return None

        def _store(self):
            return Store(self.database)

        def _json(self, code, payload):
            self.code, self.payload = code, payload

    def _seed(self, tmp, count, *, deadline="", focus=False):
        database = Path(tmp) / "jobs.sqlite3"
        with Store(database) as store:
            for index in range(1, count + 1):
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=index,
                    message_date=None, matched=[], mode="copy", link=None,
                )
            rows = [dict(row) for row in store.review_jobs()]
            for row in rows:
                if deadline:
                    store.update_deadline(row["chat_id"], row["message_id"], deadline)
                if focus:
                    store.set_focus(row["chat_id"], row["message_id"], True)
            if focus:
                rows = [dict(row) for row in store.focus_jobs()]
            else:
                rows = [dict(row) for row in store.review_jobs()]
        return database, rows

    @staticmethod
    def _redirect_id(redirect):
        from urllib.parse import parse_qs, urlparse

        params = parse_qs(urlparse(redirect).query)
        values = params.get("id")
        return int(values[0]) if values else None

    def test_mark_in_person_advances_to_the_next_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 3)
            first, second = rows[0], rows[1]
            fake = self.FakeHandler(database, rows)
            web.ReviewHandler._action(
                fake,
                f"/job/{first['id']}/action",
                {
                    "view": "active", "q": "", "channel": "",
                    "filter_deadline": "", "action": "set_in_person",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            self.assertEqual(self._redirect_id(fake.payload["redirect"]), int(second["id"]))

    def test_mark_in_person_keeps_the_tailored_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 2)
            target = rows[0]
            fake = self.FakeHandler(database, rows)
            with patch.object(web, "_clean_job_generated_files") as clean:
                web.ReviewHandler._action(
                    fake,
                    f"/job/{target['id']}/action",
                    {
                        "view": "active", "q": "", "channel": "",
                        "filter_deadline": "", "action": "set_in_person",
                    },
                    "tok",
                )
            self.assertEqual(fake.code, 200)
            clean.assert_not_called()

    def test_mark_in_person_on_last_card_steps_back_instead_of_restarting(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 3)
            last, previous = rows[-1], rows[-2]
            fake = self.FakeHandler(database, rows)
            web.ReviewHandler._action(
                fake,
                f"/job/{last['id']}/action",
                {
                    "view": "active", "q": "", "channel": "",
                    "filter_deadline": "", "action": "set_in_person",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            self.assertEqual(self._redirect_id(fake.payload["redirect"]), int(previous["id"]))

    def test_mark_online_from_in_person_page_returns_to_in_person_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 2)
            target = rows[0]
            fake = self.FakeHandler(database, rows)
            web.ReviewHandler._action(
                fake,
                f"/job/{target['id']}/action",
                {
                    "view": "in_person", "return_view": "in_person",
                    "action": "set_online",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            self.assertTrue(fake.payload["redirect"].startswith("/in-person?"))

    def test_mark_in_person_applied_removes_it_from_the_in_person_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 2)
            target = rows[0]
            with Store(database) as store:
                store.set_apply_mode(target["chat_id"], target["message_id"], "in_person")
            fake = self.FakeHandler(database, rows)
            web.ReviewHandler._action(
                fake,
                f"/job/{target['id']}/action",
                {
                    "view": "in_person", "return_view": "in_person",
                    "action": "in_person_applied",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            self.assertTrue(fake.payload["redirect"].startswith("/in-person?"))
            with Store(database) as store:
                self.assertEqual(store.in_person_jobs(), [])
                row = store.find_saved(target["chat_id"], target["message_id"])
                self.assertIsNotNone(row["in_person_applied_at"])
                self.assertIsNotNone(row["archived_at"])

    def test_also_in_person_keeps_the_online_mode_and_lists_it_in_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 2)
            target = rows[0]
            with Store(database) as store:
                store.set_apply_details(
                    target["chat_id"], target["message_id"], "email",
                    email="hr@example.com",
                )
            fake = self.FakeHandler(database, rows)
            web.ReviewHandler._action(
                fake,
                f"/job/{target['id']}/action",
                {
                    "view": "active", "q": "", "channel": "",
                    "filter_deadline": "", "action": "also_in_person",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            with Store(database) as store:
                row = store.find_saved(target["chat_id"], target["message_id"])
                self.assertEqual(row["apply_mode"], "email")
                self.assertEqual(row["in_person"], 1)
                in_person_ids = {int(item["id"]) for item in store.in_person_jobs()}
                self.assertEqual(in_person_ids, {int(target["id"])})
                ready_ids = {int(item["id"]) for item in store.ready_to_apply_jobs()}
                self.assertIn(int(target["id"]), ready_ids)

    def test_clear_in_person_keeps_the_online_method(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 2)
            target = rows[0]
            with Store(database) as store:
                store.set_apply_details(
                    target["chat_id"], target["message_id"], "email",
                    email="hr@example.com",
                )
                store.set_in_person_flag(target["chat_id"], target["message_id"], True)
            fake = self.FakeHandler(database, rows)
            web.ReviewHandler._action(
                fake,
                f"/job/{target['id']}/action",
                {
                    "view": "in_person", "return_view": "in_person",
                    "action": "clear_in_person",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            with Store(database) as store:
                row = store.find_saved(target["chat_id"], target["message_id"])
                self.assertEqual(row["apply_mode"], "email")
                self.assertEqual(row["in_person"], 0)
                self.assertEqual(store.in_person_jobs(), [])

    def test_clear_in_person_on_in_person_only_job_switches_to_online(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 2)
            target = rows[0]
            with Store(database) as store:
                store.set_apply_mode(target["chat_id"], target["message_id"], "in_person")
            fake = self.FakeHandler(database, rows)
            web.ReviewHandler._action(
                fake,
                f"/job/{target['id']}/action",
                {
                    "view": "in_person", "return_view": "in_person",
                    "action": "clear_in_person",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            with Store(database) as store:
                row = store.find_saved(target["chat_id"], target["message_id"])
                self.assertEqual(row["apply_mode"], "online")
                self.assertEqual(row["in_person"], 0)
                self.assertEqual(store.in_person_jobs(), [])

    def test_include_tailored_filter_survives_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 2)
            first = rows[0]
            fake = self.FakeHandler(database, rows)
            web.ReviewHandler._action(
                fake,
                f"/job/{first['id']}/action",
                {
                    "view": "active", "q": "", "channel": "",
                    "filter_deadline": "", "filter_include_tailored": "1",
                    "action": "set_in_person",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            self.assertIn("include_tailored=1", fake.payload["redirect"])

    def test_deadline_change_out_of_the_deadline_filter_advances(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 3, deadline="2026-11-20")
            first, second = rows[0], rows[1]
            fake = self.FakeHandler(database, rows)
            web.ReviewHandler._action(
                fake,
                f"/job/{first['id']}/action",
                {
                    "view": "active", "q": "", "channel": "",
                    "filter_deadline": "2026-11-20",
                    "action": "set_deadline", "deadline": "2026-12-01",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            self.assertEqual(self._redirect_id(fake.payload["redirect"]), int(second["id"]))

    def test_removing_from_focus_advances_to_the_next_focused_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed(tmp, 3, focus=True)
            first, second = rows[0], rows[1]
            fake = self.FakeHandler(database, rows)
            web.ReviewHandler._action(
                fake,
                f"/job/{first['id']}/action",
                {"view": "focus", "action": "toggle_focus"},
                "tok",
            )
            self.assertEqual(fake.code, 200)
            redirect = fake.payload["redirect"]
            self.assertIn("view=focus", redirect)
            self.assertEqual(self._redirect_id(redirect), int(second["id"]))


class TrashSimilarUndoTests(TempWork):
    """Pressing d (Trash all similar) must be undoable as one group."""

    POST_TEXT = (
        "Senior Python Developer at Acme Corp. Requirements: Python, FastAPI and "
        "PostgreSQL. Apply with your CV before the deadline."
    )

    class FakeHandler:
        _queue = web.ReviewHandler._queue
        _view_ids = web.ReviewHandler._view_ids
        _neighbor_from_ids = staticmethod(web.ReviewHandler._neighbor_from_ids)
        _stay_or_next = web.ReviewHandler._stay_or_next

        def __init__(self, database):
            self.database = database

        def _row(self, row_id):
            with Store(self.database) as store:
                try:
                    return store.get_retained(int(row_id))
                except ValueError:
                    return None

        def _store(self):
            return Store(self.database)

        def _json(self, code, payload):
            self.code, self.payload = code, payload

        def _error_page(self, code, message, token):
            self.code, self.payload = code, {"error": message}

    def _seed_group(self, tmp, count=3):
        database = Path(tmp) / "jobs.sqlite3"
        with Store(database) as store:
            for index in range(1, count + 1):
                store.record_saved(
                    chat_id=-1, chat_title="Alpha", message_id=index,
                    message_date=None, matched=[], mode="copy", link=None,
                )
                store.record_scan_audit(
                    chat_id=-1, chat_title="Alpha", message_id=index,
                    message_date=None, text=self.POST_TEXT, link=None,
                    decision="INCLUDE", reason="test", matched_rules=[],
                )
            rows = [dict(row) for row in store.review_jobs()]
        return database, rows

    @staticmethod
    def _query_value(redirect, key):
        from urllib.parse import parse_qs, urlparse

        values = parse_qs(urlparse(redirect).query).get(key)
        return values[0] if values else ""

    def test_parse_undo_ids_accepts_a_single_id_or_a_group_list(self):
        self.assertEqual(web._parse_undo_ids("7"), [7])
        self.assertEqual(web._parse_undo_ids("3,1,2,2"), [3, 1, 2])
        self.assertEqual(web._parse_undo_ids(""), [])
        self.assertEqual(web._parse_undo_ids("x,,0,-2"), [])

    def test_trash_all_similar_offers_an_undo_for_the_whole_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed_group(tmp, 3)
            first = rows[0]
            fake = self.FakeHandler(database)
            web.ReviewHandler._action(
                fake,
                f"/job/{first['id']}/action",
                {"view": "active", "q": "", "channel": "", "filter_deadline": "", "action": "trash_similar"},
                "tok",
            )
            self.assertEqual(fake.code, 200)
            with Store(database) as store:
                self.assertEqual(store.count_trashed(), 3)
                self.assertEqual(store.count_saved(), 0)
            undo = self._query_value(fake.payload["redirect"], "undo")
            self.assertEqual(
                sorted(int(part) for part in undo.split(",")),
                sorted(int(row["id"]) for row in rows),
            )

    def test_undo_of_a_group_trash_restores_every_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed_group(tmp, 3)
            first = rows[0]
            fake = self.FakeHandler(database)
            web.ReviewHandler._action(
                fake,
                f"/job/{first['id']}/action",
                {"view": "active", "q": "", "channel": "", "filter_deadline": "", "action": "trash_similar"},
                "tok",
            )
            undo = self._query_value(fake.payload["redirect"], "undo")
            undo_ids = [int(part) for part in undo.split(",")]
            fake = self.FakeHandler(database)
            web.ReviewHandler._action(
                fake,
                f"/job/{undo_ids[0]}/action",
                {
                    "view": "active", "q": "", "channel": "", "filter_deadline": "",
                    "action": "undo_trash", "undo_ids": undo,
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            with Store(database) as store:
                self.assertEqual(store.count_trashed(), 0)
                self.assertEqual(store.count_saved(), 3)
                restored_ids = sorted(int(row["id"]) for row in store.review_jobs())
            self.assertEqual(restored_ids, sorted(int(row["id"]) for row in rows))

    def test_deadline_update_from_no_deadline_applies_to_all_similar(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed_group(tmp, 3)
            first = rows[0]
            fake = self.FakeHandler(database)
            web.ReviewHandler._action(
                fake,
                f"/job/{first['id']}/action",
                {
                    "view": "active", "q": "", "channel": "",
                    "filter_deadline": web.NO_DEADLINE,
                    "action": "set_deadline", "deadline": "2026-12-15",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            with Store(database) as store:
                for row in rows:
                    updated = store.find_saved(row["chat_id"], row["message_id"])
                    self.assertEqual(updated["deadline"], "2026-12-15")
            self.assertIn("3 similar posts", fake.payload["msg"])

    def test_undo_of_a_single_trash_still_restores_one_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed_group(tmp, 2)
            first = rows[0]
            fake = self.FakeHandler(database)
            web.ReviewHandler._action(
                fake,
                f"/job/{first['id']}/action",
                {"view": "active", "q": "", "channel": "", "filter_deadline": "", "action": "delete"},
                "tok",
            )
            self.assertEqual(fake.code, 200)
            undo = self._query_value(fake.payload["redirect"], "undo")
            self.assertEqual(undo, str(first["id"]))
            with Store(database) as store:
                self.assertEqual(store.count_trashed(), 1)
            fake = self.FakeHandler(database)
            web.ReviewHandler._action(
                fake,
                f"/job/{first['id']}/action",
                {"view": "active", "q": "", "channel": "", "filter_deadline": "", "action": "undo_trash"},
                "tok",
            )
            self.assertEqual(fake.code, 200)
            with Store(database) as store:
                self.assertEqual(store.count_trashed(), 0)
                self.assertEqual(store.count_saved(), 2)


    def test_trash_from_ready_to_apply_returns_to_that_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed_group(tmp, 2)
            target = rows[0]
            fake = self.FakeHandler(database)
            web.ReviewHandler._action(
                fake,
                f"/job/{target['id']}/action",
                {
                    "view": "ready_to_apply", "return_view": "ready_to_apply",
                    "q": "", "channel": "", "filter_deadline": "",
                    "action": "delete",
                },
                "tok",
            )
            self.assertEqual(fake.code, 200)
            redirect = fake.payload["redirect"]
            self.assertTrue(redirect.startswith("/ready-to-apply?"))
            self.assertIn("Moved to Trash", self._query_value(redirect, "msg"))
            with Store(database) as store:
                self.assertEqual(store.count_trashed(), 1)
                self.assertEqual(store.count_saved(), 1)

    def test_trash_from_in_person_returns_to_that_list_and_cleans_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            database, rows = self._seed_group(tmp, 2)
            target = rows[0]
            with Store(database) as store:
                store.set_apply_mode(target["chat_id"], target["message_id"], "in_person")
            fake = self.FakeHandler(database)
            with patch.object(
                web, "_clean_job_generated_files", return_value=["old.pdf"]
            ) as clean:
                web.ReviewHandler._action(
                    fake,
                    f"/job/{target['id']}/action",
                    {
                        "view": "in_person", "return_view": "in_person",
                        "q": "", "channel": "", "filter_deadline": "",
                        "action": "delete",
                    },
                    "tok",
                )
            self.assertEqual(fake.code, 200)
            redirect = fake.payload["redirect"]
            self.assertTrue(redirect.startswith("/in-person?"))
            msg = self._query_value(redirect, "msg")
            self.assertIn("Moved to Trash", msg)
            self.assertIn("Removed 1 generated file(s)", msg)
            clean.assert_called_once()
            with Store(database) as store:
                self.assertEqual(store.count_trashed(), 1)
                self.assertEqual(store.count_in_person(), 0)


class TrashPaginationTests(TempWork):
    """Trash queue should window results instead of loading everything at once."""

    def test_trash_jobs_limits_and_offsets(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "jobs.sqlite3"
            with Store(database) as store:
                for index in range(1, 12):
                    store.record_saved(
                        chat_id=-1, chat_title="Alpha", message_id=index,
                        message_date=None, matched=[], mode="copy", link=None,
                    )
                # Mark all as trashed directly in the database
                store._conn.execute(
                    "UPDATE saved_messages SET deleted_at = '2026-12-01T00:00:00'"
                )
                store._conn.commit()
                # First page of 5
                first = store.trash_jobs(limit=5, offset=0)
                self.assertEqual(len(first), 5)
                # Second page of 5
                second = store.trash_jobs(limit=5, offset=5)
                self.assertEqual(len(second), 5)
                # Third page has only 1 (offset 10 of 11 items)
                third = store.trash_jobs(limit=5, offset=10)
                self.assertEqual(len(third), 1)
                # No limit returns all
                all_rows = store.trash_jobs()
                self.assertEqual(len(all_rows), 11)
                # Ordering: newest deletion first, then id desc
                ids = [int(r["id"]) for r in all_rows]
                self.assertEqual(ids, sorted(ids, reverse=True))

    def test_render_review_trash_shows_pagination(self):
        row = {"id": 1, "chat_id": -1, "message_id": 1, "chat_title": "Alpha",
               "deadline": None, "message_date": None, "matched": [],
               "apply_mode": None, "_similar_ids": [1]}
        page = web.render_review(
            row,
            token="tok",
            view="trash",
            query="",
            channel="",
            deadline="",
            today="2026-12-01",
            index=1,
            total=1,
            upcoming=[],
            previous_id=None,
            jobs=[],
            entry={},
            posting="",
            telegram_text="",
            telegram_text_status="done",
            telegram_text_url="",
            auto_open=False,
            channels=[],
            total_saved=0,
            total_archived=0,
            total_trashed=1200,
            page=2,
            page_size=500,
            total_pages=3,
        ).decode("utf-8")
        self.assertIn("Page 2 of 3", page)
        self.assertIn("1200 trashed total", page)
        self.assertIn("Prev page", page)
        self.assertIn("Next page", page)

    def test_render_review_trash_hides_pagination_when_one_page(self):
        row = {"id": 1, "chat_id": -1, "message_id": 1, "chat_title": "Alpha",
               "deadline": None, "message_date": None, "matched": [],
               "apply_mode": None, "_similar_ids": [1]}
        page = web.render_review(
            row,
            token="tok",
            view="trash",
            query="",
            channel="",
            deadline="",
            today="2026-12-01",
            index=1,
            total=1,
            upcoming=[],
            previous_id=None,
            jobs=[],
            entry={},
            posting="",
            telegram_text="",
            telegram_text_status="done",
            telegram_text_url="",
            auto_open=False,
            channels=[],
            total_saved=0,
            total_archived=0,
            total_trashed=100,
            page=1,
            page_size=500,
            total_pages=1,
        ).decode("utf-8")
        self.assertNotIn("Page 1 of 1", page)

    def test_render_review_undoes_a_group_in_one_button(self):
        page = web.render_review(
            None,
            token="tok",
            view="active",
            query="",
            channel="",
            deadline="",
            today="2026-12-01",
            index=0,
            total=0,
            upcoming=[],
            previous_id=None,
            jobs=[],
            entry={},
            posting="",
            telegram_text="",
            telegram_text_status="done",
            telegram_text_url="",
            auto_open=False,
            channels=[],
            total_saved=0,
            total_archived=0,
            total_trashed=0,
            undo_id="4,5,6",
        ).decode("utf-8")
        self.assertIn("Undo trash of 3 posts (u)", page)
        self.assertIn('name="undo_ids" value="4,5,6"', page)
        self.assertIn('action="/job/4/action"', page)

    def test_render_review_single_undo_button_is_unchanged(self):
        page = web.render_review(
            None,
            token="tok",
            view="active",
            query="",
            channel="",
            deadline="",
            today="2026-12-01",
            index=0,
            total=0,
            upcoming=[],
            previous_id=None,
            jobs=[],
            entry={},
            posting="",
            telegram_text="",
            telegram_text_status="done",
            telegram_text_url="",
            auto_open=False,
            channels=[],
            total_saved=0,
            total_archived=0,
            total_trashed=0,
            undo_id="7",
        ).decode("utf-8")
        self.assertIn("Undo trash (u)", page)
        self.assertNotIn('name="undo_ids"', page)
        self.assertIn('action="/job/7/action"', page)


class TailoredFilterTests(TempWork):
    """Active hides jobs whose tailored files already exist by default."""

    class FakeHandler:
        _queue = web.ReviewHandler._queue

        def __init__(self, database):
            self.database = database

        def _store(self):
            return Store(self.database)

    def _seed(self):
        database = Path(self._tmp.name) / "jobs.sqlite3"
        with Store(database) as store:
            for index in (1, 2):
                store.record_saved(
                    chat_id=-1, chat_title="A", message_id=index,
                    message_date=None, matched=[], mode="copy", link=None,
                )
            rows = [dict(row) for row in store.review_jobs()]
        artifact = Path(self._tmp.name) / "tailored.pdf"
        artifact.write_bytes(b"%PDF-1.4")
        return database, rows, artifact

    def test_active_hides_tailored_jobs_by_default_and_include_shows_them(self):
        database, rows, artifact = self._seed()
        tailored = {pipeline.state_key(rows[0]): {"artifacts": [str(artifact)]}}
        fake = self.FakeHandler(database)
        with patch.object(pipeline, "load_state", return_value=tailored):
            hidden, *_ = web.ReviewHandler._queue(
                fake, "active", "", "", include_tailored=False
            )
            shown, *_ = web.ReviewHandler._queue(
                fake, "active", "", "", include_tailored=True
            )
        self.assertEqual([int(row["id"]) for row in hidden], [int(rows[1]["id"])])
        self.assertEqual(
            [int(row["id"]) for row in shown],
            [int(rows[0]["id"]), int(rows[1]["id"])],
        )

    def test_missing_tailored_file_is_not_hidden(self):
        database, rows, artifact = self._seed()
        artifact.unlink()
        tailored = {pipeline.state_key(rows[0]): {"artifacts": [str(artifact)]}}
        fake = self.FakeHandler(database)
        with patch.object(pipeline, "load_state", return_value=tailored):
            visible, *_ = web.ReviewHandler._queue(
                fake, "active", "", "", include_tailored=False
            )
        self.assertEqual(
            [int(row["id"]) for row in visible],
            [int(rows[0]["id"]), int(rows[1]["id"])],
        )

    def test_opening_a_tailored_job_enables_include_filter(self):
        _database, rows, artifact = self._seed()
        row = rows[0]

        class Fake:
            captured = None

            def _row(self, row_id):
                return row if str(row_id) == str(row["id"]) else None

            def _review_page(self, token, **kwargs):
                self.captured = kwargs

        fake = Fake()
        with patch.object(
            pipeline, "entry_for", return_value={"artifacts": [str(artifact)]}
        ):
            web.ReviewHandler._review(
                fake, {"view": "active", "id": str(row["id"])}, "tok"
            )
        self.assertTrue(fake.captured["include_tailored"])


class TailoredFilterRenderTests(unittest.TestCase):
    """The filter panel offers an Include tailored toggle that keeps state."""

    def _render(self, **kwargs):
        row = {
            "id": 42, "chat_id": -1001, "message_id": 7,
            "chat_title": "Alpha Jobs", "deadline": None, "message_date": None,
            "matched": "Acme", "link": "https://t.me/alpha/7",
            "apply_mode": None, "_similar_ids": [42],
        }
        return web.render_review(
            row=row, token="test", view="active", query="", channel="",
            deadline="", today="2026-11-25",
            index=1, total=1, upcoming=[], previous_id=None, jobs=[row], entry={},
            posting="", telegram_text="", telegram_text_status="ready",
            telegram_text_url="", auto_open=False, channels=[], total_saved=1,
            total_archived=0, total_trashed=0, similar_count=0, in_person_count=0,
            **kwargs,
        ).decode()

    def test_default_filter_offers_include_tailored_link(self):
        page = self._render()
        self.assertIn("Include tailored", page)
        self.assertIn('aria-pressed="false"', page)
        self.assertIn("include_tailored=1", page)
        self.assertNotIn('name="filter_include_tailored"', page)

    def test_include_tailored_is_active_and_preserved_in_forms(self):
        page = self._render(include_tailored=True)
        self.assertIn('aria-pressed="true"', page)
        self.assertIn('name="include_tailored" value="1"', page)
        self.assertGreaterEqual(page.count('name="filter_include_tailored" value="1"'), 2)


class CombinePrintPdfTests(unittest.TestCase):
    """In-person jobs can combine cover letter, CV and credentials for printing."""

    class FakeHandler:
        def __init__(self, row):
            self.row = row
            self.code = None
            self.payload = None
            self.server = SimpleNamespace(last_postings={})

        def _row(self, row_id):
            return self.row if str(row_id) == "5" else None

        def _json(self, code, payload):
            self.code, self.payload = code, payload

    def test_combine_print_saves_role_and_org_named_pdf_in_correct_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault = root / "vault"
            cv_dir = vault / "CV" / "specific"
            letter_dir = vault / "CoverLetters" / "specific"
            cv_dir.mkdir(parents=True)
            letter_dir.mkdir(parents=True)
            stem = "Product Data Assistant — Urael"
            cv_tex = cv_dir / f"{stem}.tex"
            cv_pdf = cv_dir / f"{stem}.pdf"
            letter_tex = letter_dir / f"{stem} (PDF letter).tex"
            letter_pdf = letter_dir / f"{stem} (PDF letter).pdf"
            cv_tex.write_text(f"%% TARGET: Product Data Assistant - Urael\n", encoding="utf-8")
            letter_tex.write_text("cover letter", encoding="utf-8")
            cv_pdf.write_bytes(b"%PDF-cv")
            letter_pdf.write_bytes(b"%PDF-letter")
            artifacts = [
                letter_tex.relative_to(vault).as_posix(),
                letter_pdf.relative_to(vault).as_posix(),
                cv_tex.relative_to(vault).as_posix(),
                cv_pdf.relative_to(vault).as_posix(),
            ]
            tailored = root / "Desktop" / "tailored"
            tailored.mkdir(parents=True)
            credentials = tailored / "Credentials_Dawit_Berhan.pdf"
            credentials.write_bytes(b"%PDF-credentials")

            captured = {}

            def fake_combine(paths, out_path):
                captured["paths"] = [Path(p).name for p in paths]
                captured["out"] = Path(out_path)
                Path(out_path).write_bytes(b"%PDF-combined")
                return True

            row = {"id": 5, "chat_id": -1, "message_id": 2}
            fake = self.FakeHandler(row)
            with patch.object(pipeline, "VAULT_ROOT", vault), patch.object(
                pipeline, "entry_for", return_value={"artifacts": artifacts}
            ), patch.object(pipeline.Path, "home", return_value=root), patch.object(
                web, "_combine_pdfs", side_effect=fake_combine
            ):
                web.ReviewHandler._action(
                    fake,
                    "/job/5/action",
                    {
                        "view": "in_person", "return_view": "in_person",
                        "action": "combine_print",
                    },
                    "tok",
                )
            self.assertEqual(fake.code, 200)
            self.assertTrue(fake.payload["ok"])
            self.assertEqual(
                captured["paths"],
                [
                    "cover_letter_dawit_berhan.pdf",
                    "cv_dawit_berhan.pdf",
                    "Credentials_Dawit_Berhan.pdf",
                ],
            )
            self.assertEqual(captured["out"].name, f"{stem}.pdf")
            self.assertEqual(captured["out"].parent, tailored)
            self.assertTrue(captured["out"].is_file())
            self.assertIn(str(captured["out"]), fake.payload["msg"])


class ParallelQueueTests(unittest.TestCase):
    """Tailor (cloud) and job-note (local) runs must not serialize each other."""

    def test_console_capture_sinks_are_per_thread(self):
        from jobsaver import console

        sink_a: list[str] = []
        sink_b: list[str] = []
        barrier = threading.Barrier(2, timeout=5)

        def worker(items: list[str], text: str) -> None:
            previous = console.set_sink(lambda *args, **kwargs: items.append(str(args[0])))
            try:
                barrier.wait()
                for _ in range(20):
                    console.safe_print(text)
            finally:
                console.reset_sink(previous)

        with patch("builtins.print"):
            threads = [
                threading.Thread(target=worker, args=(sink_a, "tailor")),
                threading.Thread(target=worker, args=(sink_b, "note")),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
        self.assertEqual(sink_a, ["tailor"] * 20)
        self.assertEqual(sink_b, ["note"] * 20)

    def test_tailor_and_note_runs_can_run_at_the_same_time(self):
        entered = threading.Barrier(2, timeout=5)
        errors: list[BaseException] = []

        def fake_locked(config, run, row, body, action, *args, **kwargs):
            entered.wait()

        def launch(action: str) -> None:
            run = web._Run(action, None)
            try:
                web._run_agent(SimpleNamespace(), run, None, "posting", action)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with patch.object(web, "_run_agent_locked", side_effect=fake_locked):
            threads = [
                threading.Thread(target=launch, args=("tailor",)),
                threading.Thread(target=launch, args=("note",)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
        # Both workers must reach the barrier together; a shared global lock
        # would time it out and surface a BrokenBarrierError here.
        self.assertEqual(errors, [])

    def test_note_queue_promotes_while_tailor_queue_is_busy(self):
        server = web.ReviewServer.__new__(web.ReviewServer)
        server.runs = {}
        server.tailor_queue = []
        server.note_queue = []
        server.active_tailor_run = "busy-tailor"
        server.active_note_run = None
        note = web._Run("note", 2)
        note.action = "note"
        note.task = {"action": "note"}
        server.runs[note.id] = note
        server.note_queue.append(note.id)
        with patch.object(web.time, "monotonic", return_value=1.0):
            promoted = web._promote_queue_locked(server, "note")
        self.assertIsNotNone(promoted)
        self.assertIs(promoted[0], note)
        self.assertEqual(server.active_note_run, note.id)
        self.assertIsNone(web._promote_queue_locked(server, "tailor"))

    def test_artifact_snapshot_scopes_keep_tailor_and_note_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            notes = root / "notes"
            notes.mkdir()
            note = notes / "job.md"
            note.write_text("x", encoding="utf-8")
            letter = root / "letter.tex"
            letter.write_text("x", encoding="utf-8")
            with patch.object(pipeline, "LETTER", letter), patch.object(
                pipeline, "LETTER_TEX", root / "missing-1"
            ), patch.object(
                pipeline, "LETTER_PDF", root / "missing-2"
            ), patch.object(
                pipeline, "CV_TEX", root / "missing-3"
            ), patch.object(
                pipeline, "CV_PDF", root / "missing-4"
            ), patch.object(
                pipeline, "NOTES_DIR", notes
            ):
                tailor_files = pipeline.snapshot_artifacts("tailor")
                note_files = pipeline.snapshot_artifacts("note")
        self.assertIn(letter, tailor_files)
        self.assertNotIn(note, tailor_files)
        self.assertIn(note, note_files)
        self.assertNotIn(letter, note_files)


class MultiPositionStateTests(TempWork):
    """Per-position state keys under one saved post."""

    def test_position_state_key_keeps_position_one_as_parent(self):
        key = pipeline.state_key({"chat_id": -1001, "message_id": 7})
        self.assertEqual(pipeline.position_state_key(key, 1), key)
        self.assertEqual(pipeline.position_state_key(key, 2), key + "#pos-2")
        self.assertEqual(pipeline.base_state_key(key + "#pos-3"), key)

    def test_add_position_creates_child_entry_and_bumps_count(self):
        key = pipeline.state_key({"chat_id": -1001, "message_id": 7})
        child1, n1 = pipeline.add_position(key)
        self.assertEqual(n1, 2)
        self.assertEqual(child1, key + "#pos-2")
        state = pipeline.load_state()
        self.assertEqual(state[key]["position_count"], 2)
        self.assertEqual(state[child1]["artifacts"], [])
        child2, n2 = pipeline.add_position(key)
        self.assertEqual(n2, 3)
        self.assertEqual(child2, key + "#pos-3")
        state = pipeline.load_state()
        self.assertEqual(state[key]["position_count"], 3)

    def test_position_entries_lists_all_positions(self):
        key = pipeline.state_key({"chat_id": -1001, "message_id": 7})
        pipeline.add_position(key)
        pipeline.add_position(key)
        entries = pipeline.position_entries(key)
        self.assertEqual([number for number, _k, _e in entries], [1, 2, 3])
        self.assertEqual(entries[0][1], key)


class MultiPositionRenderTests(TempWork):
    """The review page renders one posting editor per position."""

    def test_review_renders_one_editor_per_position(self):
        row = {
            "id": 42, "chat_id": -1001, "message_id": 7,
            "chat_title": "Alpha Jobs", "deadline": None, "message_date": None,
            "matched": "Acme", "link": "https://t.me/alpha/7",
        }
        key = pipeline.state_key(row)
        pipeline.add_position(key)
        try:
            page = web.render_review(
                row=row, token="test", view="active", query="", channel="",
                deadline="", today="2026-11-25",
                index=1, total=1, upcoming=[], previous_id=None, jobs=[row], entry={},
                posting="", telegram_text="", telegram_text_status="ready",
                telegram_text_url="", auto_open=False, channels=[], total_saved=1,
                total_archived=0, total_trashed=0,
            ).decode()
        finally:
            pipeline.record(key, position_count=1)
        self.assertEqual(page.count("<textarea"), 2)
        self.assertIn('id="position-1"', page)
        self.assertIn('id="position-2"', page)
        self.assertIn("Add another position", page)


class MultiPositionReadyTests(TempWork):
    """Ready to apply / in person use per-position artifacts."""

    def test_ready_position_detects_artifacts_in_non_primary_position(self):
        root = Path(self._tmp.name)
        doc = root / "cv.pdf"
        doc.write_bytes(b"%PDF-1.4")
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": "email",
            "apply_email": "hr@example.com", "matched": "Engineer",
            "archived_at": None,
        }
        key = pipeline.state_key(row)
        pipeline.record(key, artifacts=[], tailored=False)
        child_key = pipeline.position_state_key(key, 2)
        pipeline.record(child_key, artifacts=[str(doc)], tailored=True)
        with patch.object(pipeline, "VAULT_ROOT", root):
            self.assertTrue(web._row_has_ready_position(row))
            self.assertTrue(web._row_has_tailored_position(row))
            self.assertFalse(web._row_all_positions_archived(row))

    def test_all_positions_archived_when_every_position_archived(self):
        key = pipeline.state_key({"chat_id": -1, "message_id": 2})
        pipeline.record(key, archived=True)
        child_key = pipeline.position_state_key(key, 2)
        pipeline.record(child_key, archived=True)
        row = {"chat_id": -1, "message_id": 2}
        self.assertTrue(web._row_all_positions_archived(row))


class MultiPositionRunTests(TempWork):
    """Failed / step-limit tailoring is flagged per position and retryable."""

    def test_tailor_failure_flags_position_failed_and_incomplete(self):
        key = pipeline.state_key({"chat_id": -1001, "message_id": 7})
        row = {"id": 42, "chat_id": -1001, "message_id": 7,
               "chat_title": "Alpha Jobs", "link": "https://t.me/alpha/7"}
        run = web._Run("tailor", row["id"])
        run.position = 2
        run.task = {"row": dict(row), "posting": POSTING, "action": "tailor",
                    "status": "", "applied_date": "", "letter_structure": "",
                    "similar_ids": [], "gen_email_letter": True,
                    "gen_pdf_letter": True, "gen_cv": True, "position": 2,
                    "queue_type": "tailor"}
        failed = pipeline.RunOutcome("agent_tailer", [], 1, 0.1, [])
        failed.output = ["stopped after 25 steps"]
        with patch.object(pipeline, "tailor", return_value=failed), patch.object(
            pipeline, "safe_print", lambda *args, **kwargs: None
        ), patch.object(pipeline, "WORK_DIR", Path(self._tmp.name) / "pipeline"), patch.object(
            pipeline, "STATE_FILE", Path(self._tmp.name) / "state.json"
        ), patch.object(pipeline, "INBOX_DIR", Path(self._tmp.name) / "inbox"):
            web._run_agent_locked(
                SimpleNamespace(database=str(Path(self._tmp.name) / "jobs.sqlite3")),
                run, row, POSTING, "tailor", position=2,
            )
        child_key = pipeline.position_state_key(key, 2)
        entry = pipeline.entry_for(child_key)
        self.assertTrue(entry.get("failed"))
        self.assertTrue(entry.get("incomplete"))
        self.assertEqual(run.status, "failed")

    class _FakeHandler:
        _prepare_agent_run = web.ReviewHandler._prepare_agent_run
        _queue_agent_run = web.ReviewHandler._queue_agent_run
        _launch = web.ReviewHandler._launch

        def __init__(self, row):
            self.row = row
            self.server = SimpleNamespace(
                runs={}, runs_lock=threading.Lock(),
                last_postings={}, tailor_queue=[], note_queue=[],
                active_tailor_run=None, active_note_run=None,
            )
            self.code = None
            self.payload = None

        def _row(self, row_id):
            return self.row if str(row_id) == str(self.row["id"]) else None

        def _store(self):
            return None

        def _json(self, code, payload):
            self.code, self.payload = code, payload

        def _error_page(self, code, message, token):
            self.code, self.message = code, message

    def test_position2_tailor_not_blocked_by_position1_files(self):
        # Position 1 already has tailored files.  Tailoring position 2 must not
        # be blocked by position 1's files: each position has its own key.
        row = {"id": 42, "chat_id": -1001, "message_id": 7,
               "chat_title": "Alpha Jobs", "link": "https://t.me/alpha/7"}
        key = pipeline.state_key(row)
        pipeline.record(
            key, artifacts=["a/Backend Engineer — Acme PLC.pdf"], tailored=True
        )
        fake = self._FakeHandler(row)
        form = {
            "action": "tailor", "posting": "a posting", "view": "active",
            "gen_cv": "on", "position": "2",
        }
        with patch.object(web, "_start_queued_agent") as start:
            web.ReviewHandler._start_run(fake, "/job/42/run", form, "tok")
        self.assertEqual(fake.code, 200)
        # Position 2 has no files of its own, so it must NOT surface the
        # replace/numbered/cancel confirmation.
        self.assertNotEqual(fake.payload["status"], "confirm")
        run = fake.server.runs[fake.payload["run_id"]]
        self.assertEqual(run.position, 2)
        self.assertIn(run.status, {"queued", "running"})

    def test_position2_tailor_triggers_confirm_when_position2_has_files(self):
        # Position 2 itself has tailored files, so tailoring position 2 must
        # surface the replace/numbered/cancel confirmation for position 2 only.
        row = {"id": 42, "chat_id": -1001, "message_id": 7,
               "chat_title": "Alpha Jobs", "link": "https://t.me/alpha/7"}
        key = pipeline.state_key(row)
        child_key = pipeline.position_state_key(key, 2)
        pipeline.record(
            child_key, artifacts=["a/Backend Engineer — Acme PLC.pdf"], tailored=True
        )
        fake = self._FakeHandler(row)
        form = {
            "action": "tailor", "posting": "a posting", "view": "active",
            "gen_cv": "on", "position": "2",
        }
        with patch.object(
            pipeline, "find_tailored_files",
            return_value=(["a/Backend Engineer — Acme PLC.pdf"], "Backend Engineer", "Acme PLC"),
        ):
            web.ReviewHandler._start_run(fake, "/job/42/run", form, "tok")
        self.assertEqual(fake.code, 200)
        self.assertEqual(fake.payload["status"], "confirm")
        run = fake.server.runs[fake.payload["run_id"]]
        self.assertEqual(run.position, 2)
        self.assertEqual(run.status, "confirm")
        self.assertEqual(run.tailored_files, ["a/Backend Engineer — Acme PLC.pdf"])


class ActiveRunsPageTests(unittest.TestCase):
    """The /runs page lists running/queued runs with cancel buttons."""

    def test_runs_page_shows_no_active_runs(self):
        body = web.render_runs(token="tok", runs=[])
        self.assertIn("No tailoring or note runs", body.decode())
        self.assertIn("Back to the review", body.decode())

    def test_runs_page_lists_running_and_queued_runs(self):
        running = web._Run("tailor", 42)
        running.status = "running"
        running.position = 1
        running.kind = "tailor"

        queued = web._Run("note", 43)
        queued.status = "queued"
        queued.position = 2
        queued.kind = "note"

        body = web.render_runs(token="tok", runs=[running, queued])
        html = body.decode()
        self.assertIn(">tailor</td>", html)  # position 1 shows no suffix
        self.assertIn("note · position 2", html)
        self.assertIn("running", html)
        self.assertIn("queued", html)
        self.assertIn("/run/", html)  # links to reopen run pages
        self.assertIn("/cancel", html)  # cancel buttons

    def test_runs_route_lists_active_runs(self):
        running = web._Run("tailor", 42)
        running.status = "running"
        running.position = 1
        running.kind = "tailor"

        class FakeHandler:
            def __init__(self):
                self.code = None
                self.body = None
                self.server = SimpleNamespace(
                    runs={"r1": running},
                    runs_lock=threading.Lock(),
                )
            def _send(self, code, body):
                self.code, self.body = code, body

        fake = FakeHandler()
        web.ReviewHandler._runs(fake, {}, "tok")
        self.assertEqual(fake.code, 200)
        self.assertIn("running", fake.body.decode())


class MultiPositionPreservationTests(TempWork):
    """Each position preserves its own posting, files, and state independently."""

    def test_position2_posting_preserved_independently(self):
        # Position 1 and position 2 each have their own posting text.
        row = {"id": 42, "chat_id": -1001, "message_id": 7,
               "chat_title": "Alpha Jobs", "link": "https://t.me/alpha/7"}
        key = pipeline.state_key(row)
        child_key = pipeline.position_state_key(key, 2)

        # Record position 1's posting under parent key.
        pipeline.record(key, posting="postings/pos1.md", tailored=False)
        # Record position 2's posting under child key.
        pipeline.record(child_key, posting="postings/pos2.md", tailored=False)

        entry = pipeline.entry_for(key)
        child_entry = pipeline.entry_for(child_key)

        self.assertEqual(entry.get("posting"), "postings/pos1.md")
        self.assertEqual(child_entry.get("posting"), "postings/pos2.md")
        self.assertNotEqual(entry.get("posting"), child_entry.get("posting"))

    def test_position_artifacts_preserved_independently(self):
        # Each position's tailored artifacts are stored separately and don't
        # overwrite each other.
        row = {"id": 42, "chat_id": -1001, "message_id": 7,
               "chat_title": "Alpha Jobs", "link": "https://t.me/alpha/7"}
        key = pipeline.state_key(row)
        child_key = pipeline.position_state_key(key, 2)

        pipeline.record(key, artifacts=["pos1_cv.pdf", "pos1_letter.pdf"], tailored=True)
        pipeline.record(child_key, artifacts=["pos2_cv.pdf", "pos2_letter.pdf"], tailored=True)

        entry = pipeline.entry_for(key)
        child_entry = pipeline.entry_for(child_key)

        self.assertEqual(entry.get("artifacts"), ["pos1_cv.pdf", "pos1_letter.pdf"])
        self.assertEqual(child_entry.get("artifacts"), ["pos2_cv.pdf", "pos2_letter.pdf"])

    def test_all_positions_applied_removes_job_post(self):
        # When every position of a multi-position post is marked applied,
        # the whole job post is removed from the active review list.
        key = pipeline.state_key({"chat_id": -1001, "message_id": 7})
        pipeline.add_position(key)  # creates position 2

        # Position 1: applied + archived.
        pipeline.record(key, applied=True, archived=True, archived_at="2026-12-21T10:00:00")
        # Position 2: applied + archived.
        child_key = pipeline.position_state_key(key, 2)
        pipeline.record(child_key, applied=True, archived=True, archived_at="2026-12-21T10:00:00")

        records = pipeline.position_entries(key)
        all_applied = all(
            bool(item.get("archived")) or bool(item.get("applied"))
            for _number, _item_key, item in records
        )
        self.assertTrue(all_applied)

    def test_not_all_positions_applied_keeps_job_post(self):
        # If only one position is applied, the job post stays active.
        key = pipeline.state_key({"chat_id": -1001, "message_id": 7})
        pipeline.add_position(key)

        pipeline.record(key, applied=True, archived=True)
        # Position 2 not applied.
        child_key = pipeline.position_state_key(key, 2)
        pipeline.record(child_key, applied=False, archived=False)

        records = pipeline.position_entries(key)
        all_applied = all(
            bool(item.get("archived")) or bool(item.get("applied"))
            for _number, _item_key, item in records
        )
        self.assertFalse(all_applied)

    def test_position_tailoring_independence(self):
        # Tailoring position 2 with files doesn't require position 1 to have
        # files, and vice versa. Each position's confirmation is independent.
        row = {"id": 42, "chat_id": -1001, "message_id": 7,
               "chat_title": "Alpha Jobs", "link": "https://t.me/alpha/7"}
        key = pipeline.state_key(row)

        # Position 1 has no files; position 2 has files.
        child_key = pipeline.position_state_key(key, 2)
        pipeline.record(child_key, artifacts=["pos2_cv.pdf"], tailored=True)

        # Local fake handler for _start_run.
        class _FakeHandler:
            _prepare_agent_run = web.ReviewHandler._prepare_agent_run
            _queue_agent_run = web.ReviewHandler._queue_agent_run
            _launch = web.ReviewHandler._launch

            def __init__(self, row):
                self.row = row
                self.server = SimpleNamespace(
                    runs={}, runs_lock=threading.Lock(),
                    last_postings={}, tailor_queue=[], note_queue=[],
                    active_tailor_run=None, active_note_run=None,
                )
                self.code = None
                self.payload = None

            def _row(self, row_id):
                return self.row if str(row_id) == str(self.row["id"]) else None

            def _store(self):
                return None

            def _json(self, code, payload):
                self.code, self.payload = code, payload

            def _error_page(self, code, message, token):
                self.code, self.message = code, message

        fake = _FakeHandler(row)
        form = {
            "action": "tailor", "posting": "position 2 posting",
            "view": "active", "gen_cv": "on", "position": "2",
        }
        with patch.object(
            pipeline, "find_tailored_files",
            return_value=(["pos2_cv.pdf"], "Backend Engineer", "Acme PLC"),
        ):
            web.ReviewHandler._start_run(fake, "/job/42/run", form, "tok")
        self.assertEqual(fake.code, 200)
        self.assertEqual(fake.payload["status"], "confirm")
        run = fake.server.runs[fake.payload["run_id"]]
        self.assertEqual(run.position, 2)

        # Now position 1 has no files, so tailoring position 1 should NOT
        # trigger confirmation even though position 2 has files.
        form1 = {
            "action": "tailor", "posting": "position 1 posting",
            "view": "active", "gen_cv": "on", "position": "1",
        }
        with patch.object(web, "_start_queued_agent") as start:
            web.ReviewHandler._start_run(fake, "/job/42/run", form1, "tok")
        self.assertEqual(fake.code, 200)
        self.assertNotEqual(fake.payload["status"], "confirm")


class OpenByLinkTests(TempWork):
    """Pasting a Telegram link opens the job in the tab where it lives,
    or promotes an ignored/unmatched audited post to active review."""

    class FakeStore:
        def __init__(self, saved_rows=None, audit_rows=None):
            self._saved = saved_rows or []
            self._audit = audit_rows or []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def find_saved_by_link(self, link):
            for row in self._saved:
                if row.get("link") == link:
                    return row
            return None

        def find_scan_audit_by_link(self, link):
            for row in self._audit:
                if row.get("link") == link:
                    return row
            return None

        def promote_scan_audit(self, audit_id, exclude_symbol="!"):
            for row in self._audit:
                if int(row["id"]) == audit_id:
                    return 999
            return None

    class FakeHandler:
        def __init__(self, store):
            self.code = None
            self.body = None
            self.payload = None
            self.server = SimpleNamespace(
                config=SimpleNamespace(filters=SimpleNamespace(exclude_symbol="!")),
                runs={},
                runs_lock=threading.Lock(),
            )
            self._store_instance = store

        def _store(self):
            return self._store_instance

        def _send(self, code, body):
            self.code, self.body = code, body

        def _json(self, code, payload):
            self.code, self.payload = code, payload

    def _make_saved_row(self, row_id, chat_id, message_id, link, view="active",
                        archived_at=None, deleted_at=None, other_at=None,
                        skills_at=None):
        return {
            "id": row_id, "chat_id": chat_id, "message_id": message_id,
            "chat_title": "Alpha", "link": link,
            "archived_at": archived_at, "deleted_at": deleted_at,
            "other_at": other_at, "skills_at": skills_at,
        }

    def _make_audit_row(self, audit_id, chat_id, message_id, link):
        return {
            "id": audit_id, "chat_id": chat_id, "message_id": message_id,
            "chat_title": "Alpha", "link": link,
            "matched_rules": "[]", "match_score": 0.5,
        }

    def test_open_by_link_finds_active_job(self):
        link = "https://t.me/alpha/7"
        row = self._make_saved_row(42, -1001, 7, link, view="active")
        fake = self.FakeHandler(self.FakeStore(saved_rows=[row]))
        web.ReviewHandler._open_by_link(fake, {"link": link, "t": "tok"}, "tok")
        self.assertEqual(fake.code, 200)
        payload = fake.payload
        self.assertTrue(payload["ok"])
        self.assertIn("view=active", payload["redirect"])
        self.assertIn("id=42", payload["redirect"])
        self.assertIn("Opened post", payload["msg"])

    def test_open_by_link_finds_archived_job(self):
        link = "https://t.me/alpha/7"
        row = self._make_saved_row(42, -1001, 7, link, view="archive",
                                   archived_at="2026-12-20T10:00:00")
        fake = self.FakeHandler(self.FakeStore(saved_rows=[row]))
        web.ReviewHandler._open_by_link(fake, {"link": link, "t": "tok"}, "tok")
        self.assertEqual(fake.code, 200)
        payload = fake.payload
        self.assertTrue(payload["ok"])
        self.assertIn("view=archive", payload["redirect"])
        self.assertIn("id=42", payload["redirect"])

    def test_open_by_link_finds_other_opportunity_job(self):
        link = "https://t.me/alpha/7"
        row = self._make_saved_row(42, -1001, 7, link, view="other",
                                   other_at="2026-12-20T10:00:00")
        fake = self.FakeHandler(self.FakeStore(saved_rows=[row]))
        web.ReviewHandler._open_by_link(fake, {"link": link, "t": "tok"}, "tok")
        self.assertEqual(fake.code, 200)
        payload = fake.payload
        self.assertTrue(payload["ok"])
        self.assertIn("view=other", payload["redirect"])
        self.assertIn("id=42", payload["redirect"])

    def test_open_by_link_finds_skills_roadmap_job(self):
        link = "https://t.me/alpha/7"
        row = self._make_saved_row(42, -1001, 7, link, view="skills",
                                   skills_at="2026-12-20T10:00:00")
        fake = self.FakeHandler(self.FakeStore(saved_rows=[row]))
        web.ReviewHandler._open_by_link(fake, {"link": link, "t": "tok"}, "tok")
        self.assertEqual(fake.code, 200)
        payload = fake.payload
        self.assertTrue(payload["ok"])
        self.assertIn("view=skills", payload["redirect"])
        self.assertIn("id=42", payload["redirect"])

    def test_open_by_link_finds_trashed_job(self):
        link = "https://t.me/alpha/7"
        row = self._make_saved_row(42, -1001, 7, link, view="trash",
                                   deleted_at="2026-12-20T10:00:00")
        fake = self.FakeHandler(self.FakeStore(saved_rows=[row]))
        web.ReviewHandler._open_by_link(fake, {"link": link, "t": "tok"}, "tok")
        self.assertEqual(fake.code, 200)
        payload = fake.payload
        self.assertTrue(payload["ok"])
        self.assertIn("view=trash", payload["redirect"])
        self.assertIn("id=42", payload["redirect"])

    def test_open_by_link_promotes_ignored_unmatched_post(self):
        link = "https://t.me/alpha/99"
        audit_row = self._make_audit_row(5, -1001, 99, link)
        fake = self.FakeHandler(self.FakeStore(saved_rows=[], audit_rows=[audit_row]))
        web.ReviewHandler._open_by_link(fake, {"link": link, "t": "tok"}, "tok")
        self.assertEqual(fake.code, 200)
        payload = fake.payload
        self.assertTrue(payload["ok"])
        self.assertIn("added it to the active review list", payload["msg"])
        self.assertIn("view=active", payload["redirect"])
        self.assertIn("id=999", payload["redirect"])

    def test_open_by_link_not_found(self):
        fake = self.FakeHandler(self.FakeStore(saved_rows=[], audit_rows=[]))
        web.ReviewHandler._open_by_link(fake, {"link": "https://t.me/alpha/999", "t": "tok"}, "tok")
        self.assertEqual(fake.code, 404)
        self.assertFalse(fake.payload["ok"])
        self.assertIn("No saved or audited post found", fake.payload["error"])

    def test_open_by_link_empty_link(self):
        fake = self.FakeHandler(self.FakeStore())
        web.ReviewHandler._open_by_link(fake, {"link": "", "t": "tok"}, "tok")
        self.assertEqual(fake.code, 400)
        self.assertFalse(fake.payload["ok"])


class OtherOpportunitiesTests(TempWork):
    """Posts parked in Other opportunities keep a separate tab and behave
    like active jobs for tailoring, in person, online and open."""

    class FakeHandler:
        _queue = web.ReviewHandler._queue
        _view_ids = web.ReviewHandler._view_ids
        _neighbor_from_ids = staticmethod(web.ReviewHandler._neighbor_from_ids)
        _stay_or_next = web.ReviewHandler._stay_or_next

        def __init__(self, database):
            self.database = database
            self.code = None
            self.payload = None

        def _row(self, row_id):
            with Store(self.database) as store:
                try:
                    return store.get_retained(int(row_id))
                except (TypeError, ValueError):
                    return None

        def _store(self):
            return Store(self.database)

        def _json(self, code, payload):
            self.code, self.payload = code, payload

        def _error_page(self, code, message, token):
            self.code, self.payload = code, {"error": message}

    def _seed(self, count=2):
        database = Path(self._tmp.name) / "jobs.sqlite3"
        with Store(database) as store:
            for index in range(1, count + 1):
                store.record_saved(
                    chat_id=-1, chat_title="Alpha", message_id=index,
                    message_date=None, matched=[], mode="copy",
                    link=f"https://t.me/alpha/{index}",
                )
            rows = [dict(row) for row in store.review_jobs()]
        return database, rows

    @staticmethod
    def _query_value(redirect, key):
        from urllib.parse import parse_qs, urlparse

        values = parse_qs(urlparse(redirect).query).get(key)
        return values[0] if values else ""

    @staticmethod
    def _redirect_id(redirect):
        from urllib.parse import parse_qs, urlparse

        values = parse_qs(urlparse(redirect).query).get("id")
        return int(values[0]) if values else None

    @staticmethod
    def _render_review(row, view="active", **kwargs):
        return web.render_review(
            row=row, token="test", view=view, query="", channel="",
            deadline="", today="2026-11-25", index=1, total=1, upcoming=[],
            previous_id=None, jobs=[row], entry={}, posting="",
            telegram_text="", telegram_text_status="ready",
            telegram_text_url="", auto_open=False, channels=[],
            total_saved=1, total_archived=0, total_trashed=0,
            other_count=1, **kwargs,
        ).decode()

    @staticmethod
    def _row(**overrides):
        row = {
            "id": 42, "chat_id": -1001, "message_id": 7,
            "chat_title": "Alpha Jobs", "deadline": None, "message_date": None,
            "matched": "Scholarship", "link": "https://t.me/alpha/7",
            "apply_mode": None, "_similar_ids": [42],
        }
        row.update(overrides)
        return row

    def test_store_moves_post_between_active_and_other(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            self.assertTrue(store.set_other(target["chat_id"], target["message_id"], True))
            self.assertEqual(store.count_other(), 1)
            self.assertNotIn(
                int(target["id"]), [int(r["id"]) for r in store.review_jobs()]
            )
            self.assertEqual(
                [int(r["id"]) for r in store.other_jobs()], [int(target["id"])]
            )
            self.assertIn(
                int(target["id"]),
                [int(r["id"]) for r in store.ready_to_apply_jobs()],
            )
            self.assertTrue(store.set_other(target["chat_id"], target["message_id"], False))
            self.assertEqual(store.count_other(), 0)
            self.assertEqual(store.other_jobs(), [])
            self.assertIn(
                int(target["id"]), [int(r["id"]) for r in store.review_jobs()]
            )

    def test_trash_overdue_leaves_other_opportunities_alone(self):
        database, rows = self._seed(3)
        target = rows[0]
        with Store(database) as store:
            for row in rows:
                store.update_deadline(row["chat_id"], row["message_id"], "2020-01-01")
            store.set_other(target["chat_id"], target["message_id"], True)
            self.assertEqual(store.trash_overdue("2026-01-01"), 2)
            self.assertEqual(
                [int(r["id"]) for r in store.other_jobs()], [int(target["id"])]
            )
            self.assertEqual(store.count_other(), 1)

    def test_trashing_other_preserves_the_group_until_restored(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_other(target["chat_id"], target["message_id"], True)
            store.delete_saved(target["chat_id"], target["message_id"])
            self.assertEqual(store.count_other(), 0)
            self.assertEqual(store.other_jobs(), [])
            store.restore_deleted(target["chat_id"], target["message_id"])
            self.assertEqual(store.count_other(), 1)
            self.assertEqual(
                [int(r["id"]) for r in store.other_jobs()], [int(target["id"])]
            )

    def test_archived_other_returns_to_other_when_restored(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_other(target["chat_id"], target["message_id"], True)
            store.archive_saved(target["chat_id"], target["message_id"], True)
            self.assertEqual(store.other_jobs(), [])
            self.assertIn(
                int(target["id"]),
                [int(r["id"]) for r in store.review_jobs(archived=True)],
            )
            store.archive_saved(target["chat_id"], target["message_id"], False)
            self.assertEqual(
                [int(r["id"]) for r in store.other_jobs()], [int(target["id"])]
            )

    def test_other_queue_is_separate_and_keeps_tailored_posts_visible(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_other(target["chat_id"], target["message_id"], True)
        artifact = Path(self._tmp.name) / "tailored.pdf"
        artifact.write_bytes(b"%PDF-1.4")
        state = {pipeline.state_key(target): {"artifacts": [str(artifact)]}}
        fake = self.FakeHandler(database)
        with patch.object(pipeline, "load_state", return_value=state):
            active_rows, *_ = web.ReviewHandler._queue(fake, "active", "", "")
            other_rows, *_ = web.ReviewHandler._queue(fake, "other", "", "")
        self.assertEqual(
            [int(r["id"]) for r in active_rows], [int(rows[1]["id"])]
        )
        self.assertEqual(
            [int(r["id"]) for r in other_rows], [int(target["id"])]
        )

    def test_view_tabs_offer_other_opportunities_count(self):
        tabs = web._view_tabs(token="tok", view="other", other_count=2)
        self.assertIn("Other opportunities (2)", tabs)
        self.assertIn("view=other", tabs)

    def test_current_view_tab_is_highlighted_and_marked_current(self):
        tabs = web._view_tabs(token="tok", view="other", other_count=1)
        self.assertIn('class="btn active-filter"', tabs)
        self.assertEqual(tabs.count('aria-current="page"'), 1)
        active_anchor = tabs.split('class="btn active-filter"', 1)[1].split("</a>", 1)[0]
        self.assertIn("view=other", active_anchor)
        self.assertIn('aria-current="page"', active_anchor)
        self.assertIn(".view-tabs .btn.active-filter", web.CSS)

    def test_active_card_offers_move_to_other(self):
        page = self._render_review(self._row())
        self.assertIn("Move to Other opportunities", page)
        self.assertIn('name="action" value="mark_other"', page)

    def test_other_tab_card_offers_move_back_to_active(self):
        row = self._row(other_at="2026-12-20T10:00:00")
        page = self._render_review(row, view="other")
        self.assertIn("Move back to Active", page)
        self.assertIn('name="action" value="unmark_other"', page)
        self.assertIn("Other opportunities (1)", page)

    def test_archived_other_card_hides_both_other_buttons(self):
        row = self._row(
            other_at="2026-12-20T10:00:00",
            archived_at="2026-12-21T10:00:00",
        )
        page = self._render_review(row, view="archive")
        self.assertNotIn('name="action" value="mark_other"', page)
        self.assertNotIn('name="action" value="unmark_other"', page)

    def test_in_person_page_offers_move_to_other(self):
        row = {
            "id": 9, "chat_id": -1, "message_id": 2, "chat_title": "Alpha",
            "deadline": "2026-12-01", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/2", "apply_mode": "in_person",
            "matched": "Engineer", "archived_at": None, "other_at": None,
        }
        page = web.render_in_person(
            token="test", rows=[row], in_person_count=1, other_count=1,
            total_saved=1,
        ).decode()
        self.assertIn("Move to Other opportunities", page)
        self.assertIn('name="action" value="mark_other"', page)

    def test_mark_other_from_active_advances_to_next_card(self):
        database, rows = self._seed(3)
        target = rows[0]
        before_ids = [int(r["id"]) for r in rows]
        fake = self.FakeHandler(database)
        web.ReviewHandler._action(
            fake, f"/job/{target['id']}/action",
            {
                "view": "active", "q": "", "channel": "",
                "filter_deadline": "", "action": "mark_other",
            },
            "tok",
        )
        self.assertEqual(fake.code, 200)
        self.assertIn("view=active", fake.payload["redirect"])
        self.assertEqual(
            self._redirect_id(fake.payload["redirect"]), before_ids[1]
        )
        with Store(database) as store:
            self.assertEqual(store.count_other(), 1)
            row = store.find_saved(target["chat_id"], target["message_id"])
            self.assertIsNotNone(row["other_at"])

    def test_unmark_other_from_other_view_advances_to_next_other_card(self):
        database, rows = self._seed(3)
        with Store(database) as store:
            for row in rows[:2]:
                store.set_other(row["chat_id"], row["message_id"], True)
        fake = self.FakeHandler(database)
        other_rows, *_ = web.ReviewHandler._queue(fake, "other", "", "")
        before_ids = [int(r["id"]) for r in other_rows]
        self.assertEqual(len(before_ids), 2)
        web.ReviewHandler._action(
            fake, f"/job/{before_ids[0]}/action",
            {"view": "other", "action": "unmark_other"},
            "tok",
        )
        self.assertEqual(fake.code, 200)
        self.assertEqual(
            self._redirect_id(fake.payload["redirect"]), before_ids[1]
        )
        with Store(database) as store:
            self.assertEqual(len(store.other_jobs()), 1)
            self.assertEqual(len(store.review_jobs()), 2)

    def test_mark_other_from_in_person_returns_to_in_person_list(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_apply_mode(target["chat_id"], target["message_id"], "in_person")
        fake = self.FakeHandler(database)
        web.ReviewHandler._action(
            fake, f"/job/{target['id']}/action",
            {
                "view": "in_person", "return_view": "in_person",
                "action": "mark_other",
            },
            "tok",
        )
        self.assertEqual(fake.code, 200)
        self.assertTrue(fake.payload["redirect"].startswith("/in-person?"))
        with Store(database) as store:
            self.assertIn(
                int(target["id"]),
                [int(r["id"]) for r in store.in_person_jobs()],
            )
            row = store.find_saved(target["chat_id"], target["message_id"])
            self.assertIsNotNone(row["other_at"])

    def test_mark_other_from_ready_to_apply_returns_to_that_list(self):
        database, rows = self._seed()
        target = rows[0]
        fake = self.FakeHandler(database)
        web.ReviewHandler._action(
            fake, f"/job/{target['id']}/action",
            {
                "view": "ready_to_apply", "return_view": "ready_to_apply",
                "action": "mark_other",
            },
            "tok",
        )
        self.assertEqual(fake.code, 200)
        self.assertTrue(fake.payload["redirect"].startswith("/ready-to-apply?"))
        with Store(database) as store:
            row = store.find_saved(target["chat_id"], target["message_id"])
            self.assertIsNotNone(row["other_at"])

    def test_undo_trash_restores_to_other_tab(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_other(target["chat_id"], target["message_id"], True)
            store.delete_saved(target["chat_id"], target["message_id"])
        fake = self.FakeHandler(database)
        web.ReviewHandler._action(
            fake, f"/job/{target['id']}/action",
            {
                "view": "other", "q": "", "channel": "",
                "filter_deadline": "", "action": "undo_trash",
            },
            "tok",
        )
        self.assertEqual(fake.code, 200)
        self.assertIn("view=other", fake.payload["redirect"])
        with Store(database) as store:
            self.assertEqual(
                [int(r["id"]) for r in store.other_jobs()], [int(target["id"])]
            )

    def test_review_route_accepts_other_view(self):
        _database, rows = self._seed()
        row = rows[0]

        class Fake:
            captured = None

            def _row(self, row_id):
                return row if str(row_id) == str(row["id"]) else None

            def _review_page(self, token, **kwargs):
                self.captured = kwargs

        fake = Fake()
        web.ReviewHandler._review(fake, {"view": "other"}, "tok")
        self.assertEqual(fake.captured["view"], "other")


class SkillsRoadmapTests(TempWork):
    """Posts saved for studying market skills live in a separate tab and stay
    out of the application lists and overdue cleanup."""

    class FakeHandler:
        _queue = web.ReviewHandler._queue
        _view_ids = web.ReviewHandler._view_ids
        _neighbor_from_ids = staticmethod(web.ReviewHandler._neighbor_from_ids)
        _stay_or_next = web.ReviewHandler._stay_or_next

        def __init__(self, database):
            self.database = database
            self.code = None
            self.payload = None

        def _row(self, row_id):
            with Store(self.database) as store:
                try:
                    return store.get_retained(int(row_id))
                except (TypeError, ValueError):
                    return None

        def _store(self):
            return Store(self.database)

        def _json(self, code, payload):
            self.code, self.payload = code, payload

        def _error_page(self, code, message, token):
            self.code, self.payload = code, {"error": message}

    def _seed(self, count=2):
        database = Path(self._tmp.name) / "jobs.sqlite3"
        with Store(database) as store:
            for index in range(1, count + 1):
                store.record_saved(
                    chat_id=-1, chat_title="Alpha", message_id=index,
                    message_date=None, matched=[], mode="copy",
                    link=f"https://t.me/alpha/{index}",
                )
            rows = [dict(row) for row in store.review_jobs()]
        return database, rows

    @staticmethod
    def _redirect_id(redirect):
        from urllib.parse import parse_qs, urlparse

        values = parse_qs(urlparse(redirect).query).get("id")
        return int(values[0]) if values else None

    @staticmethod
    def _render_review(row, view="active", **kwargs):
        return web.render_review(
            row=row, token="test", view=view, query="", channel="",
            deadline="", today="2026-11-25", index=1, total=1, upcoming=[],
            previous_id=None, jobs=[row], entry={}, posting="",
            telegram_text="", telegram_text_status="ready",
            telegram_text_url="", auto_open=False, channels=[],
            total_saved=1, total_archived=0, total_trashed=0,
            other_count=0, skills_count=1, **kwargs,
        ).decode()

    @staticmethod
    def _row(**overrides):
        row = {
            "id": 42, "chat_id": -1001, "message_id": 7,
            "chat_title": "Alpha Jobs", "deadline": None, "message_date": None,
            "matched": "Python", "link": "https://t.me/alpha/7",
            "apply_mode": None, "_similar_ids": [42],
        }
        row.update(overrides)
        return row

    def test_store_saves_skills_post_and_removes_it_from_application_lists(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            self.assertTrue(store.set_skills(target["chat_id"], target["message_id"], True))
            self.assertEqual(store.count_skills(), 1)
            self.assertEqual(
                [int(r["id"]) for r in store.skills_jobs()], [int(target["id"])]
            )
            for listed in (
                store.review_jobs(),
                store.review_jobs(include_other=True),
                store.other_jobs(),
                store.ready_to_apply_jobs(),
                store.in_person_jobs(),
            ):
                self.assertNotIn(
                    int(target["id"]), [int(r["id"]) for r in listed]
                )
            self.assertEqual(store.count_other(), 0)
            self.assertEqual(store.count_in_person(), 0)
            self.assertTrue(store.set_skills(target["chat_id"], target["message_id"], False))
            self.assertEqual(store.count_skills(), 0)
            self.assertEqual(store.skills_jobs(), [])
            self.assertIn(
                int(target["id"]), [int(r["id"]) for r in store.review_jobs()]
            )

    def test_other_and_skills_groups_replace_each_other(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_other(target["chat_id"], target["message_id"], True)
            store.set_skills(target["chat_id"], target["message_id"], True)
            row = store.find_saved(target["chat_id"], target["message_id"])
            self.assertIsNotNone(row["skills_at"])
            self.assertIsNone(row["other_at"])
            self.assertEqual(store.other_jobs(), [])
            store.set_other(target["chat_id"], target["message_id"], True)
            row = store.find_saved(target["chat_id"], target["message_id"])
            self.assertIsNotNone(row["other_at"])
            self.assertIsNone(row["skills_at"])
            self.assertEqual(store.skills_jobs(), [])

    def test_trash_overdue_leaves_skills_roadmap_posts_alone(self):
        database, rows = self._seed(3)
        target = rows[0]
        with Store(database) as store:
            for row in rows:
                store.update_deadline(row["chat_id"], row["message_id"], "2020-01-01")
            store.set_skills(target["chat_id"], target["message_id"], True)
            self.assertEqual(store.trash_overdue("2026-01-01"), 2)
            self.assertEqual(
                [int(r["id"]) for r in store.skills_jobs()], [int(target["id"])]
            )
            self.assertEqual(store.count_skills(), 1)

    def test_trashing_skills_preserves_group_until_restored(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_skills(target["chat_id"], target["message_id"], True)
            store.delete_saved(target["chat_id"], target["message_id"])
            self.assertEqual(store.count_skills(), 0)
            self.assertEqual(store.skills_jobs(), [])
            store.restore_deleted(target["chat_id"], target["message_id"])
            self.assertEqual(store.count_skills(), 1)
            self.assertEqual(
                [int(r["id"]) for r in store.skills_jobs()], [int(target["id"])]
            )

    def test_archived_skills_returns_to_skills_when_restored(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_skills(target["chat_id"], target["message_id"], True)
            store.archive_saved(target["chat_id"], target["message_id"], True)
            self.assertEqual(store.skills_jobs(), [])
            self.assertIn(
                int(target["id"]),
                [int(r["id"]) for r in store.review_jobs(archived=True)],
            )
            store.archive_saved(target["chat_id"], target["message_id"], False)
            self.assertEqual(
                [int(r["id"]) for r in store.skills_jobs()], [int(target["id"])]
            )

    def test_skills_queue_is_separate_and_keeps_tailored_posts_visible(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_skills(target["chat_id"], target["message_id"], True)
        artifact = Path(self._tmp.name) / "tailored.pdf"
        artifact.write_bytes(b"%PDF-1.4")
        state = {pipeline.state_key(target): {"artifacts": [str(artifact)]}}
        fake = self.FakeHandler(database)
        with patch.object(pipeline, "load_state", return_value=state):
            active_rows, *_ = web.ReviewHandler._queue(fake, "active", "", "")
            skills_rows, *_ = web.ReviewHandler._queue(fake, "skills", "", "")
        self.assertEqual(
            [int(r["id"]) for r in active_rows], [int(rows[1]["id"])]
        )
        self.assertEqual(
            [int(r["id"]) for r in skills_rows], [int(target["id"])]
        )

    def test_view_tabs_offer_skills_roadmap_count(self):
        tabs = web._view_tabs(token="tok", view="skills", skills_count=2)
        self.assertIn("Skills roadmap (2)", tabs)
        self.assertIn("view=skills", tabs)
        self.assertIn('class="btn active-filter"', tabs)
        active_anchor = tabs.split('class="btn active-filter"', 1)[1].split("</a>", 1)[0]
        self.assertIn("view=skills", active_anchor)
        self.assertIn('aria-current="page"', active_anchor)

    def test_active_card_offers_save_for_skills_roadmap(self):
        page = self._render_review(self._row())
        self.assertIn("Save for skills roadmap", page)
        self.assertIn('name="action" value="mark_skills"', page)
        self.assertIn("Skills roadmap (1)", page)

    def test_skills_tab_card_offers_remove_from_roadmap(self):
        row = self._row(skills_at="2026-12-20T10:00:00")
        page = self._render_review(row, view="skills")
        self.assertIn("Remove from skills roadmap", page)
        self.assertIn('name="action" value="unmark_skills"', page)
        self.assertIn("Posts saved here are kept for studying market skills", page)

    def test_archived_skills_card_hides_skills_button(self):
        row = self._row(
            skills_at="2026-12-20T10:00:00",
            archived_at="2026-12-21T10:00:00",
        )
        page = self._render_review(row, view="archive")
        self.assertNotIn('name="action" value="mark_skills"', page)
        self.assertNotIn('name="action" value="unmark_skills"', page)

    def test_in_person_page_offers_save_for_skills_roadmap(self):
        row = {
            "id": 9, "chat_id": -1, "message_id": 2, "chat_title": "Alpha",
            "deadline": "2026-12-01", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/2", "apply_mode": "in_person",
            "matched": "Engineer", "archived_at": None, "other_at": None,
            "skills_at": None,
        }
        page = web.render_in_person(
            token="test", rows=[row], in_person_count=1, skills_count=1,
            total_saved=1,
        ).decode()
        self.assertIn("Save for skills roadmap", page)
        self.assertIn('name="action" value="mark_skills"', page)

    def test_ready_to_apply_page_offers_save_for_skills_roadmap(self):
        row = {
            "id": 11, "chat_id": -1, "message_id": 3, "chat_title": "Alpha",
            "deadline": "2026-12-05", "message_date": "2026-11-20T00:00:00+00:00",
            "link": "https://t.me/alpha/3", "apply_mode": "email",
            "apply_email": "hr@example.com", "matched": "Engineer",
            "in_person": 0, "archived_at": None, "other_at": None,
            "skills_at": None,
        }
        page = web.render_ready_to_apply(
            token="test", rows=[row], ready_to_apply_count=1, skills_count=1,
            total_saved=1,
        ).decode()
        self.assertIn("Save for skills roadmap", page)
        self.assertIn('name="action" value="mark_skills"', page)

    def test_mark_skills_from_active_advances_to_next_card(self):
        database, rows = self._seed(3)
        target = rows[0]
        before_ids = [int(r["id"]) for r in rows]
        fake = self.FakeHandler(database)
        web.ReviewHandler._action(
            fake, f"/job/{target['id']}/action",
            {
                "view": "active", "q": "", "channel": "",
                "filter_deadline": "", "action": "mark_skills",
            },
            "tok",
        )
        self.assertEqual(fake.code, 200)
        self.assertIn("view=active", fake.payload["redirect"])
        self.assertEqual(
            self._redirect_id(fake.payload["redirect"]), before_ids[1]
        )
        with Store(database) as store:
            self.assertEqual(store.count_skills(), 1)
            row = store.find_saved(target["chat_id"], target["message_id"])
            self.assertIsNotNone(row["skills_at"])

    def test_unmark_skills_from_skills_view_advances_to_next_card(self):
        database, rows = self._seed(3)
        with Store(database) as store:
            for row in rows[:2]:
                store.set_skills(row["chat_id"], row["message_id"], True)
        fake = self.FakeHandler(database)
        skills_rows, *_ = web.ReviewHandler._queue(fake, "skills", "", "")
        before_ids = [int(r["id"]) for r in skills_rows]
        self.assertEqual(len(before_ids), 2)
        web.ReviewHandler._action(
            fake, f"/job/{before_ids[0]}/action",
            {"view": "skills", "action": "unmark_skills"},
            "tok",
        )
        self.assertEqual(fake.code, 200)
        self.assertIn("view=skills", fake.payload["redirect"])
        self.assertEqual(
            self._redirect_id(fake.payload["redirect"]), before_ids[1]
        )
        with Store(database) as store:
            self.assertEqual(len(store.skills_jobs()), 1)
            self.assertEqual(len(store.review_jobs()), 2)

    def test_mark_skills_from_in_person_returns_to_in_person_list(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_apply_mode(target["chat_id"], target["message_id"], "in_person")
        fake = self.FakeHandler(database)
        web.ReviewHandler._action(
            fake, f"/job/{target['id']}/action",
            {
                "view": "in_person", "return_view": "in_person",
                "action": "mark_skills",
            },
            "tok",
        )
        self.assertEqual(fake.code, 200)
        self.assertTrue(fake.payload["redirect"].startswith("/in-person?"))
        with Store(database) as store:
            self.assertNotIn(
                int(target["id"]),
                [int(r["id"]) for r in store.in_person_jobs()],
            )
            row = store.find_saved(target["chat_id"], target["message_id"])
            self.assertIsNotNone(row["skills_at"])

    def test_mark_skills_from_ready_to_apply_returns_to_that_list(self):
        database, rows = self._seed()
        target = rows[0]
        fake = self.FakeHandler(database)
        web.ReviewHandler._action(
            fake, f"/job/{target['id']}/action",
            {
                "view": "ready_to_apply", "return_view": "ready_to_apply",
                "action": "mark_skills",
            },
            "tok",
        )
        self.assertEqual(fake.code, 200)
        self.assertTrue(fake.payload["redirect"].startswith("/ready-to-apply?"))
        with Store(database) as store:
            row = store.find_saved(target["chat_id"], target["message_id"])
            self.assertIsNotNone(row["skills_at"])

    def test_undo_trash_restores_to_skills_tab(self):
        database, rows = self._seed()
        target = rows[0]
        with Store(database) as store:
            store.set_skills(target["chat_id"], target["message_id"], True)
            store.delete_saved(target["chat_id"], target["message_id"])
        fake = self.FakeHandler(database)
        web.ReviewHandler._action(
            fake, f"/job/{target['id']}/action",
            {
                "view": "skills", "q": "", "channel": "",
                "filter_deadline": "", "action": "undo_trash",
            },
            "tok",
        )
        self.assertEqual(fake.code, 200)
        self.assertIn("view=skills", fake.payload["redirect"])
        with Store(database) as store:
            self.assertEqual(
                [int(r["id"]) for r in store.skills_jobs()], [int(target["id"])]
            )

    def test_review_route_accepts_skills_view(self):
        _database, rows = self._seed()
        row = rows[0]

        class Fake:
            captured = None

            def _row(self, row_id):
                return row if str(row_id) == str(row["id"]) else None

            def _review_page(self, token, **kwargs):
                self.captured = kwargs

        fake = Fake()
        web.ReviewHandler._review(fake, {"view": "skills"}, "tok")
        self.assertEqual(fake.captured["view"], "skills")


if __name__ == "__main__":
    unittest.main(verbosity=2)
