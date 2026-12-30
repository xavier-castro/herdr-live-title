#!/usr/bin/env python3
"""Name Herdr tabs and panes after the task each agent is working on.

The plugin polls Herdr for live agents, reads the last few user messages from
each agent's own session, asks a small model for a short task title, and writes
that title to the pane and its tab. A name set by hand is left alone until it
is cleared.
"""

from __future__ import annotations

import hashlib
import json
import logging
import logging.handlers
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from readers import SessionReaders, UserMessages

PLUGIN_ID = "herdr.live-title"
DEFAULT_MODEL = "deepseek/deepseek-flash:low"
MAX_LABEL = 32
POLL_SECONDS = 0.6

SYSTEM_PROMPT = """You name terminal tabs for a coding agent. Read the current label and recent user messages, then return one short task title that says what the agent is working on.

Rules:
- Output only the title, on one line. No quotes, backticks, or trailing punctuation.
- Use 2 to 5 words in sentence case, at most 32 characters.
- If the current label still fits the work, return it unchanged.
- Base the title only on the user messages. Do not invent details.
- Ignore injected skill or command boilerplate and name the task behind it.
- A message that only invokes a skill or slash command still has a task; name it from the skill or command.
- Never return an empty answer, "none", or a sentence about missing context. When the messages exist, always return a title."""


DEFAULT_SOCKET = Path.home() / ".config" / "herdr" / "herdr.sock"


def base_state_dir() -> Path:
    configured = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    path = (
        Path(configured)
        if configured
        else Path.home() / ".local" / "state" / "herdr" / "plugins" / PLUGIN_ID
    )
    path.mkdir(parents=True, exist_ok=True)
    return path


def socket_path() -> str:
    return os.environ.get("HERDR_SOCKET_PATH") or str(DEFAULT_SOCKET)


