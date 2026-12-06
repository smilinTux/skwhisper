"""Live transcript roots (session_dirs) and the Codex transcript shape."""

import json
import os
import time
from pathlib import Path

from skwhisper.config import Config
from skwhisper.watcher import extract_messages, session_files


def _write(path: Path, entries: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return path


def _config(tmp_path: Path, **toml) -> Config:
    lines = ["[paths]", f'sessions_dir = "{tmp_path / "sessions"}"', f'state_dir = "{tmp_path / "state"}"']
    for k, v in toml.items():
        lines.append(f"{k} = {json.dumps(v)}")
    cfg = tmp_path / "skwhisper.toml"
    cfg.write_text("\n".join(lines) + "\n")
    (tmp_path / "sessions").mkdir(exist_ok=True)
    return Config(cfg)


def test_session_dirs_scanned_recursively_without_subagents_or_duplicates(tmp_path):
    claude = tmp_path / "claude-projects"
    a = _write(claude / "-home-x" / "aaa.jsonl", [{"type": "user"}])
    _write(claude / "-home-x" / "aaa" / "subagents" / "agent-1.jsonl", [{"type": "user"}])
    b = _write(tmp_path / "codex" / "2026" / "12" / "06" / "rollout-b.jsonl", [{"type": "session_meta"}])
    cfg = _config(tmp_path, session_dirs=[str(claude), str(tmp_path / "codex"), str(tmp_path / "missing")])
    os.symlink(a, tmp_path / "sessions" / "aaa.jsonl")  # same transcript via the old symlink farm

    names = sorted(p.name for p in session_files(cfg))

    assert names == ["aaa.jsonl", "rollout-b.jsonl"]
    assert b.name in names


def test_session_max_age_days_drops_old_transcripts(tmp_path):
    root = tmp_path / "live"
    new = _write(root / "new.jsonl", [{"type": "user"}])
    old = _write(root / "old.jsonl", [{"type": "user"}])
    ten_days_ago = time.time() - 10 * 86400
    os.utime(old, (ten_days_ago, ten_days_ago))
    cfg = _config(tmp_path, session_dirs=[str(root)], session_max_age_days=7)

    assert [p.name for p in session_files(cfg)] == [new.name]


def test_default_config_scans_only_sessions_dir(tmp_path):
    cfg = _config(tmp_path)
    _write(tmp_path / "sessions" / "s1.jsonl", [{"type": "user"}])

    assert cfg.session_dirs == [] and cfg.session_max_age_days == 0
    assert [p.name for p in session_files(cfg)] == ["s1.jsonl"]


def test_extract_messages_codex_shape(tmp_path):
    def item(role, kind, text):
        return {"type": "response_item", "payload": {"type": "message", "role": role,
                                                     "content": [{"type": kind, "text": text}]}}

    path = _write(tmp_path / "rollout.jsonl", [
        {"type": "session_meta", "payload": {"id": "x", "source": "exec"}},
        item("developer", "input_text", "developer instructions that are long enough"),
        item("user", "input_text", "# AGENTS.md instructions for /home/x\n\n<INSTRUCTIONS>..."),
        item("user", "input_text", "<environment_context>\n  <cwd>/home/x</cwd>\n</environment_context>"),
        item("user", "input_text", "Please check the memory hooks on chiap08."),
        {"type": "response_item", "payload": {"type": "reasoning", "summary": []}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": "{}"}},
        item("assistant", "output_text", "The hooks are installed for all four harnesses."),
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "duplicate event text"}},
    ])

    messages, _ = extract_messages(path)

    assert [(m["role"], m["text"]) for m in messages] == [
        ("user", "Please check the memory hooks on chiap08."),
        ("assistant", "The hooks are installed for all four harnesses."),
    ]


def test_skip_headless_sessions_keeps_manual_and_t3(tmp_path):
    from skwhisper import watcher

    watcher._headless_cache.clear()
    root = tmp_path / "live"
    user = {"type": "user", "message": {"role": "user", "content": "hello there, check this"}}
    _write(root / "claude" / "t3.jsonl", [{**user, "entrypoint": "t3-code", "cwd": "/home/x"}])
    _write(root / "claude" / "cli.jsonl", [{**user, "entrypoint": "cli", "cwd": "/home/x"}])
    _write(root / "claude" / "probe.jsonl", [{**user, "entrypoint": "sdk-cli", "cwd": "/home/x"}])
    _write(root / "codex" / "rollout-t3.jsonl",
           [{"type": "session_meta", "payload": {"originator": "T3 Code", "source": "vscode"}}])
    _write(root / "codex" / "rollout-tui.jsonl",
           [{"type": "session_meta", "payload": {"originator": "codex_cli_rs", "source": "cli"}}])
    _write(root / "codex" / "rollout-exec.jsonl",
           [{"type": "session_meta", "payload": {"originator": "codex_exec", "source": "exec"}}])

    off = _config(tmp_path, session_dirs=[str(root)])
    on = _config(tmp_path, session_dirs=[str(root)], skip_headless_sessions=True)

    assert len(session_files(off)) == 6
    assert sorted(p.name for p in session_files(on)) == [
        "cli.jsonl", "rollout-t3.jsonl", "rollout-tui.jsonl", "t3.jsonl",
    ]


def test_session_exclude_globs(tmp_path):
    root = tmp_path / "live"
    _write(root / "manual" / "a.jsonl", [{"type": "user"}])
    _write(root / "fleet-workers" / "w1" / "b.jsonl", [{"type": "user"}])
    cfg = _config(tmp_path, session_dirs=[str(root)], session_exclude_globs=["*/fleet-workers/*"])

    assert [p.name for p in session_files(cfg)] == ["a.jsonl"]
