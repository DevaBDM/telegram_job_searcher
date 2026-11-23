"""Offline tests for the sibling profile-aware filter integration."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobsaver.ai_filter import create_filter, default_agent_path  # noqa: E402
from jobsaver.config import AiFilterConfig, FilterConfig  # noqa: E402


class AgentBridgeTests(unittest.TestCase):
    def test_default_agent_path_finds_the_sibling_project(self):
        config_path = Path(__file__).resolve().parents[1] / "config.yaml"
        path = default_agent_path(config_path)
        self.assertTrue((path / "jobfilter" / "__init__.py").is_file())

    def test_bridge_passes_the_current_job_rules_without_calling_the_model(self):
        config_path = Path(__file__).resolve().parents[1] / "config.yaml"
        rules = FilterConfig(
            rules=["python", "!unpaid", "w:IT"],
            must_include=["Ethiopia"],
            include_override_min_matches=2,
        )
        flt = create_filter(AiFilterConfig(enabled=True), rules, config_path)
        self.assertEqual(flt.settings.matching_rules, tuple(rules.rules))
        self.assertEqual(flt.settings.must_include, tuple(rules.must_include))
        self.assertEqual(flt.settings.include_override_min_matches, 2)


if __name__ == "__main__":
    unittest.main()