def session_dir() -> Path:
    """State is kept per Herdr server session, named by its socket path."""
    base = base_state_dir()
    sock = socket_path()
    if os.path.realpath(sock) == os.path.realpath(str(DEFAULT_SOCKET)):
        path = base
    else:
        name = Path(sock).parent.name or "session"
        safe = re.sub(r"[^A-Za-z0-9_-]", "-", name)[:24] or "session"
        digest = hashlib.sha256(sock.encode()).hexdigest()[:8]
        path = base / "sessions" / f"{safe}-{digest}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def setup_logging(directory: Path) -> logging.Logger:
    logger = logging.getLogger("herdr-live-title")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    handler = logging.handlers.RotatingFileHandler(
        directory / "live-title.log", maxBytes=1_000_000, backupCount=2
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


class HerdrError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


class HerdrClient:
    def __init__(self, path: str | None = None):
        self.path = path or socket_path()
        self.seq = 0

    def call(self, method: str, params: dict | None = None, timeout: float = 2.0) -> dict:
        self.seq += 1
        request = {
            "id": f"live-title-{os.getpid()}-{self.seq}",
            "method": method,
            "params": params or {},
        }
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(self.path)
            sock.sendall((json.dumps(request) + "\n").encode())
            chunks = b""
            while not chunks.endswith(b"\n"):
                data = sock.recv(65536)
                if not data:
                    break
                chunks += data
        finally:
            sock.close()
        if not chunks:
            raise HerdrError("no_answer", f"{method} returned nothing")
        frame = json.loads(chunks.split(b"\n", 1)[0])
        error = frame.get("error")
        if error:
            raise HerdrError(str(error.get("code", "")), str(error.get("message", "")))
        return frame.get("result") or {}

    def snapshot(self) -> dict:
        return self.call("session.snapshot").get("snapshot") or {}

    def rename_tab(self, tab_id: str, label: str) -> None:
        self.call("tab.rename", {"tab_id": tab_id, "label": label})

    def rename_pane(self, pane_id: str, label: str) -> None:
        self.call("pane.rename", {"pane_id": pane_id, "label": label})


class LabelState:
    """Labels seen, written, and claimed by hand, plus generated session titles."""

    def __init__(self, path: Path, logger: logging.Logger):
        self.path = path
        self.log = logger
        self.lock = threading.RLock()
        self.data = {"settled": False, "tabs": {}, "panes": {}, "sessions": {}}
        self.dirty = False
        try:
            loaded = json.loads(path.read_text())
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        with self.lock:
            if not self.dirty:
                return
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
            tmp.replace(self.path)
            self.dirty = False

    def session(self, key: str) -> dict:
        with self.lock:
            return self.data.setdefault("sessions", {}).setdefault(key, {})

    def session_label(self, key: str) -> str:
        with self.lock:
            return str(self.data.get("sessions", {}).get(key, {}).get("label") or "")

    def set_session_label(self, key: str, label: str, summarized_fp: str) -> None:
        with self.lock:
            record = self.data.setdefault("sessions", {}).setdefault(key, {})
            record["label"] = label
            record["summarized_fp"] = summarized_fp
            record.pop("failed_fp", None)
            self.dirty = True

    def set_failed(self, key: str, failed_fp: str) -> None:
        with self.lock:
            record = self.data.setdefault("sessions", {}).setdefault(key, {})
            record["failed_fp"] = failed_fp
            self.dirty = True

    def retain_sessions(self, live_keys: set[str]) -> None:
        with self.lock:
            sessions = self.data.setdefault("sessions", {})
            for key in list(sessions):
                if key not in live_keys:
                    sessions.pop(key, None)
                    self.dirty = True

    def observe(
        self,
        kind: str,
        items: list[tuple[str, str, set[str]]],
        settled: bool,
    ) -> None:
        """Record current labels and lock names the user put there by hand."""
        with self.lock:
            book = self.data.setdefault(kind, {})
            for item_id, current, defaults in items:
                record = book.get(item_id)
                if record is None:
                    record = {"seen": current, "written": "", "locked": ""}
                    if settled and current and current not in defaults:
                        record["locked"] = current
                        self.log.info("keeping manual %s name id=%s name=%r", kind, item_id, current)
                    book[item_id] = record
                    self.dirty = True
                    continue
                seen = record.get("seen", "")
                if current != seen:
                    record["seen"] = current
                    self.dirty = True
                    if current == "" or current in defaults:
                        record["locked"] = ""
                    elif current == record.get("written", ""):
                        pass
                    elif not settled and not record.get("written"):
                        pass
                    else:
                        if record.get("locked") != current:
                            self.log.info("keeping manual %s name id=%s name=%r", kind, item_id, current)
                        record["locked"] = current
                if record.get("locked") and current != record.get("locked"):
                    record["locked"] = ""
                    self.dirty = True
            for item_id in list(book):
                if item_id not in {item[0] for item in items}:
                    book.pop(item_id, None)
                    self.dirty = True

    def apply(
        self,
        kind: str,
        item_id: str,
        current: str,
        desired: str | None,
        rename,
    ) -> None:
        if desired is None:
            return
        with self.lock:
            record = self.data.get(kind, {}).get(item_id)
            if record is None or record.get("locked"):
                return
            if current == desired:
                return
            if desired == "":
                if not record.get("written") or current != record.get("written"):
                    return
            try:
                rename(item_id, desired)
            except HerdrError as error:
                if error.code in ("tab_not_found", "pane_not_found"):
                    return
                self.log.warning("%s rename failed id=%s name=%r error=%s", kind, item_id, desired, error)
                return
            except OSError as error:
                self.log.warning("%s rename failed id=%s name=%r error=%s", kind, item_id, desired, error)
                return
            record["written"] = desired
            record["seen"] = desired
            self.dirty = True
            self.log.info("%s renamed id=%s old=%r new=%r", kind, item_id, current, desired)


class Summarizer:
    def __init__(self, model: str, logger: logging.Logger):
        self.model = model
        self.log = logger
        self.lock = threading.Lock()
        self.inflight: set[str] = set()

    def is_inflight(self, key: str) -> bool:
        with self.lock:
            return key in self.inflight

    def submit(self, key: str, messages: tuple[str, ...], current: str, fp: str, state: LabelState) -> None:
        with self.lock:
            if key in self.inflight:
                return
            self.inflight.add(key)
        thread = threading.Thread(
            target=self._run,
            args=(key, messages, current, fp, state),
            daemon=True,
            name=f"title-{key[:24]}",
        )
        thread.start()

    def _run(self, key: str, messages: tuple[str, ...], current: str, fp: str, state: LabelState) -> None:
        try:
            label = self._label(messages, current)
        except Exception as error:  # noqa: BLE001 - a failed title must not stop the daemon
            self.log.warning("title call failed key=%s error=%s", key, error)
            state.set_failed(key, fp)
        else:
            if label:
                state.set_session_label(key, label, fp)
                self.log.info("session titled key=%s label=%r", key, label)
            else:
                state.set_failed(key, fp)
        finally:
            with self.lock:
                self.inflight.discard(key)

    def _label(self, messages: tuple[str, ...], current: str) -> str:
        prompt = "Current label: " + (current or "(none)") + "\n\nRecent user messages:\n"
        prompt += "\n".join(
            f"{index + 1}. {prepare_message(message)}" for index, message in enumerate(messages)
        )
        env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("HERDR_")
        }
        result = subprocess.run(
            [
                "pi",
                "-p",
                "--no-tools",
                "--no-session",
                "--model",
                self.model,
                "--mode",
                "text",
                "--system-prompt",
                SYSTEM_PROMPT,
            ],
            input=prompt,
            text=True,
            capture_output=True,
            timeout=40,
            cwd="/",
            env=env,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "pi failed").strip()[:300])
        return clean_label(result.stdout, current) or fallback_label(messages)


