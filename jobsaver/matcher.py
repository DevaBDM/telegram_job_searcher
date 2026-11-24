"""Tiered priority rule matching with an Aho-Corasick substring automaton.

``@tier:1`` through ``@tier:4`` markers group rules in ``filters.rules``.
Tier 1 matches are decisive on a single hit; Tiers 2–4 require enough distinct
matches of one polarity within the same tier.

Rule grammar (``!`` is ``filters.exclude_symbol``)::

    "Software Developer"      substring include
    "!Marketing Management"   substring exclude
    "w:IT"                    whole-word include (no fuzzy)
    "!w:IT"                   whole-word exclude (no fuzzy)
    "re:\\b(?:api|rest)\\b"     regular expression include (no fuzzy)
    "!re:\\bintern\\b"          regular expression exclude (no fuzzy)

Details
-------
* ``must_include`` entries must ALL appear literally in the text (AND logic).
* Duplicate targets: the first occurrence wins.
* ``@tier:N`` changes the tier for following rules and is not itself a rule.
* ``fuzzy`` / ``fuzzy_threshold`` apply to plain substring rules only. Fuzzy
  matching compares a rule with same-sized word or phrase windows, so a
  misspelling such as "pythn" can hit "python" without matching unrelated
  phrases that happen to share one word. Whole-word and regex rules are exact.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Pattern, Sequence, Tuple, TypeVar

try:
    import ahocorasick
except ImportError:  # pragma: no cover - checked in PriorityMatcher.__init__
    ahocorasick = None  # type: ignore

from .config import ConfigError, FilterConfig

T = TypeVar("T")

WORD_PREFIXES = ("word:", "w:")
REGEX_PREFIX = "re:"

MODE_SUBSTRING = "substring"
MODE_WORD = "word"
MODE_REGEX = "regex"
TIER_DIRECTIVE = re.compile(r"^@tier:([1-4])$", re.IGNORECASE)


class Decision(str, Enum):
    INCLUDE = "INCLUDE"
    EXCLUDE = "EXCLUDE"
    UNMATCHED = "UNMATCHED"


@dataclass(frozen=True)
class MatchResult:
    """Outcome of evaluating one text string against the rules."""

    decision: Decision
    matched_rule_index: Optional[int] = None
    matched_keyword: Optional[str] = None
    excluded_by: Optional[str] = None
    matched_keywords: Tuple[str, ...] = ()
    rule_hits: Tuple[str, ...] = ()
    match_score: Optional[float] = None
    matched_tier: Optional[int] = None
    tier_match_count: int = 0

    @property
    def matched(self) -> bool:
        """True if the decision is INCLUDE."""
        return self.decision == Decision.INCLUDE

    @property
    def keywords(self) -> Tuple[str, ...]:
        """All hit rules, for review displays and saved-job metadata."""
        if self.rule_hits:
            return self.rule_hits
        if self.matched_keywords:
            return self.matched_keywords
        if self.matched_keyword is not None:
            return (self.matched_keyword,)
        return ()

    def __bool__(self) -> bool:
        """Allows ``if result:`` to evaluate True if INCLUDE."""
        return self.matched


@dataclass(frozen=True)
class _Rule:
    index: int
    tier: int
    decision: Decision
    mode: str
    target: str                  # as written, without "!" / "w:" / "re:"
    match: str                   # normalised target used by the automaton/fuzzy
    raw: str                     # the whole rule as written
    regex: Optional[Pattern[str]] = None


def _is_word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _word_pattern(target: str, flags: int) -> Pattern[str]:
    """Match ``target`` only when it is not embedded in a larger word.

    Boundaries are only applied where the target starts/ends with a word
    character, so ``w:C++`` still works (it ends with ``+``).
    """
    left = r"(?<!\w)" if target and _is_word_char(target[0]) else ""
    right = r"(?!\w)" if target and _is_word_char(target[-1]) else ""
    return re.compile(left + re.escape(target) + right, flags)


def _split_rule(raw: str, exclude_symbol: str) -> Optional[Tuple[Decision, str, str]]:
    """Parse ``[!][w:|re:]target``. Returns (decision, mode, target) or None."""
    text = raw.strip()
    if not text:
        return None

    decision = Decision.INCLUDE
    if exclude_symbol and text.startswith(exclude_symbol):
        decision = Decision.EXCLUDE
        text = text[len(exclude_symbol):].strip()
        if not text:
            return None

    mode = MODE_SUBSTRING
    lowered = text.lower()
    for prefix in WORD_PREFIXES:
        if lowered.startswith(prefix):
            mode = MODE_WORD
            text = text[len(prefix):].strip()
            break
    else:
        if lowered.startswith(REGEX_PREFIX):
            mode = MODE_REGEX
            text = text[len(REGEX_PREFIX):].strip()

    if not text:
        return None
    return decision, mode, text


class PriorityMatcher:
    """Ordered rule engine: substring (Aho-Corasick), whole-word and regex."""

    def __init__(
        self,
        rules: Sequence[str],
        exclude_symbol: str = "!",
        case_sensitive: bool = False,
        must_include: Optional[Sequence[str]] = None,
        fuzzy: bool = False,
        fuzzy_threshold: int = 70,
        tier_min_matches: int = 2,
        include_override_min_matches: Optional[int] = None,
    ) -> None:
        self.exclude_symbol = exclude_symbol
        self.case_sensitive = case_sensitive
        self.fuzzy_enabled = fuzzy
        self.fuzzy_threshold = fuzzy_threshold
        if include_override_min_matches is not None:  # legacy keyword compatibility
            tier_min_matches = include_override_min_matches
        self.tier_min_matches = max(1, int(tier_min_matches))
        self.include_override_min_matches = self.tier_min_matches
        self.raw_rules: List[str] = list(rules)
        self.must_include = [w.strip() for w in (must_include or []) if w.strip()]
        self._must_include_normalized = [
            w if case_sensitive else w.lower() for w in self.must_include
        ]

        flags = 0 if case_sensitive else re.IGNORECASE
        compiled: List[_Rule] = []
        seen: set[Tuple[str, str]] = set()
        active_tier = 1
        self.has_tier_markers = any(
            TIER_DIRECTIVE.fullmatch(str(raw).strip()) for raw in rules
        )

        for index, raw in enumerate(rules):
            raw_text = str(raw).strip()
            tier_marker = TIER_DIRECTIVE.fullmatch(raw_text)
            if raw_text.lower().startswith("@tier:") and tier_marker is None:
                raise ConfigError(
                    f"Invalid tier marker in filters.rules: {raw!r}. "
                    "Use @tier:1, @tier:2, @tier:3, or @tier:4."
                )
            if tier_marker:
                active_tier = int(tier_marker.group(1))
                continue
            parsed = _split_rule(raw, exclude_symbol)
            if parsed is None:
                continue
            decision, mode, target = parsed
            norm = target if case_sensitive else target.lower()
            # First occurrence of a (mode, target) pair wins; an earlier include
            # therefore beats a later exclusion of the same text, as before.
            if (mode, norm) in seen:
                continue
            seen.add((mode, norm))

            regex: Optional[Pattern[str]] = None
            if mode == MODE_WORD:
                regex = _word_pattern(target, flags)
            elif mode == MODE_REGEX:
                try:
                    regex = re.compile(target, flags)
                except re.error as exc:
                    raise ConfigError(
                        f"Invalid regular expression in filters.rules: {raw!r}\n  {exc}"
                    ) from exc

            compiled.append(
                _Rule(
                    index=index,
                    tier=active_tier,
                    decision=decision,
                    mode=mode,
                    target=target,
                    match=norm,
                    raw=raw.strip(),
                    regex=regex,
                )
            )

        self._rules: List[_Rule] = compiled
        self._substring_rules = [r for r in compiled if r.mode == MODE_SUBSTRING]

        # Plain substring rules go into the automaton; word/regex rules are
        # checked by their compiled pattern in priority order.
        if self._substring_rules:
            if ahocorasick is None:
                raise ConfigError(
                    "Priority substring matching needs 'pyahocorasick', which is "
                    "not installed.\n  Run:  pip install pyahocorasick"
                )
            self.automaton: Any = ahocorasick.Automaton()
            for rule in self._substring_rules:
                self.automaton.add_word(rule.match, rule.index)
            self.automaton.make_automaton()
        else:
            self.automaton = None

        self._fuzz: Any = None
        if self.fuzzy_enabled:
            try:
                from rapidfuzz import fuzz as _fuzz_mod  # noqa: WPS433
            except ImportError as exc:  # pragma: no cover - dependency missing
                raise ConfigError(
                    "filters.fuzzy is true but 'rapidfuzz' is not installed. "
                    "Run:  pip install rapidfuzz"
                ) from exc
            self._fuzz = _fuzz_mod

    # ------------------------------------------------------------------ #
    def evaluate(self, text: str | None) -> MatchResult:
        """Evaluate text against ``must_include`` and the ordered rules."""
        if not text or not text.strip():
            return MatchResult(Decision.UNMATCHED)

        search_text = text if self.case_sensitive else text.lower()
        fuzzy_tokens = re.findall(r"[\w+#.]+", search_text, flags=re.UNICODE)

        # 1. must_include (AND logic)
        for raw, required in zip(self.must_include, self._must_include_normalized):
            if required not in search_text:
                return MatchResult(Decision.UNMATCHED, excluded_by=f"missing:{raw}")

        if not self._rules:
            return MatchResult(Decision.UNMATCHED)

        # 2. Exact substring hits, collected once for the whole text.
        exact: set[int] = set()
        if self.automaton is not None:
            for _end, rule_index in self.automaton.iter(search_text):
                exact.add(rule_index)

        # 3. Record all hits so review and saved-job views can show every rule.
        hits: set[int] = set(exact)
        for rule in self._rules:
            if rule.index not in hits and rule.regex is not None and rule.regex.search(text):
                hits.add(rule.index)
            if (
                rule.index not in hits
                and
                self._fuzz is not None
                and rule.mode == MODE_SUBSTRING
                and self._fuzzy_rule_matches(rule.match, fuzzy_tokens)
            ):
                hits.add(rule.index)

        hit_rules = tuple(rule for rule in self._rules if rule.index in hits)
        hit_names = tuple(rule.raw for rule in hit_rules)

        if self.has_tier_markers:
            # Rules retain their configured order inside each tier. Tier 1
            # decides on its first hit; later tiers race independent include
            # and exclude counters, with the first to threshold deciding.
            for tier in range(1, 5):
                tier_hits = [rule for rule in hit_rules if rule.tier == tier]
                threshold = 1 if tier == 1 else self.tier_min_matches
                include_hits: List[_Rule] = []
                exclude_hits: List[_Rule] = []
                for rule in tier_hits:
                    counter = include_hits if rule.decision == Decision.INCLUDE else exclude_hits
                    counter.append(rule)
                    if len(counter) < threshold:
                        continue
                    return MatchResult(
                        decision=rule.decision,
                        matched_rule_index=counter[0].index,
                        matched_keyword=counter[0].raw,
                        excluded_by=counter[0].raw if rule.decision == Decision.EXCLUDE else None,
                        matched_keywords=tuple(rule.raw for rule in hit_rules if rule.decision == Decision.INCLUDE),
                        rule_hits=hit_names,
                        matched_tier=tier,
                        tier_match_count=len(counter),
                    )

            return MatchResult(Decision.UNMATCHED, rule_hits=hit_names)

        # Legacy lists without tier markers keep their original ordered behavior.
        for rule in self._rules:
            if rule.index not in hits:
                continue
            if rule.decision == Decision.EXCLUDE:
                include_hits = [
                    candidate for candidate in self._rules
                    if candidate.index in hits and candidate.decision == Decision.INCLUDE
                ]
                if (
                    len(include_hits) >= self.tier_min_matches
                ):
                    return MatchResult(
                        decision=Decision.INCLUDE,
                        matched_rule_index=include_hits[0].index,
                        matched_keyword=include_hits[0].raw,
                        excluded_by=rule.raw,
                        matched_keywords=tuple(candidate.raw for candidate in include_hits),
                        rule_hits=tuple(candidate.raw for candidate in self._rules if candidate.index in hits),
                    )
                return self._result(
                    rule, tuple(candidate.raw for candidate in self._rules if candidate.index in hits)
                )
            return self._result(
                rule, tuple(candidate.raw for candidate in self._rules if candidate.index in hits)
            )

        return MatchResult(Decision.UNMATCHED)

    def _fuzzy_rule_matches(self, rule_text: str, text_tokens: Sequence[str]) -> bool:
        """Fuzzy-compare equal-sized token windows, avoiding whole-post partial hits."""
        rule_tokens = re.findall(r"[\w+#.]+", rule_text, flags=re.UNICODE)
        if not rule_tokens or len(text_tokens) < len(rule_tokens):
            return False
        target = " ".join(rule_tokens)
        width = len(rule_tokens)
        return any(
            self._fuzz.ratio(target, " ".join(text_tokens[start:start + width]))
            >= self.fuzzy_threshold
            for start in range(len(text_tokens) - width + 1)
        )

    @staticmethod
    def _result(rule: _Rule, rule_hits: Tuple[str, ...] = ()) -> MatchResult:
        return MatchResult(
            decision=rule.decision,
            matched_rule_index=rule.index,
            matched_keyword=rule.raw,
            excluded_by=rule.raw if rule.decision == Decision.EXCLUDE else None,
            rule_hits=rule_hits or (rule.raw,),
        )

    # Alias match for compatibility
    def match(self, text: str | None) -> MatchResult:
        return self.evaluate(text)

    # ── Collection Operations ─────────────────────────────────────────────
    def filter_included(self, texts: Sequence[str]) -> List[str]:
        """Return only items that evaluate to Decision.INCLUDE."""
        return [t for t in texts if self.evaluate(t).decision == Decision.INCLUDE]

    def filter_excluded(self, texts: Sequence[str]) -> List[str]:
        """Return only items that evaluate to Decision.EXCLUDE."""
        return [t for t in texts if self.evaluate(t).decision == Decision.EXCLUDE]

    def filter_unmatched(self, texts: Sequence[str]) -> List[str]:
        """Return only items that evaluate to Decision.UNMATCHED."""
        return [t for t in texts if self.evaluate(t).decision == Decision.UNMATCHED]

    def partition_items(
        self, items: Sequence[T], key: Callable[[T], str] = lambda x: str(x)
    ) -> Dict[Decision, List[T]]:
        """Partition an arbitrary sequence of objects by Decision."""
        partitioned: Dict[Decision, List[T]] = {
            Decision.INCLUDE: [],
            Decision.EXCLUDE: [],
            Decision.UNMATCHED: [],
        }
        for item in items:
            decision = self.evaluate(key(item)).decision
            partitioned[decision].append(item)
        return partitioned


class KeywordMatcher(PriorityMatcher):
    """Adapter from :class:`FilterConfig` to :class:`PriorityMatcher`."""

    def __init__(self, config: FilterConfig) -> None:
        super().__init__(
            rules=config.rules,
            exclude_symbol=config.exclude_symbol,
            case_sensitive=config.case_sensitive,
            must_include=config.must_include,
            fuzzy=config.fuzzy,
            fuzzy_threshold=config.fuzzy_threshold,
            tier_min_matches=config.tier_min_matches,
        )
