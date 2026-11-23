"""Lazy bridge to the sibling ``agent_filter_jobs`` project.

The external package stays optional at import time so the normal CLI works
without the local model server or candidate-profile repository.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

from .config import AiFilterConfig, FilterConfig

_PACKAGES: dict[str, ModuleType] = {}


def default_agent_path(config_path: str | Path) -> Path:
    """Resolve the user's sibling agent from the Obsidian vault layout."""
    config_file = Path(config_path).expanduser().resolve()
    # config.yaml -> Ai_parser_telegram_jobs -> 25 - Opportunities Pipeline -> vault
    vault_root = config_file.parent.parent.parent
    return vault_root / "15 - Career & Portfolio" / "agent_filter_jobs"


def _load_package(agent_path: Path) -> ModuleType:
    package_dir = agent_path / "jobfilter"
    init_file = package_dir / "__init__.py"
    if not init_file.is_file():
        raise FileNotFoundError(f"agent_filter_jobs package not found at {agent_path}")

    key = str(agent_path.resolve())
    cached = _PACKAGES.get(key)
    if cached is not None:
        return cached

    suffix = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    module_name = f"_jobsaver_agent_filter_{suffix}"
    spec = importlib.util.spec_from_file_location(
        module_name,
        init_file,
        submodule_search_locations=[str(package_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"could not load agent_filter_jobs from {agent_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    _PACKAGES[key] = module
    return module


def create_filter(
    ai_config: AiFilterConfig,
    filter_config: FilterConfig,
    config_path: str | Path,
):
    """Build a reusable profile filter with the current JobSaver rules."""
    agent_path = (
        Path(ai_config.agent_path).expanduser()
        if ai_config.agent_path
        else default_agent_path(config_path)
    ).resolve()
    package = _load_package(agent_path)
    settings = package.Settings(
        endpoint=ai_config.endpoint,
        model=ai_config.model,
        timeout=ai_config.timeout,
        min_include_score=ai_config.minimum_score,
        on_invalid="error",
        matching_rules=tuple(filter_config.rules),
        must_include=tuple(filter_config.must_include),
        exclude_symbol=filter_config.exclude_symbol,
        include_override_min_matches=filter_config.include_override_min_matches,
    )
    return package.Filter(settings)


def inspect_filter(
    ai_config: AiFilterConfig,
    filter_config: FilterConfig,
    config_path: str | Path,
):
    """Return a configured filter and its preparation status without saving."""
    agent_path = (
        Path(ai_config.agent_path).expanduser()
        if ai_config.agent_path
        else default_agent_path(config_path)
    ).resolve()
    package = _load_package(agent_path)
    flt = create_filter(ai_config, filter_config, config_path)
    prep = importlib.import_module(f"{package.__name__}.prep")
    fresh = prep.build(flt.settings)
    old = prep.load(prep.path_for(flt.settings.model))
    if old is None:
        reasons = ["no saved preparation"]
    else:
        reasons = prep.stale_reasons(old, fresh)
    return flt, old, reasons