def prepare_message(message: str) -> str:
    """Drop an injected skill document, keeping any real request around it."""
    match = re.search(r'<skill\s+name="([^"]+)"', message)
    if not match:
        return message
    without = re.sub(r"<skill\b[^>]*>.*?</skill>", " ", message, flags=re.S).strip()
    if without:
        return without
    return f"I invoked the {match.group(1)} skill."


def fallback_label(messages: tuple[str, ...]) -> str:
    if not messages:
        return ""
    last = messages[-1]
    match = re.search(r'<skill\s+name="([^"]+)"', last)
    if match:
        return clean_label(match.group(1).replace("-", " "), "")
    line = ""
    for candidate in last.splitlines():
        text = re.sub(r"<[^>]+>", "", candidate).strip(" #*-`>")
        if text and not text.startswith(("References are relative", "http")):
            line = text
            break
    return clean_label(line, "")


def clean_label(text: str, current: str) -> str:
    line = ""
    for candidate in text.splitlines():
        if candidate.strip():
            line = candidate.strip()
            break
    line = line.strip("`'\" ").strip()
    line = re.sub(r"^(title|label)\s*:\s*", "", line, flags=re.I)
    line = line.rstrip(".;,! ").strip()
    if line.lower() in ("", "(none)", "none", "n/a", "same") or line.lower().startswith(
        ("nothing clear", "no clear task", "no task", "unknown task")
    ):
        return current.strip()
    line = line[0].upper() + line[1:]
    if len(line) > MAX_LABEL:
        cut = line[:MAX_LABEL]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        line = cut.rstrip(" -:;,")
    return line.strip()


def session_key(session: dict) -> str:
    return f"{session.get('agent', '')}:{session.get('value', '')}"


def tab_defaults(tab: dict, tab_panes: list[dict], position: int = 0) -> set[str]:
    defaults = {"", str(tab.get("number", "")), str(position), str(position + 1)}
    for pane in tab_panes:
        for field in ("cwd", "foreground_cwd"):
            value = pane.get(field)
            if value:
                defaults.add(os.path.basename(value.rstrip("/")) or "/")
    return defaults


def choose_tab_label(tab: dict, tab_panes: list[dict], layout: dict, labels: dict[str, str]) -> str | None:
    agent_panes = [pane for pane in tab_panes if pane.get("agent_session")]
    if not agent_panes:
        return ""
    labelled = {
        pane["pane_id"]: labels[pane["pane_id"]]
        for pane in agent_panes
        if labels.get(pane["pane_id"])
    }
    if not labelled:
        return None
    focused = layout.get(tab.get("tab_id"))
    if focused in labelled:
        return labelled[focused]
    working = [
        pane for pane in agent_panes
        if pane["pane_id"] in labelled and pane.get("agent_status") in ("working", "blocked")
    ]
    candidates = working or [pane for pane in agent_panes if pane["pane_id"] in labelled]
    candidates.sort(key=lambda pane: (int(pane.get("revision") or 0), pane["pane_id"]))
    return labelled[candidates[-1]["pane_id"]]


