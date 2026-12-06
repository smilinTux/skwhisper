"""Transcript Watcher — monitors and digests OpenClaw session transcripts."""

import fnmatch
import json
import time
import logging
from pathlib import Path
from datetime import datetime, timezone

from .config import Config

log = logging.getLogger("skwhisper.watcher")

# Keywords that indicate an automated/cron session rather than a human conversation
_CRON_KEYWORDS = (
    "[cron:",
    "moltbook",
    "heartbeat",
    "reply sprint",
    "self-reflection: review",
    "morning-motivation",
    "comms-check",
    "gmail-check",
)


# Session sources (Hermes `sessions.source`, legacy Hermes `platform`) that are
# automation, not a conversation with the agent's human.
AUTOMATED_SOURCES = frozenset({"cron", "subagent", "oneshot", "system"})


# Text part types across harnesses (Codex uses input_text / output_text).
_TEXT_PART_TYPES = ("text", "input_text", "output_text")
_INJECTED_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<user_instructions>",
    "<permissions instructions>",
)


_headless_cache: dict[Path, bool] = {}


def is_headless_session(path: Path, scan_lines: int = 40) -> bool:
    """True for a headless one-shot transcript: Claude Code `claude -p` or an
    SDK program (entrypoint ``sdk-*``) and `codex exec` (session_meta
    originator ``codex_exec`` or source ``exec``). T3 Code threads (entrypoint
    ``t3-code``, originator ``T3 Code``) and interactive CLI sessions are not
    headless. Decided from the first lines, cached per path."""
    if path in _headless_cache:
        return _headless_cache[path]
    verdict = None
    try:
        with open(path, "r") as f:
            for _ in range(scan_lines):
                line = f.readline()
                if not line:
                    break
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                if entry.get("type") == "session_meta" and isinstance(entry.get("payload"), dict):
                    meta = entry["payload"]
                    verdict = meta.get("originator") == "codex_exec" or meta.get("source") == "exec"
                    break
                entrypoint = entry.get("entrypoint")
                if isinstance(entrypoint, str) and entrypoint:
                    verdict = entrypoint.startswith("sdk-")
                    break
    except OSError:
        return False
    if verdict is None:
        return False  # undecided yet (file still short): check again later
    _headless_cache[path] = verdict
    return verdict


def session_files(config: Config, now: float | None = None) -> list[Path]:
    """Every live transcript to scan: *.jsonl directly in sessions_dir plus
    *.jsonl anywhere under each session_dirs root. Subagent transcripts are
    skipped (their parent session already carries the work), a file reached
    twice (sessions_dir symlink and its target) is listed once, and files
    older than session_max_age_days are left out when that limit is set."""
    max_age = int(getattr(config, "session_max_age_days", 0) or 0) * 86400
    now = time.time() if now is None else now
    candidates = list(config.sessions_dir.glob("*.jsonl"))
    for root in getattr(config, "session_dirs", []) or []:
        root = Path(root)
        if root.is_dir():
            candidates.extend(p for p in root.rglob("*.jsonl") if "subagents" not in p.parts)
    excludes = list(getattr(config, "session_exclude_globs", []) or [])
    skip_headless = bool(getattr(config, "skip_headless_sessions", False))
    seen: set[Path] = set()
    files = []
    for path in sorted(candidates):
        if excludes and any(fnmatch.fnmatch(str(path), pat) for pat in excludes):
            continue
        try:
            real = path.resolve()
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if real in seen or (max_age and now - mtime > max_age):
            continue
        if skip_headless and is_headless_session(path):
            continue
        seen.add(real)
        files.append(path)
    return files


def read_session_meta(path: Path | None) -> dict | None:
    """Return the session_meta header of a transcript, if it has one.

    Two shapes: the state.db exporter writes ``{"type": "session_meta", "source": ...}``
    and legacy Hermes JSONL starts with ``{"role": "session_meta", "platform": ...}``.
    Claude Code / OpenClaw transcripts have no such header (returns None)."""
    if path is None:
        return None
    try:
        with open(path, "r") as f:
            first = f.readline()
        entry = json.loads(first)
    except (OSError, ValueError):
        return None
    if isinstance(entry, dict) and "session_meta" in (entry.get("type"), entry.get("role")):
        return entry
    return None


