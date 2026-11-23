"""Telethon runner: read the configured channels, match, record (and optionally
re-send to Saved Messages).

Where scanning starts (per chat, highest priority first)
--------------------------------------------------------
1. ``scan.from_date`` (or ``--from``)  -> that exact moment, ignoring checkpoints.
2. a stored checkpoint + ``scan.resume: true`` -> where the previous run stopped.
3. otherwise -> only posts newer than the last message id already seen.

Scanning always stops at ``scan.to_date`` (or "now" when unset).
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from telethon import TelegramClient, errors, utils

from .config import AppConfig, ConfigError
from .console import safe_print
from .deadline import extract_deadline
from .matcher import Decision, KeywordMatcher, MatchResult
from .ai_filter import create_filter as create_profile_filter
from .store import Store

log = logging.getLogger("jobsaver")

FLOOD_EXTRA_SLEEP = 5  # seconds added on top of Telegram's own FloodWait value
MAX_SAVE_ATTEMPTS = 3  # give up on a single post after this many failed cycles

# Dry-run preview table. Fixed widths keep every column aligned while the rows
# stream out; the matched rule gets its own column so it never gets lost between
# the channel name and the link, and the link sits last where its length cannot
# shift anything else.
DRY_RUN_MARGIN = "  "  # before the numbering column
DRY_RUN_CHANNEL_WIDTH = 28
DRY_RUN_RULE_WIDTH = 24


def _clip(text: str, width: int) -> str:
    """Collapse whitespace and ellipsize so a cell never breaks the columns."""
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= width:
        return collapsed
    return collapsed[: width - 1].rstrip() + "…"


def format_dry_run_header() -> str:
    """Column titles plus a rule, printed once per dry-run cycle."""
    return (
        f"{DRY_RUN_MARGIN}{'#':>3}  "
        f"{'CHANNEL':<{DRY_RUN_CHANNEL_WIDTH}}  "
        f"{'MATCHED RULE':<{DRY_RUN_RULE_WIDTH}}  LINK\n"
        f"{DRY_RUN_MARGIN}{'-' * 3}  "
        f"{'-' * DRY_RUN_CHANNEL_WIDTH}  "
        f"{'-' * DRY_RUN_RULE_WIDTH}  {'-' * 4}"
    )


def format_dry_run_match(
    index: int, title: str, rules: Any, link: Optional[str] = None
) -> str:
    """One preview row: aligned columns, then the t.me link."""
    matched = rules if isinstance(rules, str) else ", ".join(rules)
    row = (
        f"{DRY_RUN_MARGIN}{index:>3}  "
        f"{_clip(title, DRY_RUN_CHANNEL_WIDTH):<{DRY_RUN_CHANNEL_WIDTH}}  "
        f"{_clip(matched, DRY_RUN_RULE_WIDTH):<{DRY_RUN_RULE_WIDTH}}"
    )
    if link:
        row = f"{row}  {link}"
    return row.rstrip()


def _stdin_is_interactive() -> bool:
    """True when we can safely prompt for a login code."""
    stream = getattr(sys, "stdin", None)
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except (ValueError, AttributeError, OSError):
        return False


@dataclass
class FetchResult:
    """What was pulled from a chat this cycle, and how the window was chosen."""

    messages: List[Any] = field(default_factory=list)
    mode: str = "incremental"  # "range" | "resume" | "incremental"
    window_start: Optional[datetime] = None
    window_end: Optional[datetime] = None


class JobSaver:
    def __init__(self, config: AppConfig):
        self.cfg = config
        self.matcher = KeywordMatcher(config.filters)
        self._profile_filter = None
        self._profile_filter_failed = False
        self.store = Store(config.database)
        self.client = TelegramClient(
            str(config.telegram.session_path),
            config.telegram.api_id,
            config.telegram.api_hash,
            device_model="JobSaver",
            system_version="1.0",
            app_version="1.0",
            flood_sleep_threshold=120,  # auto-sleep for short flood waits
        )
        self._entity_cache: Dict[str, Any] = {}
        self._dialog_index: Optional[Dict[str, Any]] = None
        self._failed_saves: Dict[tuple[int, int], int] = {}
        # Where this process has scanned up to, per chat. An explicit from_date
        # overrides the stored checkpoint once, but successive passes within the
        # same run must keep moving forward.
        self._progress: Dict[int, datetime] = {}
        # Dry-run preview state: row numbers restart each cycle, the total feeds
        # the closing summary.
        self._preview_index = 0
        self._preview_header_shown = False
        self._preview_total = 0

    # ------------------------------------------------------------------ #
    # Connection & authentication
    # ------------------------------------------------------------------ #
    async def ensure_authorized(self) -> None:
        """Make sure a usable session exists, or explain how to create one.

        A Telegram session = a file under ``sessions/`` created once by
        ``python main.py --login``. After that every run reuses it silently.
        """
        if await self.client.is_user_authorized():
            return

        if not _stdin_is_interactive():
            raise ConfigError(
                "Not logged in: no usable session at "
                f"{self.cfg.telegram.session_path}\n"
                "Run `python main.py --login` once in a terminal to authenticate "
                "(Telegram will ask for a code and, if enabled, your 2FA password)."
            )

        phone = self.cfg.telegram.phone or None
        await self.client.start(phone=phone)

    async def connect(self) -> bool:
        await self.client.connect()
        await self.ensure_authorized()

        me = await self.client.get_me()
        if me is None:  # pragma: no cover - defensive
            raise ConfigError("Login failed: no user returned by Telegram.")
        name = " ".join(part for part in (me.first_name, me.last_name) if part) or str(me.id)
        safe_print(f"✓ Logged in as {name} (@{me.username or 'no-username'})")
        return True

    async def disconnect(self) -> None:
        await self.client.disconnect()

    async def cleanup_saved_messages(self, apply: bool = False) -> int:
        """Find Telegram Saved Messages already represented in the local DB.

        A forwarded post is matched by its original Telegram coordinates. A
        copied post is matched only when its exact stored t.me post link is
        present in the saved message text or URL entities. Preview is the
        default; ``apply`` deletes only the matching Saved Messages copies.
        """
        rows = self.store.all_saved_records()
        coordinates = {(int(row["chat_id"]), int(row["message_id"])) for row in rows}
        links: dict[str, tuple[int, int]] = {}
        for row in rows:
            link = str(row["link"] or "").strip().rstrip("/ ")
            if link:
                links[link.lower()] = (int(row["chat_id"]), int(row["message_id"]))

        await self.client.connect()
        try:
            await self.ensure_authorized()
            candidates: list[tuple[Any, str, str]] = []
            async for message in self.client.iter_messages("me", limit=None):
                origin = getattr(message, "fwd_from", None)
                peer = getattr(origin, "from_id", None) if origin else None
                post_id = getattr(origin, "channel_post", None) if origin else None
                coordinate: tuple[int, int] | None = None
                if peer is not None and post_id is not None:
                    try:
                        coordinate = (int(utils.get_peer_id(peer)), int(post_id))
                    except (TypeError, ValueError):
                        coordinate = None
                if coordinate in coordinates:
                    candidates.append((message, "forward", f"{coordinate[0]}/{coordinate[1]}"))
                    continue

                body = str(getattr(message, "message", "") or "")
                urls = {value.lower().rstrip("/ ") for value in re.findall(r"https?://t\.me/[^\s<>]+", body, re.I)}
                for entity in getattr(message, "entities", None) or ():
                    url = getattr(entity, "url", None)
                    if url:
                        urls.add(str(url).lower().rstrip("/ "))
                matched_link = next((url for url in urls if url in links), None)
                if matched_link:
                    chat_id, original_id = links[matched_link]
                    candidates.append((message, "copy-link", f"{chat_id}/{original_id}"))

            if not candidates:
                safe_print("No Telegram Saved Messages matched posts in the local database.")
                return 0

            safe_print(f"Found {len(candidates)} Saved Messages also recorded locally:")
            for message, method, original in candidates:
                excerpt = " ".join(str(getattr(message, "message", "") or "").split())[:90]
                safe_print(
                    f"  Saved message #{message.id} → local post {original} "
                    f"({method}) {excerpt}"
                )
            if not apply:
                safe_print("Preview only. Rerun with --apply-cleanup to remove these Saved Messages.")
                return len(candidates)

            deleted = 0
            for start in range(0, len(candidates), 100):
                batch = candidates[start : start + 100]
                await self.client.delete_messages("me", [item[0].id for item in batch])
                deleted += len(batch)
            safe_print(f"Removed {deleted} matching message(s) from Telegram Saved Messages.")
            return deleted
        finally:
            await self.client.disconnect()

    @staticmethod
    def _audit_reason(result: MatchResult, exclude_symbol: str) -> str:
        if result.decision.value == "INCLUDE":
            reason = "included by " + ", ".join(result.keywords)
            if result.excluded_by:
                reason += (
                    f"; overrode {result.excluded_by} with "
                    f"{len(result.keywords)} positive rule matches"
                )
            return reason
        if result.decision.value == "EXCLUDE":
            positives = [rule for rule in result.rule_hits if not rule.startswith(exclude_symbol)]
            return f"excluded by {result.excluded_by}; {len(positives)} positive rule(s) also matched"
        if result.excluded_by and result.excluded_by.startswith("missing:"):
            return "unmatched: " + result.excluded_by
        return "unmatched: no inclusion rule matched"

    def _prepare_profile_filter(self) -> None:
        """Refresh the AI profile if needed and report server readiness once."""
        if not self.cfg.ai_filter.enabled or self._profile_filter_failed:
            return
        if self._profile_filter is not None:
            return
        try:
            flt = create_profile_filter(
                self.cfg.ai_filter, self.cfg.filters, self.cfg.config_path
            )
            snapshot = flt.prepare()
            if flt.rebuilt:
                safe_print(
                    "[outdated] agent_filter_jobs: "
                    + "; ".join(flt.rebuild_reasons)
                )
                safe_print("[ready] agent_filter_jobs profile refreshed with current rules")
            else:
                safe_print(
                    f"[ready] agent_filter_jobs preparation is current "
                    f"(prepared {snapshot.created})"
                )
            self._profile_filter = flt
        except Exception as exc:  # noqa: BLE001 - scans retain keyword fallback
            self._profile_filter_failed = True
            safe_print(f"[!!] agent_filter_jobs preparation failed: {exc}")
            safe_print("     continuing with the configured keyword rules")
            return

        ok, detail = self._profile_filter.client.health()
        if not ok:
            endpoint = self.cfg.ai_filter.endpoint
            port = urlparse(endpoint).port or 1235
            self._profile_filter_failed = True
            safe_print(f"[!!] AI classification server is not reachable at {endpoint}")
            safe_print(
                "     start it with: llama-server -m models/<model>.gguf "
                f"-c <context-from-prepare> --port {port} --jinja"
            )
            safe_print("     continuing this fetch with the keyword-rule fallback")
            log.warning("agent_filter_jobs server is unavailable: %s", detail)

    async def _classify_text(self, text: str) -> tuple[MatchResult, str]:
        """Prefer the profile-aware AI; use exact rules when it is unavailable."""
        rules_result = self.matcher.match(text)
        rules_reason = self._audit_reason(rules_result, self.cfg.filters.exclude_symbol)
        if not text.strip():
            return rules_result, rules_reason
        if not self.cfg.ai_filter.enabled:
            return rules_result, "keyword rules (AI filter disabled): " + rules_reason
        self._prepare_profile_filter()
        if self._profile_filter_failed:
            return rules_result, "keyword fallback (agent_filter_jobs unavailable): " + rules_reason

        try:
            assert self._profile_filter is not None
            decision = await asyncio.to_thread(self._profile_filter.classify, text)
        except Exception as exc:  # noqa: BLE001 - preserve the keyword-only scan path
            self._profile_filter_failed = True
            log.warning(
                "agent_filter_jobs unavailable; using keyword rules for the rest of this run: %s",
                exc,
            )
            return rules_result, "keyword fallback (agent_filter_jobs unavailable): " + rules_reason

        label = "INCLUDE" if decision.include else "EXCLUDE"
        tag = f"agent_filter_jobs: {label}"
        policy_hits = (tag,) + tuple(rules_result.rule_hits)
        fallback_summary = f"keyword fallback would be {rules_result.decision.value.lower()}"
        if rules_result.rule_hits:
            fallback_summary += " (" + ", ".join(rules_result.rule_hits) + ")"
        ai_result = MatchResult(
            decision=Decision.INCLUDE if decision.include else Decision.EXCLUDE,
            matched_keyword=tag,
            matched_keywords=policy_hits,
            rule_hits=policy_hits,
            match_score=decision.score,
        )
        return ai_result, f"agent_filter_jobs {label}; {fallback_summary}"

    @staticmethod
    def message_text(message: Any) -> str:
        """Original post text with hidden Telegram text-entity URLs included."""
        body = str(getattr(message, "message", None) or getattr(message, "text", None) or "")
        entity_urls = [
            str(url) for entity in (getattr(message, "entities", None) or [])
            if (url := getattr(entity, "url", None))
        ]
        missing = [url for url in entity_urls if url not in body]
        return body + ("\n" + "\n".join(missing) if missing else "")

    async def audit_message(self, entity: Any, chat_id: int, title: str, message: Any) -> None:
        text = self.message_text(message)
        result, reason = await self._classify_text(text)
        self.store.record_scan_audit(
            chat_id=chat_id,
            chat_title=title,
            message_id=int(message.id),
            message_date=message.date.isoformat() if message.date else None,
            text=text,
            link=self.build_link(entity, message.id),
            decision=result.decision.value,
            reason=reason,
            matched_rules=result.rule_hits,
            match_score=result.match_score,
        )

    async def audit_history(self, start: datetime, end: datetime) -> int:
        """Audit a historical time range without changing checkpoints or review rows."""
        if end < start:
            raise ConfigError("Audit end date must be the same as or later than its start date.")
        self._prepare_profile_filter()
        await self.client.connect()
        try:
            await self.ensure_authorized()
            entities = await self.resolve_sources()
            total = 0
            for entity in entities:
                chat_id = utils.get_peer_id(entity)
                title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(chat_id)
                minimum = await self._anchor_id(entity, start)
                count = 0
                while True:
                    batch = [message async for message in self.client.iter_messages(
                        entity, reverse=True, min_id=minimum,
                        limit=self.cfg.scan.max_history_messages,
                    )]
                    if not batch:
                        break
                    stop_at_end = False
                    for message in batch:
                        if message.date is None:
                            continue
                        if message.date > end:
                            stop_at_end = True
                            break
                        if message.date < start or getattr(message, "action", None) is not None:
                            continue
                        await self.audit_message(entity, chat_id, title, message)
                        count += 1
                    if stop_at_end or len(batch) < self.cfg.scan.max_history_messages:
                        break
                    minimum = max(int(message.id) for message in batch)
                total += count
                safe_print(f"  {title}: audited {count} post(s)")
            return total
        finally:
            await self.client.disconnect()

    # ------------------------------------------------------------------ #
    # Source resolution
    # ------------------------------------------------------------------ #
    @staticmethod
    def _normalize_ref(ref: str) -> str:
        """Accept '@name', '-100…', 'https://t.me/name', 't.me/name/123', 't.me/+invite'."""
        value = ref.strip()
        if "t.me/" in value:
            value = value.split("t.me/", 1)[1]
        value = value.strip().strip("/")
        if value.startswith("+") or value.startswith("joinchat/"):
            return value
        if "/" in value:  # a link to a specific post -> keep just the channel
            value = value.split("/", 1)[0]
        return value

    async def _load_dialogs(self) -> None:
        """Build a lookup table of every chat we can see (needed for raw -100 ids)."""
        log.info("Building chat index from your dialog list (one time)...")
        index: Dict[str, Any] = {}
        async for dialog in self.client.iter_dialogs():
            entity = dialog.entity
            index[str(dialog.id)] = entity
            index[f"-100{entity.id}"] = entity
            if getattr(entity, "username", None):
                index[entity.username.lower()] = entity
        self._dialog_index = index
        log.info("Indexed %d chats.", len(index))

    async def resolve(self, ref: str) -> Any:
        cached = self._entity_cache.get(ref)
        if cached is not None:
            return cached

        normalized = self._normalize_ref(ref)

        # 1) Let Telethon resolve it (works for @username and known ids).
        candidates: List[Any] = [normalized]
        if normalized.lstrip("-").isdigit():
            candidates = [int(normalized)]
        for candidate in candidates:
            try:
                entity = await self.client.get_entity(candidate)
                self._entity_cache[ref] = entity
                return entity
            except (ValueError, errors.RPCError, TypeError):
                pass

        # 2) Fall back to an index of your dialogs.
        if self._dialog_index is None:
            try:
                await self._load_dialogs()
            except Exception as exc:  # noqa: BLE001 - any failure is non fatal here
                log.warning("Could not build dialog index: %s", exc)
                self._dialog_index = {}

        lookup_key = normalized.lstrip("@").lower()
        entity = (self._dialog_index or {}).get(lookup_key)
        if entity is not None:
            self._entity_cache[ref] = entity
            return entity

        raise ConfigError(
            f"Cannot resolve source {ref!r}. Make sure you are a member of that "
            "channel/group, or run `python main.py --chats` to copy its exact id."
        )

    async def resolve_sources(self) -> List[Any]:
        entities: List[Any] = []
        for ref in self.cfg.sources:
            try:
                entities.append(await self.resolve(ref))
            except Exception as exc:  # noqa: BLE001
                log.error("Skipping %s — %s", ref, exc)
        return entities

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def build_link(chat: Any, message_id: int) -> Optional[str]:
        username = getattr(chat, "username", None)
        if username:
            return f"https://t.me/{username}/{message_id}"

        # Private channels/supergroups: https://t.me/c/<internal_id>/<message_id>
        internal_id = getattr(chat, "id", None)
        if internal_id is None:
            try:
                peer_id = str(utils.get_peer_id(chat))
            except Exception:  # noqa: BLE001
                return None
            if peer_id.startswith("-100"):
                return f"https://t.me/c/{peer_id[4:]}/{message_id}"
            return None
        return f"https://t.me/c/{internal_id}/{message_id}"

    def _report_dry_run(self, title: str, rules: Any, link: Optional[str]) -> None:
        """Print one preview row, with the table header on the first match."""
        self._preview_index += 1
        self._preview_total += 1
        if not self._preview_header_shown:
            self._preview_header_shown = True
            safe_print("")
            safe_print(format_dry_run_header())
        safe_print(format_dry_run_match(self._preview_index, title, rules, link))

    async def _flood_sleep(self, exc: errors.FloodWaitError) -> None:
        seconds = int(getattr(exc, "seconds", 60)) + FLOOD_EXTRA_SLEEP
        log.warning("Telegram flood limit: sleeping %ds...", seconds)
        await asyncio.sleep(seconds)

    def _too_old(self, date: Optional[datetime]) -> bool:
        days = self.cfg.runtime.max_age_days
        if not days or date is None:
            return False
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date < datetime.now(timezone.utc) - timedelta(days=days)

    def _format_copy(self, chat: Any, message: Any, result: MatchResult, link: Optional[str]) -> str:
        name = getattr(chat, "title", None) or getattr(chat, "username", None) or str(message.chat_id)
        date = message.date.strftime("%Y-%m-%d %H:%M UTC") if message.date else ""
        try:
            header = self.cfg.saving.header.format(
                channel=name, date=date, keywords=", ".join(result.keywords), link=link or ""
            )
        except (KeyError, IndexError):
            header = f"🎯 {name} · {date}"

        parts: List[str] = []
        if header.strip():
            parts.append(header.strip())
        body = (message.text or "").strip()
        if body:
            parts.append(body)
        if self.cfg.saving.include_link and link:
            parts.append(link)
        return "\n\n".join(parts)

    # ------------------------------------------------------------------ #
    # Saving
    # ------------------------------------------------------------------ #
    async def save(self, chat: Any, message: Any, result: MatchResult) -> str:
        """Send one matched post to the destination. Returns the mode used."""
        destination = self.cfg.saving.destination
        mode = self.cfg.saving.mode
        link = self.build_link(chat, message.id)

        if mode in ("auto", "forward"):
            forwarded = False
            for attempt in (1, 2):
                try:
                    await self.client.forward_messages(destination, message)
                    forwarded = True
                    break
                except errors.FloodWaitError as exc:
                    if attempt == 2:
                        raise
                    await self._flood_sleep(exc)
                except Exception as exc:  # noqa: BLE001
                    if mode == "forward":
                        raise
                    log.warning(
                        "Forward blocked for message %s (%s) - falling back to copy.",
                        message.id,
                        type(exc).__name__,
                    )
                    break

            if forwarded:
                if self.cfg.saving.append_note:
                    try:
                        await self.client.send_message(
                            destination,
                            "🔎 matched: " + ", ".join(result.keywords),
                            link_preview=False,
                        )
                    except Exception as exc:  # noqa: BLE001 - the post itself is saved
                        log.warning("Could not send the matched-keywords note: %s", exc)
                return "forward"

        text = self._format_copy(chat, message, result, link)
        await self.client.send_message(destination, text, link_preview=False)
        return "copy"

    async def _save_with_retry(self, entity: Any, message: Any, result: MatchResult) -> str:
        try:
            return await self.save(entity, message, result)
        except errors.FloodWaitError as exc:
            await self._flood_sleep(exc)
            return await self.save(entity, message, result)

    # ------------------------------------------------------------------ #
    # Scan window
    # ------------------------------------------------------------------ #
    def window_for(self, chat_id: int) -> tuple[Optional[datetime], Optional[datetime], str]:
        """Return (start, end, mode) for this chat.

        ``start is None`` means "incremental": only messages newer than the
        stored message id are fetched.
        """
        scan = self.cfg.scan
        end = scan.to_date

        if scan.from_date is not None:
            # The explicit range wins over the stored checkpoint, but a window
            # larger than one batch must still advance pass by pass.
            start = scan.from_date
            progressed = self._progress.get(chat_id)
            if progressed is not None and progressed > start:
                start = progressed
            return start, end, "range"

        if scan.resume:
            checkpoint = self.store.get_checkpoint(chat_id)
            if checkpoint is not None:
                # Step back one second so a post sharing the checkpoint's
                # second is not skipped; duplicates are filtered by was_saved().
                return checkpoint - timedelta(seconds=1), end, "resume"

        return None, end, "incremental"

    async def _fetch_incremental(self, entity: Any, last_id: int) -> List[Any]:
        runtime = self.cfg.runtime
        if last_id:
            # oldest first, so a limited batch never leaves a gap
            return list(
                await self.client.get_messages(
                    entity,
                    min_id=last_id,
                    limit=runtime.max_messages_per_poll,
                    reverse=True,
                )
            )
        messages = await self.client.get_messages(entity, limit=runtime.initial_scan_limit)
        return list(reversed(messages))  # process oldest -> newest

    async def _anchor_id(self, entity: Any, start: datetime) -> int:
        """Id of the newest message at/before ``start`` (0 if the chat is younger).

        Anchoring by id (instead of relying on reverse+offset_date semantics)
        keeps the forward pagination below exact and gap-free.
        """
        result = await self.client.get_messages(
            entity, offset_date=start + timedelta(seconds=1), limit=1
        )
        if not result:
            return 0
        newest = result[0] if isinstance(result, (list, tuple)) else result
        return max(int(newest.id) - 1, 0)

    async def _fetch_window(
        self, entity: Any, start: datetime, end: Optional[datetime]
    ) -> List[Any]:
        """Every message with ``start <= date <= end``, oldest first.

        Walks forward from ``start`` (bounded by ``max_history_messages``), so a
        big window is consumed in successive passes without ever skipping a
        post: the checkpoint advances to the newest message of each batch.
        """
        cap = self.cfg.scan.max_history_messages
        min_id = await self._anchor_id(entity, start)
        collected: List[Any] = []
        stopped_at_end = False

        async for message in self.client.iter_messages(
            entity, reverse=True, min_id=min_id, limit=cap
        ):
            if message.date is None:
                continue
            if end is not None and message.date > end:
                stopped_at_end = True
                break
            if message.date < start:  # the anchor sits just before the window
                continue
            collected.append(message)

        if len(collected) >= cap and not stopped_at_end:
            log.warning(
                "History window hit the %d-message cap for %s; the rest is "
                "picked up by the next pass (nothing is skipped). If you use "
                "--once, raise scan.max_history_messages or omit --once so the "
                "window is consumed in batches.",
                cap,
                getattr(entity, "title", entity),
            )

        return collected

    async def fetch_messages(self, entity: Any) -> FetchResult:
        chat_id = utils.get_peer_id(entity)
        start, end, mode = self.window_for(chat_id)
        try:
            if start is None:
                messages = await self._fetch_incremental(
                    entity, self.store.get_last_message_id(chat_id)
                )
            else:
                messages = await self._fetch_window(entity, start, end)
        except errors.FloodWaitError as exc:
            await self._flood_sleep(exc)
            return FetchResult([], mode, start, end)
        except Exception as exc:  # noqa: BLE001
            log.error(
                "Could not fetch messages from %s: %s", getattr(entity, "title", entity), exc
            )
            return FetchResult([], mode, start, end)

        log.debug(
            "%s: %d message(s), mode=%s, window=%s..%s",
            getattr(entity, "title", entity),
            len(messages),
            mode,
            start.isoformat() if start else "cursor",
            end.isoformat() if end else "now",
        )
        return FetchResult(messages, mode, start, end)

    # ------------------------------------------------------------------ #
    # Read state
    # ------------------------------------------------------------------ #
    async def mark_read(self, entity: Any, title: str, max_id: int) -> None:
        """Mark everything up to ``max_id`` as read (best effort)."""
        try:
            await self.client.send_read_acknowledge(entity, max_id=max_id)
            log.debug("[%s] marked as read up to #%s", title, max_id)
        except errors.FloodWaitError as exc:
            await self._flood_sleep(exc)
        except Exception as exc:  # noqa: BLE001 - cosmetic, never fail the scan
            log.warning("[%s] could not mark as read: %s", title, exc)

    # ------------------------------------------------------------------ #
    # Scanning
    # ------------------------------------------------------------------ #
    async def scan_chat(self, entity: Any) -> int:
        chat_id = utils.get_peer_id(entity)
        title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(chat_id)

        fetched = await self.fetch_messages(entity)
        messages = fetched.messages
        if not messages:
            return 0

        saved_count = 0
        highest_id = self.store.get_last_message_id(chat_id)

        for message in messages:
            highest_id = max(highest_id, message.id)

            if getattr(message, "action", None) is not None:  # service message (join, pin…)
                continue
            if fetched.mode == "incremental" and self._too_old(message.date):
                continue

            message_text = self.message_text(message)
            result, audit_reason = await self._classify_text(message_text)
            if not self.cfg.runtime.dry_run:
                self.store.record_scan_audit(
                    chat_id=chat_id,
                    chat_title=title,
                    message_id=int(message.id),
                    message_date=message.date.isoformat() if message.date else None,
                    text=message_text,
                    link=self.build_link(entity, message.id),
                    decision=result.decision.value,
                    reason=audit_reason,
                    matched_rules=result.rule_hits,
                    match_score=result.match_score,
                )
            if not result.matched:
                if result.excluded_by:
                    log.debug("[%s] #%s excluded by %r", title, message.id, result.excluded_by)
                continue

            # Already recorded? Skip it, whether the match went to Saved
            # Messages or only to the local review list. --replace-saved is the
            # explicit opt-out.
            if not self.cfg.runtime.replace_saved and self.store.was_saved(chat_id, message.id):
                log.debug("[%s] #%s already saved, skipping", title, message.id)
                continue

            if self.cfg.runtime.dry_run:
                self._report_dry_run(
                    title, result.keywords, self.build_link(entity, message.id)
                )
                continue

            key = (chat_id, message.id)
            try:
                used_mode = await self._save_with_retry(entity, message, result) if self.cfg.runtime.save_to_telegram else "local"
            except Exception as exc:  # noqa: BLE001
                failures = self._failed_saves.get(key, 0) + 1
                self._failed_saves[key] = failures
                if failures >= MAX_SAVE_ATTEMPTS:
                    # Don't let one broken post block the channel forever.
                    self._failed_saves.pop(key, None)
                    log.error(
                        "[%s] #%s could not be saved after %d attempts, giving up: %s",
                        title, message.id, failures, exc,
                    )
                    continue
                log.error(
                    "[%s] #%s could not be saved (attempt %d), retrying next cycle: %s",
                    title, message.id, failures, exc,
                )
                highest_id = message.id - 1  # keep the cursor here so it is retried
                break
            self._failed_saves.pop(key, None)

            deadline = extract_deadline(message.text)
            deadline_str = deadline.isoformat() if deadline else None

            inserted = self.store.record_saved(
                chat_id=chat_id,
                chat_title=title,
                message_id=message.id,
                message_date=message.date.isoformat() if message.date else None,
                matched=result.keywords,
                mode=used_mode,
                link=self.build_link(entity, message.id),
                deadline=deadline_str,
                match_score=result.match_score,
                replace=self.cfg.runtime.replace_saved,
            )
            if not inserted:
                log.debug("[%s] #%s was already recorded, skipping", title, message.id)
                continue
            saved_count += 1
            deadline_tag = f" ⏰ deadline {deadline}" if deadline else ""
            safe_print(f"  ✓ {title} #{message.id} → {'Saved Messages' if self.cfg.runtime.save_to_telegram else 'local review list'} ({', '.join(result.keywords)}){deadline_tag}")
            log.info(
                "saved chat=%s msg=%s keywords=%s mode=%s",
                title,
                message.id,
                result.keywords,
                used_mode,
            )

        # A dry run must not consume the history window: leave the checkpoint
        # and the message cursor untouched, so the next real run (or another
        # dry run) still sees exactly the same posts.
        if not self.cfg.runtime.dry_run:
            # Advance the checkpoint to the newest message we actually finished.
            finished = [m for m in messages if m.id <= highest_id and m.date]
            scanned_until = max((m.date for m in finished), default=None)

            if scanned_until is not None:
                previous = self._progress.get(chat_id)
                if previous is None or scanned_until > previous:
                    self._progress[chat_id] = scanned_until

            if highest_id or scanned_until:
                self.store.set_checkpoint(
                    chat_id,
                    title=title,
                    scanned_until=scanned_until,
                    last_message_id=highest_id,
                )

        if self.cfg.scan.mark_as_read and highest_id and not self.cfg.runtime.dry_run:
            await self.mark_read(entity, title, highest_id)

        return saved_count

    async def scan_cycle(self) -> int:
        entities = await self.resolve_sources()
        total = 0
        self._preview_index = 0
        self._preview_header_shown = False
        for entity in entities:
            try:
                total += await self.scan_chat(entity)
            except errors.FloodWaitError as exc:
                await self._flood_sleep(exc)
            except Exception as exc:  # noqa: BLE001
                log.error("Scan failed for %s: %s", getattr(entity, "title", entity), exc)
        return total

    # ------------------------------------------------------------------ #
    # Main loop
    # ------------------------------------------------------------------ #
    def describe_scan(self) -> str:
        scan = self.cfg.scan
        if scan.from_date is not None:
            start = f"from {scan.from_date:%Y-%m-%d %H:%M:%S %Z}"
        elif scan.resume:
            start = "from each chat's checkpoint"
        else:
            start = "new posts only"
        end = f"to {scan.to_date:%Y-%m-%d %H:%M:%S %Z}" if scan.to_date else "to now"
        read = "mark as read" if scan.mark_as_read else "leave unread"
        return f"{start} {end} · {read}"

    def window_complete(self) -> bool:
        """True when an explicit end date has already passed."""
        to_date = self.cfg.scan.to_date
        if to_date is None:
            return False
        return to_date <= datetime.now(timezone.utc)

    async def run(self, once: bool = False) -> None:
        try:
            self._prepare_profile_filter()
            await self.connect()
            if self.cfg.runtime.dry_run:
                mode, destination = "DRY-RUN", "nothing (dry run)"
            elif self.cfg.runtime.save_to_telegram:
                mode, destination = self.cfg.saving.mode, self.cfg.saving.destination
            else:
                mode, destination = "local", "local review list (use --review)"
            safe_print(
                f"Watching {len(self.cfg.sources)} source(s) · saving mode: {mode} · "
                f"destination: {destination}"
            )
            safe_print(f"Scan: {self.describe_scan()}")
            if not once:
                safe_print(f"Polling every {self.cfg.runtime.poll_interval_seconds}s. Press Ctrl+C to stop.\n")
            while True:
                started = datetime.now()
                saved = await self.scan_cycle()
                elapsed = (datetime.now() - started).total_seconds()
                log.info("cycle done: %d saved in %.1fs", saved, elapsed)
                if once:
                    if self.cfg.runtime.dry_run:
                        safe_print(
                            f"Done. {self._preview_total} matching post(s) would be "
                            "saved (dry run — nothing written)."
                        )
                    else:
                        safe_print(f"Done. {saved} new matching post(s) saved.")
                    break
                if self.window_complete():
                    safe_print(
                        f"Date window complete (end {self.cfg.scan.to_date:%Y-%m-%d %H:%M:%S %Z}). "
                        f"{saved} post(s) saved this pass. Stopping."
                    )
                    break
                if saved == 0:
                    log.debug("nothing new (%.1fs)", elapsed)
                await asyncio.sleep(self.cfg.runtime.poll_interval_seconds)
        finally:
            await self.disconnect()
            self.store.close()