class Daemon:
    def __init__(self, client: HerdrClient, state: LabelState, logger: logging.Logger):
        self.client = client
        self.state = state
        self.log = logger
        self.readers = SessionReaders()
        self.summarizer = Summarizer(os.environ.get("HERDR_LIVE_TITLE_MODEL", DEFAULT_MODEL), logger)

    def poll_once(self, dry_run: bool = False) -> dict:
        snapshot = self.client.snapshot()
        panes = snapshot.get("panes") or []
        tabs = snapshot.get("tabs") or []
        layouts = {layout.get("tab_id"): layout.get("focused_pane_id") for layout in snapshot.get("layouts") or []}

        settled = bool(self.state.data.get("settled"))
        with self.state.lock:
            session_records = {
                key: dict(record)
                for key, record in self.state.data.get("sessions", {}).items()
            }

        live_keys: set[str] = set()
        pane_labels: dict[str, str] = {}
        for pane in panes:
            session = pane.get("agent_session")
            if not session:
                continue
            key = session_key(session)
            live_keys.add(key)
            messages = self.readers.read(
                str(session.get("agent") or ""),
                str(session.get("kind") or ""),
                str(session.get("value") or ""),
                str(pane.get("cwd") or ""),
            )
            record = session_records.get(key, {})
            if messages and messages.messages:
                fp = messages.fingerprint
                if fp != record.get("summarized_fp") and fp != record.get("failed_fp"):
                    if not self.summarizer.is_inflight(key):
                        self.summarizer.submit(
                            key,
                            messages.messages,
                            str(record.get("label") or ""),
                            fp,
                            self.state,
                        )
            elif messages and messages.title and not record.get("label"):
                self.state.set_session_label(key, messages.title, record.get("summarized_fp", "title"))
            label = self.state.session_label(key)
            if not label and pane.get("title"):
                label = str(pane.get("title")).strip()
            if label:
                pane_labels[pane["pane_id"]] = label

        self.readers.retain(live_keys)
        self.state.retain_sessions(live_keys)

        pane_observe = [
            (pane["pane_id"], str(pane.get("label") or ""), {""})
            for pane in panes
        ]
        panes_by_tab: dict[str, list[dict]] = {}
        for pane in panes:
            panes_by_tab.setdefault(pane.get("tab_id"), []).append(pane)
        tab_observe = [
            (
                tab["tab_id"],
                str(tab.get("label") or ""),
                tab_defaults(tab, panes_by_tab.get(tab["tab_id"], []), position),
            )
            for position, tab in enumerate(tabs)
        ]
        self.state.observe("panes", pane_observe, settled)
        self.state.observe("tabs", tab_observe, settled)

        results = {"panes": [], "tabs": []}
        for pane in panes:
            pane_id = pane["pane_id"]
            current = str(pane.get("label") or "")
            if pane.get("agent_session"):
                desired = pane_labels.get(pane_id)
            else:
                desired = ""
            if desired is not None and desired:
                results["panes"].append({"id": pane_id, "label": desired})
            if not dry_run:
                self.state.apply(
                    "panes",
                    pane_id,
                    current,
                    desired,
                    lambda item_id, label: self.client.rename_pane(item_id, label),
                )

        for tab in tabs:
            tab_id = tab["tab_id"]
            current = str(tab.get("label") or "")
            tab_panes = panes_by_tab.get(tab_id, [])
            desired = choose_tab_label(tab, tab_panes, layouts, pane_labels)
            if desired:
                results["tabs"].append({"id": tab_id, "label": desired})
            if not dry_run:
                self.state.apply(
                    "tabs",
                    tab_id,
                    current,
                    desired,
                    lambda item_id, label: self.client.rename_tab(item_id, label),
                )

        with self.state.lock:
            if not self.state.data.get("settled"):
                self.state.data["settled"] = True
                self.state.dirty = True
        if not dry_run:
            self.state.save()
        return results


def claim_path(directory: Path) -> Path:
    return directory / "claim.json"