def classify_session(messages: list[dict], path: Path | None = None) -> str:
    """
    Classify a session as 'human' or 'cron'.

    Primary signal: the session's own source metadata (Hermes marks cron,
    subagent and oneshot sessions). When present it is authoritative, so a
    short real chat is never mistaken for automation.
    Fallback for transcripts without metadata: automation markers in the early
    messages. Length is deliberately NOT a signal: a two-line question is as
    real as a two-hour session.

    Returns 'cron' or 'human'.
    """
    meta = read_session_meta(path)
    if meta is not None:
        source = str(meta.get("source") or meta.get("platform") or "").lower()
        if source:
            return "cron" if source in AUTOMATED_SOURCES else "human"

    for msg in messages[:10]:
        text = msg.get("text", "").lower()
        if any(kw in text for kw in _CRON_KEYWORDS):
            return "cron"

    return "human"


def load_state(state_dir: Path) -> dict:
    """Load watcher state (offsets per session file)."""
    state_file = state_dir / "state.json"
    if state_file.exists():
        try:
            return json.loads(state_file.read_text())
        except (json.JSONDecodeError, OSError):
            log.warning("Corrupted state.json, starting fresh")
    return {"sessions": {}, "last_run": None}


def save_state(state_dir: Path, state: dict):
    """Persist watcher state."""
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    state_file = state_dir / "state.json"
    state_file.write_text(json.dumps(state, indent=2))


def extract_messages(jsonl_path: Path, offset: int = 0) -> tuple[list[dict], int]:
    """
    Extract conversational messages from a session JSONL file.
    Returns (messages, new_offset).
    """
    messages = []
    new_offset = offset

    try:
        with open(jsonl_path, "r") as f:
            f.seek(offset)
            while True:
                line = f.readline()
                if not line or not line.endswith("\n"):
                    # EOF, or a line still being written: leave it for next time.
                    break
                new_offset = f.tell()
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # Accept three schemas:
                #   - OpenClaw legacy: entry.type == "message", message.{role,content}
                #   - Claude Code:     entry.type == "user" | "assistant", message.{role,content}
                #   - Hermes:          entry.role at top level, content at top level
                #                      (no "type", no "message" wrapper). Skip session_meta.
                #   - Codex:           entry.type == "response_item",
                #                      payload.{type: "message", role, content}
                entry_type = entry.get("type")
                top_role = entry.get("role")
                payload = entry.get("payload")
                if entry_type == "response_item" and isinstance(payload, dict):
                    if payload.get("type") != "message":
                        continue  # reasoning, tool calls and their outputs
                    msg = payload
                elif entry_type == "message":
                    msg = entry.get("message", {})
                elif entry_type in ("user", "assistant"):
                    msg = entry.get("message", {}) or {"role": entry_type, "content": entry.get("content", "")}
                elif top_role in ("user", "assistant") and entry_type is None:
                    # Hermes shape — use top-level role + content
                    msg = {"role": top_role, "content": entry.get("content", "")}
                else:
                    # Includes Hermes session_meta and any unknown line types
                    continue

                role = msg.get("role", "")
                if not role and entry_type in ("user", "assistant"):
                    role = entry_type

                # Only keep user and assistant messages (skip toolResult)
                if role not in ("user", "assistant"):
                    continue

                # Extract text content
                content = msg.get("content", "")
                if isinstance(content, list):
                    # Content array — extract text parts only
                    text_parts = []
                    for part in content:
                        if isinstance(part, dict) and part.get("type") in _TEXT_PART_TYPES:
                            text_parts.append(part.get("text", ""))
                        elif isinstance(part, str):
                            text_parts.append(part)
                    content = "\n".join(text_parts)

                if not content or len(content) < 10:
                    continue

                # Skip rehydration preambles (system context, not conversation)
                if content.startswith("[SKMemory —") or content.startswith("=== Memory Rehydration"):
                    continue
                # Skip harness-injected instructions sent in a user turn (Codex
                # puts AGENTS.md and its environment block there).
                if role == "user" and content.lstrip().startswith(_INJECTED_PREFIXES):
                    continue

                messages.append({
                    "role": role,
                    "text": content[:5000],  # Cap per-message length
                    "timestamp": entry.get("timestamp", ""),
                })
    except (OSError, IOError) as e:
        log.error("Error reading %s: %s", jsonl_path, e)

    return messages, new_offset


def _continuation(path: Path, session_id: str, session_state: dict, config: Config, now: float) -> dict | None:
    """A digested session that kept going (same Hermes chat, resumed Claude Code
    session): digest only what was added after the digested offset, once idle."""
    offset = session_state.get("offset", 0)
    try:
        st = path.stat()
    except OSError:
        return None
    if offset <= 0 or st.st_size <= offset or now - st.st_mtime < config.idle_threshold:
        return None
    messages, new_offset = extract_messages(path, offset)
    if len(messages) < config.min_messages:
        return None
    return {
        "path": path,
        "session_id": session_id,
        "messages": messages,
        "new_offset": new_offset,
        "start_offset": offset,
        "is_idle": True,
        "continuation": True,
    }


