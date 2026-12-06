"""SKWhisper configuration."""

from pathlib import Path
import tomllib
import logging
import os

from .pgdsn import resolve_dsn

# Resolve active agent from env. SKAGENT is the primary source of truth
# (matches skmemory). SKCAPSTONE_AGENT kept for backward compatibility.
_AGENT = os.environ.get("SKAGENT") or os.environ.get("SKCAPSTONE_AGENT") or "lumina"

# Defaults — all agent-specific paths use _AGENT.
# Sessions live under the sovereign agent home; sources (Claude Code, Hermes,
# OpenClaw, etc.) symlink or write into ~/.skcapstone/agents/{agent}/sessions/.
# Vector store is local Postgres+pgvector (see clients/pgmem.py). The pg DSN is
# NOT a config key: it resolves from the canonical env only (see pgdsn.py).
log = logging.getLogger("skwhisper.config")

DEFAULTS = {
    "agent_name": _AGENT,
    "sessions_dir": Path.home() / ".skcapstone" / "agents" / _AGENT / "sessions",
    # Extra live transcript roots, scanned recursively for *.jsonl (for example
    # ~/.claude/projects, ~/.codex/sessions, ~/.pi/agent/sessions), so new
    # sessions are picked up without a symlink farm in sessions_dir.
    "session_dirs": [],
    # Ignore transcripts not modified in this many days (0 = no limit). Keeps a
    # newly added session_dirs root from backfilling its whole history.
    "session_max_age_days": 0,
    # Skip headless one-shot transcripts: Claude Code `claude -p` / SDK runs
    # (entrypoint sdk-*) and `codex exec` (originator codex_exec). Those are
    # probes and automation, not manual sessions. T3 Code threads and
    # interactive terminal sessions are kept.
    "skip_headless_sessions": False,
    # fnmatch patterns on the transcript path to never digest (fleet worker
    # transcript locations, for example).
    "session_exclude_globs": [],
    "memory_dir": Path.home() / ".skcapstone" / "agents" / _AGENT / "memory",
    "state_dir": Path.home() / ".skcapstone" / "agents" / _AGENT / "skwhisper",
    "ollama_url": "http://192.168.0.100:11434",  # embeddings (mxbai) — Ollama on the GPU host
    "embed_model": "mxbai-embed-large",
    # Summarization reuses the already-resident qwen3.6 on the 5060 Ti via its
    # OpenAI-compatible server (:8082) — the ONLY model on that GPU. The Arc iGPU
    # corrupts generated output (GGML_VK_VISIBLE_DEVICES=0) and a separate small
    # model has nowhere to run, so digests share qwen3.6 (zero extra VRAM, ~1.5s).
    # summarize_api: "openai" (default, qwen3.6 :8082) | "ollama" (legacy /api/generate).
    "summarize_url": "http://192.168.0.100:8082",
    "summarize_api": "openai",
    "summarize_model": "qwen3.6",
    # Let the summarizer "think" first? Off: digests are extraction, and reasoning
    # models otherwise burn max_tokens on thinking and return no content.
    "summarize_thinking": False,
    # Vector backend is pgvector only (Chroma and Qdrant are retired).
    "vector_backend": os.environ.get("SKMEMORY_VECTOR_BACKEND", "pgvector"),
    # Graph backend selection: "age" (Postgres/Apache AGE, default) | "falkordb" | "none"
    "graph_backend": os.environ.get("SKMEMORY_GRAPH_BACKEND", "age"),
    "falkordb_host": "192.168.0.59",
    "falkordb_port": 16379,
    "falkordb_graph": f"{_AGENT}_knowledge",
    # Neutral on purpose. Every agent's human differs (Chef on nor, Casey on chi),
    # and a named default silently mislabels any agent without an explicit
    # per-agent [agent] user_label, which then gets baked into its digests.
    "user_label": "User",
    "agent_label": _AGENT.capitalize(),
    "poll_interval": 60,
    "idle_threshold": 300,
    # A quick question and its answer (2 messages) is a real conversation.
    "min_messages": 2,
    # Below this many characters of real text there is nothing to digest.
    "min_transcript_chars": 80,
    # Digest at most this many sessions per poll cycle, newest first, so a
    # backlog drains gradually instead of saturating the summarizer.
    "max_digest_per_cycle": 20,
    "curate_interval": 1800,
    "top_k": 10,
    # Recency feed: newest memories pulled from the local SQLite index (relational/
    # recency layer) — the "latest session info" half of whisper. Complements the
    # semantic pg feed (top_k). See clients/sqlite_recency.py.
    "recent_k": 8,
    "max_whisper_tokens": 2000,
    "top_n_topics": 20,
    "decay_days": 30,
    "skip_cron": True,
}


class Config:
    _warned_dsn = False
    """Runtime configuration loaded from TOML or defaults."""

    def __init__(self, config_path: str | Path | None = None):
        self._data = dict(DEFAULTS)
        if config_path and Path(config_path).exists():
            with open(config_path, "rb") as f:
                toml = tomllib.load(f)
            self._merge(toml)
        # Ensure state dir exists
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def _merge(self, toml: dict):
        flat = {}
        flat_skip = {"pg_dsn"}  # never overridable per agent
        for section in toml.values():
            if isinstance(section, dict):
                flat.update(section)
        for k, v in flat.items():
            if k in flat_skip:
                if not Config._warned_dsn:
                    Config._warned_dsn = True
                    log.warning("pg_dsn in the skwhisper TOML is ignored; "
                                "the DSN comes from SKMEMORY_PG_DSN / environment.d/skmemory.conf")
                continue
            if k in self._data:
                if isinstance(self._data[k], Path):
                    self._data[k] = Path(os.path.expanduser(v))
                elif k == "session_exclude_globs":
                    self._data[k] = [os.path.expanduser(p) for p in v]
                elif isinstance(self._data[k], list):
                    self._data[k] = [Path(os.path.expanduser(p)) for p in v]
                elif isinstance(self._data[k], bool):
                    self._data[k] = bool(v)
                elif isinstance(self._data[k], int):
                    self._data[k] = int(v)
                else:
                    self._data[k] = v

    def __getattr__(self, name):
        if name.startswith("_"):
            return super().__getattribute__(name)
        if name == "pg_dsn":
            return resolve_dsn()
        try:
            return self._data[name]
        except KeyError:
            raise AttributeError(f"No config key: {name}")


# Singleton
_config: Config | None = None


def get_config(path: str | Path | None = None) -> Config:
    global _config
    if _config is None:
        # Search order: explicit path > XDG config > skcapstone config > legacy
        candidates = [
            Path.home() / ".skcapstone" / "agents" / _AGENT / "config" / "skwhisper.toml",
            Path.home() / ".config" / "skwhisper" / "skwhisper.toml",
            Path.home() / ".skcapstone" / "config" / "skwhisper.toml",
        ]
        if path:
            default_path = Path(path)
        else:
            default_path = next((p for p in candidates if p.exists()), candidates[0])
        _config = Config(default_path)
    return _config


def reset_config() -> None:
    """Force re-resolution of SKCAPSTONE_AGENT (useful when env changes between calls)."""
    global _config
    _config = None
