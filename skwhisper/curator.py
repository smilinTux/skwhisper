"""Context Curator — surfaces relevant memories before sessions."""

import logging
from pathlib import Path
from datetime import datetime, timezone

from .clients.factory import make_vector_client
from .clients.sqlite_recency import SQLiteRecencyClient
from .patterns import (
    load_patterns,
    get_hot_topics,
    get_repeated_questions,
    get_sensitive_people,
)
from .sensitive_names import mentions, sensitive_name_keys
from .watcher import extract_messages
from .config import Config
from . import health

log = logging.getLogger("skwhisper.curator")


def _get_recent_memories(config: Config) -> list[dict]:
    """Pull the newest memories from the SQLite recency layer (best-effort)."""
    index_db = config.memory_dir / "index.db"
    recent = SQLiteRecencyClient(index_db).recent(limit=config.recent_k)
    log.info("Recency feed: %d recent memories from SQLite index", len(recent))
    return recent


async def curate_context(config: Config) -> str:
    """
    Generate a curated whisper context file. Two complementary memory feeds:
      - **Recency** (SQLite `index.db`): the latest memories / recent sessions — a fast,
        local, dependency-light structured query. "What just happened."
      - **Semantic** (skmem-pg, hybrid vec+BM25): memories relevant to the recent
        conversation. "What's relevant from all history."
    Returns the whisper content as a string.
    """
    pgmem = make_vector_client(config)

    try:
        # 0. Recency feed — always available, even with no live conversation context.
        recent_memories = _get_recent_memories(config)

        # 1. Gather recent conversation context (anchor for semantic search)
        recent_text = _get_recent_context(config)
        # 4. Pattern data (from local state files — no pg dependency)
        hot_topics = get_hot_topics(config.state_dir, top_n=1000, session_type="human")
        repeated_qs = get_repeated_questions(config.state_dir, min_count=2)
        sens_sessions, sens_names, sens_ok = load_sensitivity(config)
        if sens_ok:
            hot_topics = _drop_sensitive_topics(hot_topics, sens_sessions, sens_names)[
                :10
            ]
            repeated_qs = _drop_sensitive_questions(repeated_qs, sens_names)
        else:
            # Fail CLOSED: with the sensitivity sources unreadable, nothing
            # digest-derived may reach whisper.md.
            log.warning(
                "Sensitivity sources unreadable: omitting digest-derived sections"
            )
            hot_topics, repeated_qs = [], []

        # 2–3. Semantic feed (skmem-pg). Best-effort: if pg/embed is unreachable we
        # STILL write whisper from the recency feed + patterns — resilience is the point
        # of splitting the relational (SQLite) and semantic (pg) layers.
        results: list[dict] = []
        relevant_down: str | None = None
        phase = "embed"
        if recent_text:
            try:
                embed_text = recent_text[:1500]
                log.info("Embedding recent context (%d chars)...", len(embed_text))
                vector = await pgmem.embed(embed_text)
                phase = "search"
                log.info(
                    "Searching local pg (hybrid vec+BM25) for relevant memories..."
                )
                results = await pgmem.search(embed_text, vector, top_k=config.top_k)
                log.info("Found %d relevant memories", len(results))
                health.record(config.state_dir, "vector_read", True)
            except Exception as e:
                relevant_down = _failure_cause(e, phase)
                health.record(
                    config.state_dir,
                    "vector_read",
                    False,
                    f"semantic feed failed: {relevant_down}",
                )
                log.warning(
                    "Semantic feed (skmem-pg) unavailable (%s), "
                    "whisper from recency + patterns only",
                    relevant_down,
                )
        else:
            log.info("No recent conversation context — semantic feed skipped")

        # 5. Build whisper (recency + semantic + patterns)
        whisper = _build_whisper(
            config,
            results,
            hot_topics,
            repeated_qs,
            [],
            recent_memories,
            sens_names,
            sens_ok,
            relevant_down=relevant_down,
        )
        warn = health.banner(config.state_dir)
        if warn:
            head, sep, rest = whisper.partition("\n\n> Auto-generated")
            whisper = f"{head}\n\n{warn}\n\n> Auto-generated{rest}"

        # 6. Write to file
        whisper_path = config.state_dir / "whisper.md"
        if _unchanged(whisper_path, whisper):
            log.info("whisper context unchanged, not rewriting %s", whisper_path)
        else:
            whisper_path.write_text(whisper)
            log.info("Wrote whisper context: %s (%d chars)", whisper_path, len(whisper))

        return whisper

    finally:
        await pgmem.close()


def _body(text: str) -> str:
    """whisper.md without the lines that carry the generation timestamp (header and footer)."""
    lines = text.split("\n")
    if lines and lines[0].startswith("# SKWhisper Context"):
        lines = lines[1:]
    return "\n".join(ln for ln in lines if not ln.startswith("_Generated by SKWhisper"))


