"""Online tailor settings: file round-trip, masking, status and page render."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobsaver import tailor_models, web  # noqa: E402


class TailorModelsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = Path(self._tmp.name) / "online.json"
        self.status = Path(self._tmp.name) / "status.json"
        for patcher in (
            mock.patch.object(tailor_models, "config_path", return_value=self.config),
            mock.patch.object(tailor_models, "status_path", return_value=self.status),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_defaults_are_local_only(self):
        loaded = tailor_models.load()
        self.assertFalse(loaded["enabled"])
        self.assertEqual(loaded["mode"], "auto")
        self.assertEqual(loaded["keys"], [])

    def test_save_and_load_round_trip_and_mask(self):
        tailor_models.save({
            "enabled": True,
            "mode": "auto",
            "base_url": "https://openrouter.ai/api/v1",
            "models": ["model-a", "model-b"],
            "keys": ["sk-or-v1-1234567890", {"key": "sk-or-v1-abcdefghij", "label": "second"}],
            "timeout": 120,
            "max_tokens": 2048,
        })
        loaded = tailor_models.load()
        self.assertTrue(loaded["enabled"])
        self.assertEqual(loaded["models"], ["model-a", "model-b"])
        self.assertEqual(len(loaded["keys"]), 2)
        self.assertEqual(loaded["timeout"], 120.0)
        masked = tailor_models.public(loaded)["keys"]
        self.assertNotIn("1234567890", masked[0]["key"])
        self.assertIn("…", masked[0]["key"])
        self.assertEqual(masked[1]["label"], "second")

    def test_status_summary_reports_quota_fallback(self):
        self.status.write_text(json.dumps({
            "active": "local",
            "model": "local-model",
            "online_configured": True,
            "online_exhausted": True,
            "online_state": "quota",
            "reason": "online quota exhausted; using local",
        }), encoding="utf-8")
        self.assertIn("quota", tailor_models.status_summary())
        self.assertEqual(tailor_models.status_class(), "warn")

    def test_status_summary_reports_online(self):
        self.status.write_text(json.dumps({
            "active": "online",
            "model": "anthropic/claude",
            "online_configured": True,
        }), encoding="utf-8")
        self.assertIn("online", tailor_models.status_summary())
        self.assertEqual(tailor_models.status_class(), "ok")

    def test_run_page_polls_without_a_meta_refresh_and_shows_the_model(self):
        self.status.write_text(json.dumps({
            "active": "local",
            "model": "local-model",
            "online_configured": True,
            "online_exhausted": True,
            "online_state": "quota",
            "reason": "online quota exhausted; using local",
        }), encoding="utf-8")
        run = {
            "id": "run1",
            "kind": "tailor",
            "status": "running",
            "lines": ["[model] online quota exhausted; using local"],
            "summary": "",
            "changed": [],
            "ok": False,
            "error": "",
            "queue_position": 0,
            "seconds": 4.0,
            "action": "tailor",
            "posting": "",
            "run_status": "",
            "applied_date": "",
            "similar_ids": [],
        }
        page = web.render_run(run, token="tok", row_id=1310).decode("utf-8")
        self.assertNotIn('<meta http-equiv="refresh"', page)
        self.assertIn("tailor-status-card", page)
        self.assertIn("quota exhausted", page)
        self.assertIn('"/run/" + runId', page)
        self.assertIn("Running tailor", page)

    def test_settings_page_masks_keys_and_has_the_form(self):
        config = tailor_models.load()
        config.update({
            "enabled": True,
            "mode": "auto",
            "base_url": "https://openrouter.ai/api/v1",
            "models": ["anthropic/claude-3.5-sonnet"],
            "keys": [{"key": "sk-or-v1-super-secret", "label": "first"}],
        })
        page = web.render_tailor_models(token="tok", config=config, status={}).decode("utf-8")
        self.assertIn('action="/tailor-models/action"', page)
        self.assertIn('name="models"', page)
        self.assertIn('name="keys"', page)
        # The stored key must never be echoed back into the page.
        self.assertNotIn("super-secret", page)
        self.assertIn("…", page)
        self.assertIn("first", page)


if __name__ == "__main__":
    unittest.main()
