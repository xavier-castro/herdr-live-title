"""Read recent user messages from local agent sessions.

Herdr tells us which session each pane's agent holds, as a path or an id. This
module turns either into the last few things the user asked that agent, which
is all the title summarizer sees.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import sqlite3
import subprocess
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

MAX_MESSAGES = 3
MAX_MESSAGE_CHARS = 3000
SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,160}$")


@dataclass(frozen=True)
class UserMessages:
    fingerprint: str
    messages: tuple[str, ...]
    title: str = ""


def content_text(content: object) -> str:
    """Plain text of a message content value, ignoring tool and image parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    if not isinstance(content, list):
        return ""

    parts = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") in ("text", "input_text", "output_text"):
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def clip(text: str) -> str:
    text = text.strip()
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[:MAX_MESSAGE_CHARS].rstrip() + "…"
    return text


def fingerprint(marker: object, messages: list[str]) -> str:
    last = messages[-1] if messages else ""
    digest = hashlib.sha1(last.encode("utf-8", "replace")).hexdigest()[:12]
    return f"{marker}:{digest}"


def parse_pi(line: dict) -> str:
    message = line.get("message")
    if line.get("type") == "message" and isinstance(message, dict):
        if message.get("role") == "user":
            return content_text(message.get("content"))
    return ""


def parse_claude(line: dict) -> str:
    if line.get("type") != "user" or line.get("isMeta") or line.get("isSidechain"):
        return ""
    message = line.get("message")
    if isinstance(message, dict) and message.get("role") == "user":
        return content_text(message.get("content"))
    return ""


def parse_codex(line: dict) -> str:
    if line.get("type") == "event_msg":
        payload = line.get("payload") or {}
        if payload.get("type") == "user_message":
            return str(payload.get("message") or "")
        if payload.get("type") == "item_completed":
            item = payload.get("item") or {}
            if item.get("type") == "UserMessage":
                return content_text(item.get("content"))
    if line.get("type") == "response_item":
        payload = line.get("payload") or {}
        if payload.get("type") == "message" and payload.get("role") == "user":
            return content_text(payload.get("content"))
    return ""


def parse_antigravity(line: dict) -> str:
    if line.get("type") != "USER_INPUT":
        return ""
    content = str(line.get("content") or "")
    match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
    return match.group(1) if match else content


def parse_grok(line: dict) -> str:
    if line.get("role") == "user":
        return content_text(line.get("content"))
    message = line.get("message")
    if isinstance(message, dict) and message.get("role") == "user":
        return content_text(message.get("content"))
    if line.get("type") in ("user", "user_message"):
        return content_text(line.get("content") or line.get("message") or line.get("text"))
    return ""


def parse_generic(line: dict) -> str:
    return parse_pi(line) or parse_claude(line) or parse_codex(line) or parse_grok(line)