def _unchanged(path: Path, new: str) -> bool:
    """True when path already holds new, ignoring the timestamp lines.

    Both the header and the footer change every run, so comparing them would
    defeat the check and rewrite the file (and its Syncthing copies) each tick."""
    try:
        return _body(path.read_text()) == _body(new)
    except (OSError, ValueError):  # unreadable or not valid UTF-8: treat as changed so it heals
        return False


def _sensitive_names(config: Config, sens_tags: set[str]) -> set[str]:
    """Whole-word name keys that must never reach whisper.md (see sensitive_names)."""
    pat = load_patterns(config.state_dir)
    people = pat.get("entities", {}).get("people", {})
    return sensitive_name_keys(
        sens_tags, get_sensitive_people(config.state_dir), people
    )


def load_sensitivity(config: Config) -> tuple[set[str], set[str], bool]:
    """(sensitive session ids, sensitive name keys, ok). ok False means fail closed."""
    sessions, tags, ok = SQLiteRecencyClient(
        config.memory_dir / "index.db"
    ).sensitive_digest_refs()
    if not ok:
        return set(), set(), False
    return sessions, _sensitive_names(config, tags), True


def drop_sensitive_entries(entries: dict, keys: set[str]) -> dict:
    """Render-time filter for name-keyed pattern dicts (people, projects). Never rewrites patterns.json."""
    return {n: c for n, c in entries.items() if not mentions(n, keys)}


def _drop_sensitive_topics(
    topics: list[dict], sessions: set[str], name_keys: set[str]
) -> list[dict]:
    return [
        t
        for t in topics
        if not (set(t.get("sessions", [])) & sessions)
        and not mentions(t["topic"], name_keys)
    ]


def _drop_sensitive_questions(questions: list[dict], name_keys: set[str]) -> list[dict]:
    return [q for q in questions if not mentions(q["question"], name_keys)]


_PG_AUTH_MARKERS = ("authentication failed", "password authentication")


def _pg_auth_rejected(exc: BaseException) -> bool:
    """libpq reports a rejected login as OperationalError with no sqlstate.

    Match only; the message is never copied into output.
    """
    msg = str(exc).lower()
    if any(m in msg for m in _PG_AUTH_MARKERS):
        return True
    return "role" in msg and "does not exist" in msg


def _failure_cause(exc: BaseException, phase: str) -> str:
    """Name the failed source by PHASE (embed or pg search), then by exception type.

    Never includes the message, DSN, user or host.
    """
    mro = {f"{c.__module__.split('.')[0]}.{c.__name__}" for c in type(exc).__mro__}
    if phase == "embed":
        if "httpx.TimeoutException" in mro:
            return "embedding service timed out"
        if "httpx.HTTPStatusError" in mro:
            return "embedding service returned an error"
        if "httpx.TransportError" in mro or "httpx.RequestError" in mro:
            return "embedding service unreachable"
        return "embedding service failed"
    if any(m.startswith("psycopg.") for m in mro):
        state = str(getattr(exc, "sqlstate", "") or "")
        if state.startswith(
            "28"
        ):  # invalid_authorization_specification, invalid_password
            return "postgres auth failed"
        if "psycopg.OperationalError" in mro and not state:
            # connect phase: no sqlstate for refused, DNS, timeout AND for a rejected login
            return (
                "postgres auth failed"
                if _pg_auth_rejected(exc)
                else "postgres unreachable"
            )
        return "postgres query failed"
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return "postgres unreachable"
    return "search failed"


def _is_cron_session(path: Path) -> bool:
    """Detect if a session was triggered by cron (automated, not human-driven)."""
    import json

    try:
        with open(path) as f:
            for i, line in enumerate(f):
                if i > 15:  # Only check first few lines
                    break
                try:
                    entry = json.loads(line.strip())
                    # Cron sessions have [cron:...] markers in early messages
                    text = entry.get("message", {}).get("content", "")
                    if isinstance(text, str) and "[cron:" in text:
                        return True
                    # Also check for common cron task patterns
                    if isinstance(text, str) and any(
                        kw in text.lower()
                        for kw in [
                            "moltbook reply sprint",
                            "self-reflection: review",
                            "morning-motivation",
                            "comms-check",
                            "gmail-check",
                        ]
                    ):
                        return True
                except (json.JSONDecodeError, KeyError):
                    continue
    except OSError:
        pass
    return False