def read_claim(directory: Path) -> int:
    try:
        record = json.loads(claim_path(directory).read_text())
        pid = int(record.get("pid", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0
    return pid if pid > 0 else 0


def write_claim(directory: Path, pid: int) -> None:
    tmp = directory / f".claim.{pid}.tmp"
    tmp.write_text(json.dumps({"pid": pid}))
    tmp.replace(claim_path(directory))


def alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def take_claim(directory: Path, logger: logging.Logger, timeout: float = 6.0) -> bool:
    """Claim this server session, waiting for the instance we displace to leave."""
    old = read_claim(directory)
    if old == os.getpid():
        old = 0
    write_claim(directory, os.getpid())
    if old and alive(old):
        deadline = time.time() + timeout
        while alive(old) and time.time() < deadline:
            time.sleep(0.05)
        if alive(old):
            logger.warning("older daemon pid=%s did not leave", old)
            return False
    return True


def socket_identity(path: str) -> tuple[int, int] | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino)


def run_daemon() -> int:
    directory = session_dir()
    logger = setup_logging(directory)
    if not take_claim(directory, logger):
        return 0

    stop = threading.Event()

    def handle_signal(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    client = HerdrClient()
    state = LabelState(directory / "state.json", logger)
    daemon = Daemon(client, state, logger)
    identity = socket_identity(client.path)
    logger.info("started pid=%s socket=%s dir=%s", os.getpid(), client.path, directory)
    last_error = 0.0
    try:
        while not stop.is_set():
            holder = read_claim(directory)
            if holder and holder != os.getpid():
                logger.info("superseded by pid=%s; leaving", holder)
                break
            current_identity = socket_identity(client.path)
            if current_identity is not None:
                if identity is None:
                    identity = current_identity
                elif current_identity != identity:
                    logger.info("socket belongs to a successor server; leaving")
                    break
            try:
                daemon.poll_once()
            except (OSError, HerdrError, json.JSONDecodeError) as error:
                now = time.time()
                if now - last_error > 30:
                    logger.warning("poll failed: %s", error)
                    last_error = now
            stop.wait(POLL_SECONDS)
    finally:
        state.save()
        logger.info("stopped pid=%s", os.getpid())
    return 0


def restart() -> int:
    directory = session_dir()
    logger = setup_logging(directory)
    old = read_claim(directory)
    legacy_pid = base_state_dir() / "daemon.pid"
    if not old and directory == base_state_dir() and legacy_pid.exists():
        try:
            old = int(legacy_pid.read_text().strip())
        except (OSError, ValueError):
            old = 0
    if alive(old) and old != os.getpid():
        try:
            os.kill(old, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.time() + 5
        while alive(old) and time.time() < deadline:
            time.sleep(0.05)
        if alive(old):
            logger.warning("old daemon %s did not stop; killing", old)
            try:
                os.kill(old, signal.SIGKILL)
            except OSError:
                pass
            time.sleep(0.2)
    try:
        legacy_pid.unlink()
    except OSError:
        pass
    env = os.environ.copy()
    log_file = open(directory / "live-title.log", "a")
    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log_file,
            start_new_session=True,
            env=env,
        )
    finally:
        log_file.close()
    deadline = time.time() + 6
    while time.time() < deadline:
        if proc.poll() is not None:
            print(f"daemon exited early with status {proc.returncode}", file=sys.stderr)
            return 1
        new_pid = read_claim(directory)
        if new_pid == proc.pid:
            print(f"Live Title restarted pid={proc.pid}")
            return 0
        time.sleep(0.05)
    print("daemon did not claim the session in time", file=sys.stderr)
    return 1


def status() -> int:
    directory = session_dir()
    pid = read_claim(directory)
    state = {}
    try:
        state = json.loads((directory / "state.json").read_text())
    except (OSError, ValueError):
        pass
    labels = {}
    for key, record in (state.get("sessions") or {}).items():
        if record.get("label"):
            labels[key] = record["label"]
    print(json.dumps({
        "pid": pid,
        "running": alive(pid),
        "socket": socket_path(),
        "state_dir": str(directory),
        "labels": labels,
        "locked_tabs": {k: v.get("locked") for k, v in (state.get("tabs") or {}).items() if v.get("locked")},
        "locked_panes": {k: v.get("locked") for k, v in (state.get("panes") or {}).items() if v.get("locked")},
    }, indent=2, sort_keys=True))
    return 0


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "run"
    if command in ("", "run"):
        return run_daemon()
    if command == "restart":
        return restart()
    if command == "status":
        return status()
    print(f"usage: {Path(argv[0]).name} [run|restart|status]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