class JsonlTail:
    """A growing JSONL transcript, read from its last byte offset."""

    def __init__(self, path: str, parse: Callable[[dict], str], compressed: bool = False):
        self.path = path
        self.parse = parse
        self.compressed = compressed
        self.offset = 0
        self.partial = b""
        self.messages: deque[str] = deque(maxlen=MAX_MESSAGES)
        self.count = 0
        self.stat_key: tuple[int, int] | None = None
        self.fp = ""

    def reset(self) -> None:
        self.offset = 0
        self.partial = b""
        self.messages.clear()
        self.count = 0
        self.stat_key = None
        self.fp = ""

    def poll(self) -> UserMessages:
        try:
            stat = os.stat(self.path)
        except OSError:
            return UserMessages(self.fp, tuple(self.messages))
        key = (stat.st_mtime_ns, stat.st_size)
        if self.compressed:
            if key == self.stat_key:
                return UserMessages(self.fp, tuple(self.messages))
            self.stat_key = key
            self._read_compressed()
        else:
            if stat.st_size < self.offset:
                self.reset()
            if key == self.stat_key:
                return UserMessages(self.fp, tuple(self.messages))
            self.stat_key = key
            self._read_tail(stat.st_size)
        return UserMessages(self.fp, tuple(self.messages))

    def _read_tail(self, size: int) -> None:
        with open(self.path, "rb") as handle:
            handle.seek(self.offset)
            data = handle.read(max(0, size - self.offset))
        self.offset += len(data)
        lines = (self.partial + data).split(b"\n")
        self.partial = lines.pop()
        for raw in lines:
            self._absorb(raw)

    def _read_compressed(self) -> None:
        try:
            data = subprocess.run(
                ["zstd", "-dc", self.path],
                capture_output=True,
                timeout=5,
                check=False,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return
        for raw in data.split(b"\n"):
            self._absorb(raw)

    def _absorb(self, raw: bytes) -> None:
        if not raw.strip():
            return
        try:
            line = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(line, dict):
            return
        text = self.parse(line)
        text = clip(text) if text else ""
        if not text:
            return
        if self.messages and self.messages[-1] == text:
            return
        self.messages.append(text)
        self.count += 1
        self.fp = fingerprint(self.count, list(self.messages))


def safe_id(value: str) -> bool:
    return bool(SAFE_ID.match(value)) and ".." not in value


def home() -> str:
    return os.path.expanduser("~")


class SessionReaders:
    """One cached transcript reader per live agent session."""

    def __init__(self, home_dir: str | None = None):
        self.home = home_dir or home()
        self.tails: dict[str, JsonlTail] = {}
        self.sql_cache: dict[str, UserMessages] = {}

    def read(self, agent: str, kind: str, value: str, cwd: str = "") -> UserMessages | None:
        if not value:
            return None
        if agent in ("pi", "omp"):
            return self._path_or_locate(agent, kind, value, cwd, parse_pi)
        if agent == "claude":
            return self._claude(kind, value, cwd)
        if agent == "codex":
            return self._codex(kind, value)
        if agent == "opencode":
            return self._opencode(value)
        if agent == "hermes":
            return self._hermes(value)
        if agent in ("agy", "antigravity", "antigravity-cli"):
            return self._antigravity(kind, value)
        if agent == "grok":
            return self._grok(kind, value)
        if agent == "cursor":
            return self._cursor(kind, value)
        if kind == "path":
            return self._tail(f"path:{agent}:{value}", value, parse_generic)
        return None

    def retain(self, live_keys: set[str]) -> None:
        for key in list(self.tails):
            if key not in live_keys:
                self.tails.pop(key, None)
        self.sql_cache.clear()

    def _tail(self, key: str, path: str, parse: Callable[[dict], str], compressed: bool = False) -> UserMessages:
        tail = self.tails.get(key)
        if tail is None:
            tail = JsonlTail(path, parse, compressed=compressed)
            self.tails[key] = tail
        return tail.poll()

    def _locate(self, pattern: str) -> str:
        matches = sorted(glob.glob(pattern))
        return matches[-1] if matches else ""

    def _path_or_locate(
        self, agent: str, kind: str, value: str, cwd: str, parse: Callable[[dict], str]
    ) -> UserMessages | None:
        if kind == "path":
            return self._tail(f"{agent}:{value}", value, parse)
        if not safe_id(value):
            return None
        if agent == "pi":
            pattern = os.path.join(self.home, ".pi/agent/sessions", "*", f"*{value}*.jsonl")
        else:
            pattern = os.path.join(self.home, ".omp/agent/sessions", "*", f"*{value}*.jsonl")
        path = self._locate(pattern)
        if not path:
            return None
        return self._tail(f"{agent}:{path}", path, parse)

    def _claude(self, kind: str, value: str, cwd: str) -> UserMessages | None:
        if kind == "path":
            return self._tail(f"claude:{value}", value, parse_claude)
        if not safe_id(value):
            return None
        if value.endswith(".jsonl"):
            path = value
        else:
            root = os.path.join(self.home, ".claude", "projects")
            path = self._locate(os.path.join(root, "*", f"{value}.jsonl"))
        if not path:
            return None
        return self._tail(f"claude:{path}", path, parse_claude)

    def _codex(self, kind: str, value: str) -> UserMessages | None:
        if kind == "path":
            if value.endswith(".zst"):
                return self._tail(f"codex:{value}", value, parse_codex, compressed=True)
            return self._tail(f"codex:{value}", value, parse_codex)
        if not safe_id(value):
            return None
        root = os.path.join(self.home, ".codex", "sessions")
        plain = self._locate(os.path.join(root, "*", "*", "*", f"rollout-*{value}*.jsonl"))
        compressed = self._locate(os.path.join(root, "*", "*", "*", f"rollout-*{value}*.jsonl.zst"))
        path = plain or compressed
        if not path:
            return None
        return self._tail(f"codex:{path}", path, parse_codex, compressed=path.endswith(".zst"))

    def _opencode(self, value: str) -> UserMessages | None:
        if not safe_id(value):
            return None
        db = os.path.join(self.home, ".local/share/opencode/opencode.db")
        if not os.path.exists(db):
            return None
        cached = self.sql_cache.get(f"opencode:{value}")
        if cached is not None:
            return cached
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.25)
            con.execute("PRAGMA query_only = ON")
            rows = con.execute(
                "SELECT seq, data FROM session_message "
                "WHERE session_id = ? AND type = 'user' ORDER BY seq DESC LIMIT ?",
                (value, MAX_MESSAGES),
            ).fetchall()
            con.close()
        except sqlite3.Error:
            return None
        messages: list[str] = []
        marker = 0
        for seq, data in rows:
            try:
                payload = json.loads(data)
            except (json.JSONDecodeError, TypeError):
                continue
            text = payload.get("text") if isinstance(payload, dict) else None
            if not isinstance(text, str):
                text = content_text(payload.get("content") if isinstance(payload, dict) else None)
            text = clip(text)
            if text:
                messages.append(text)
            if seq:
                marker = max(marker, int(seq))
        messages.reverse()
        result = UserMessages(fingerprint(marker, messages), tuple(messages))
        self.sql_cache[f"opencode:{value}"] = result
        return result

    def _hermes(self, value: str) -> UserMessages | None:
        if not safe_id(value):
            return None
        db = os.path.join(self.home, ".hermes/state.db")
        if not os.path.exists(db):
            return None
        cached = self.sql_cache.get(f"hermes:{value}")
        if cached is not None:
            return cached
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.25)
            con.execute("PRAGMA query_only = ON")
            rows = con.execute(
                "SELECT id, content FROM messages "
                "WHERE session_id = ? AND role = 'user' AND content IS NOT NULL "
                "ORDER BY id DESC LIMIT ?",
                (value, MAX_MESSAGES),
            ).fetchall()
            con.close()
        except sqlite3.Error:
            return None
        messages: list[str] = []
        marker = 0
        for row_id, content in rows:
            text = clip(str(content or ""))
            if text:
                messages.append(text)
            if row_id:
                marker = max(marker, int(row_id))
        messages.reverse()
        result = UserMessages(fingerprint(marker, messages), tuple(messages))
        self.sql_cache[f"hermes:{value}"] = result
        return result

    def _grok(self, kind: str, value: str) -> UserMessages | None:
        if kind == "path":
            return self._tail(f"grok:{value}", value, parse_grok)
        if not safe_id(value):
            return None
        root = os.path.join(self.home, ".grok", "sessions")
        for name, parse in (("chat_history.jsonl", parse_grok), ("updates.jsonl", parse_grok)):
            path = self._locate(os.path.join(root, "*", value, name))
            if path:
                return self._tail(f"grok:{path}", path, parse)
        return None

    def _cursor(self, kind: str, value: str) -> UserMessages | None:
        if kind == "path":
            return self._tail(f"cursor:{value}", value, parse_generic)
        if not safe_id(value):
            return None
        patterns = [
            os.path.join(self.home, ".cursor/projects/*/agent-transcripts", value, f"{value}.jsonl"),
            os.path.join(self.home, ".cursor/projects/*/agent-transcripts", f"{value}.jsonl"),
            os.path.join(self.home, ".cursor/chats/*", value, "*.jsonl"),
            os.path.join(self.home, ".local/share/cursor-agent/chats/*", value, "*.jsonl"),
        ]
        for pattern in patterns:
            path = self._locate(pattern)
            if path:
                return self._tail(f"cursor:{path}", path, parse_generic)
        return None

    def _antigravity(self, kind: str, value: str) -> UserMessages | None:
        if kind == "path":
            return self._tail(f"agy:{value}", value, parse_antigravity)
        if not safe_id(value):
            return None
        for base in ("antigravity-cli", "antigravity"):
            path = os.path.join(
                self.home, ".gemini", base, "brain", value,
                ".system_generated", "logs", "transcript.jsonl",
            )
            if os.path.exists(path):
                return self._tail(f"agy:{path}", path, parse_antigravity)
        return None