def _get_recent_context(config: Config) -> str:
    """Extract text from the most recent active sessions, prioritizing human-driven ones."""
    # Get most recent active .jsonl files by mtime (sessions_dir plus the
    # session_dirs roots). A symlink whose transcript was pruned dangles, and
    # one unreadable entry must never abort curation, so skip anything that
    # cannot be stat'd.
    from .watcher import session_files

    stamped = []
    for p in session_files(config):
        try:
            stamped.append((p.stat().st_mtime, p))
        except OSError:
            continue
    active = [p for _, p in sorted(stamped, key=lambda t: t[0], reverse=True)]

    # Separate human-driven sessions from cron/automated sessions
    human_sessions = []
    cron_sessions = []
    for path in active[:20]:  # Check last 20 sessions
        if _is_cron_session(path):
            cron_sessions.append(path)
        else:
            human_sessions.append(path)

    # Prioritize: 2 human sessions + 1 cron (for variety), or all human if enough
    selected = human_sessions[:2]
    if len(selected) < 3 and cron_sessions:
        selected.append(cron_sessions[0])
    elif len(human_sessions) >= 3:
        selected = human_sessions[:3]

    log.info(
        "Context selection: %d human, %d cron (from %d checked)",
        len([s for s in selected if s in human_sessions]),
        len([s for s in selected if s in cron_sessions]),
        min(len(active), 20),
    )

    all_text = []
    for path in selected:
        messages, _ = extract_messages(path, 0)
        for msg in messages[-20:]:  # Last 20 messages per session
            role = config.user_label if msg["role"] == "user" else config.agent_label
            all_text.append(f"{role}: {msg['text'][:500]}")

    return "\n".join(all_text)[:8000]


def _build_whisper(
    config: Config,
    memory_results: list[dict],
    hot_topics: list[dict],
    repeated_questions: list[dict],
    suggestions: list[str],
    recent_memories: list[dict] | None = None,
    sensitive_names: set[str] | None = None,
    sensitive_ok: bool = True,
    relevant_down: str | None = None,
) -> str:
    """Build the whisper.md content."""
    recent_memories = recent_memories or []
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    lines = [
        f"# SKWhisper Context — {now}",
        "",
        "> Auto-generated subconscious context. Read-only.",
        "",
    ]

    # Recent memories (recency layer — SQLite index; "what just happened")
    if recent_memories:
        _TIER_LABEL = {"today": "Today", "yesterday": "Yesterday", "week": "This week"}
        lines.append("## Recent Memories (latest activity)")
        lines.append("")
        for r in recent_memories:
            tier = _TIER_LABEL.get(r.get("context_tier", ""), r.get("context_tier", ""))
            title = r.get("title") or "untitled"
            preview = (r.get("summary") or r.get("content_preview") or "")[:160]
            tag = f"[{tier}] " if tier else ""
            lines.append(f"- {tag}**{title}**")
            if preview:
                lines.append(f"  {preview}")
        lines.append("")

    # Relevant memories. A failed source keeps its header and says why: a silently
    # missing section reads as "nothing relevant" to the session that loads this file.
    if relevant_down and not memory_results:
        log.warning("Relevant Memories section: source unavailable (%s)", relevant_down)
        lines.append("## Relevant Memories")
        lines.append("")
        lines.append(
            f"_source unavailable: {relevant_down}. Not 'nothing relevant'; "
            "Recent Memories above come from the local index._"
        )
        lines.append("")
    elif memory_results:
        lines.append("## Relevant Memories")
        lines.append("")
        for r in memory_results[:10]:
            payload = r.get("payload", {})
            title = payload.get("title", "untitled")
            content = payload.get("content", "")[:200]
            score = r.get("score", 0)
            tags = ", ".join(payload.get("tags", [])[:5])
            lines.append(f"- **{title}** (relevance: {score:.2f})")
            if content:
                lines.append(f"  {content}")
            if tags:
                lines.append(f"  _Tags: {tags}_")
            lines.append("")

    unavailable = "_source unavailable: sensitivity index unreadable._"
    if not sensitive_ok:
        for header in (
            "Hot Topics (recurring)",
            "Repeated Questions",
            "Frequently Mentioned People",
        ):
            lines += [f"## {header}", "", unavailable, ""]
        hot_topics, repeated_questions = [], []

    # Recurring patterns
    if hot_topics:
        lines.append("## Hot Topics (recurring)")
        lines.append("")
        for t in hot_topics[:10]:
            lines.append(
                f"- **{t['topic']}**: mentioned {t['count']}x (last: {t.get('last', '?')})"
            )
        lines.append("")

    # Repeated questions
    if repeated_questions:
        lines.append("## Repeated Questions")
        lines.append("")
        for q in repeated_questions[:5]:
            lines.append(
                f'- "{q["question"]}": asked {q["count"]}x (last: {q.get("last_asked", "?")})'
            )
        lines.append("")

    # Patterns summary
    patterns = load_patterns(config.state_dir)
    people = {
        n: c
        for n, c in patterns.get("entities", {}).get("people", {}).items()
        if not mentions(n, sensitive_names or set())
    }
    if people and sensitive_ok:
        top_people = sorted(people.items(), key=lambda x: x[1], reverse=True)[:10]
        lines.append("## Frequently Mentioned People")
        lines.append("")
        for name, count in top_people:
            lines.append(f"- {name}: {count} mentions")
        lines.append("")

    if not memory_results and not hot_topics and not recent_memories:
        lines.append("_No patterns detected yet. SKWhisper is still learning._")
        lines.append("")

    lines.append(f"---")
    lines.append(f"_Generated by SKWhisper v0.1.0 at {now}_")
    return "\n".join(lines)