def scan_sessions(config: Config) -> list[dict]:
    """
    Scan for sessions that need digesting.
    Returns list of {path, session_id, messages, new_offset, is_idle}.
    """
    sessions_dir = config.sessions_dir
    state = load_state(config.state_dir)
    now = time.time()
    results = []

    # Scan active .jsonl files
    for path in session_files(config, now):
        session_id = path.stem
        session_state = state.get("sessions", {}).get(session_id, {})

        if session_state.get("digested"):
            cont = _continuation(path, session_id, session_state, config, now)
            if cont:
                results.append(cont)
            continue

        offset = session_state.get("offset", 0)
        last_seen = session_state.get("last_seen", 0)

        # Check file modification time
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue

        # Only process if file changed since last check
        if mtime <= last_seen and offset > 0:
            # Check if idle long enough to digest
            idle_seconds = now - mtime
            if idle_seconds >= config.idle_threshold:
                # Collect ALL messages for digestion
                all_messages, _ = extract_messages(path, 0)
                if len(all_messages) >= config.min_messages:
                    results.append({
                        "path": path,
                        "session_id": session_id,
                        "messages": all_messages,
                        "new_offset": _,
                        "is_idle": True,
                    })
            continue

        # File has new content — extract new messages
        messages, new_offset = extract_messages(path, offset)

        if messages:
            # Update state
            if "sessions" not in state:
                state["sessions"] = {}
            state["sessions"][session_id] = {
                "offset": new_offset,
                "last_seen": mtime,
                "message_count": session_state.get("message_count", 0) + len(messages),
            }

            # Check if idle enough for digestion
            idle_seconds = now - mtime
            if idle_seconds >= config.idle_threshold:
                # Get all messages for full digestion
                all_messages, final_offset = extract_messages(path, 0)
                if len(all_messages) >= config.min_messages:
                    results.append({
                        "path": path,
                        "session_id": session_id,
                        "messages": all_messages,
                        "new_offset": final_offset,
                        "is_idle": True,
                    })
        else:
            # No new messages but update last_seen
            if "sessions" not in state:
                state["sessions"] = {}
            state["sessions"][session_id] = {
                "offset": offset,
                "last_seen": mtime,
                "message_count": session_state.get("message_count", 0),
            }

    # Also scan deleted/archived sessions that weren't digested
    for suffix in ("*.deleted.*", "*.archived.*"):
        for path in sessions_dir.glob(suffix):
            # Extract session ID from filename like "uuid.jsonl.deleted.timestamp"
            parts = path.name.split(".")
            if len(parts) >= 2:
                session_id = parts[0]
            else:
                continue

            session_state = state.get("sessions", {}).get(session_id, {})
            if session_state.get("digested"):
                continue

            all_messages, final_offset = extract_messages(path, 0)
            if len(all_messages) >= config.min_messages:
                results.append({
                    "path": path,
                    "session_id": session_id,
                    "messages": all_messages,
                    "new_offset": final_offset,
                    "is_idle": True,
                })

    save_state(config.state_dir, state)
    return results


def format_messages_for_summary(messages: list[dict], max_chars: int = 15000, user_label: str = "User", agent_label: str = "Agent") -> str:
    """Format extracted messages into a text block for summarization."""
    lines = []
    total = 0
    for msg in messages:
        role = user_label if msg["role"] == "user" else agent_label
        line = f"{role}: {msg['text']}"
        if total + len(line) > max_chars:
            lines.append(f"[...{len(messages) - len(lines)} more messages truncated...]")
            break
        lines.append(line)
        total += len(line)
    return "\n\n".join(lines)


def mark_digested(config: Config, session_id: str, offset: int, session_type: str = "human",
                  usage: dict | None = None):
    """Mark a session as fully digested in state. usage: token counts only, one field."""
    state = load_state(config.state_dir)
    if "sessions" not in state:
        state["sessions"] = {}
    state["sessions"][session_id] = {
        "offset": offset,
        "digested": True,
        "session_type": session_type,
        "digested_at": datetime.now(timezone.utc).isoformat(),
    }
    if usage:
        state["sessions"][session_id]["usage"] = usage
    save_state(config.state_dir, state)
