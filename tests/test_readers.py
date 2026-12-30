import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import readers


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.r = readers.SessionReaders(str(self.home))

    def tearDown(self):
        self.tmp.cleanup()

    def write_lines(self, path: Path, lines: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")

    def test_pi_recent_user_messages_skip_tool_results(self):
        path = self.home / "pi.jsonl"
        self.write_lines(path, [
            {"type": "session", "id": "s1"},
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "Fix the login redirect"}]}},
            {"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": "Sure"}]}},
            {"type": "message", "message": {"role": "user", "content": [{"type": "tool_result", "text": "noise"}]}},
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "now run the tests"}]}},
        ])
        got = self.r.read("pi", "path", str(path), str(self.home))
        self.assertIsNotNone(got)
        self.assertEqual(got.messages, ("Fix the login redirect", "now run the tests"))

        with open(path, "a") as handle:
            handle.write(json.dumps({"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "and commit it"}]}}) + "\n")
        again = self.r.read("pi", "path", str(path), str(self.home))
        self.assertEqual(again.messages[-1], "and commit it")
        self.assertNotEqual(got.fingerprint, again.fingerprint)

    def test_claude_locates_by_session_id(self):
        sid = "11111111-2222-3333-4444-555555555555"
        path = self.home / ".claude/projects/-work-demo" / f"{sid}.jsonl"
        self.write_lines(path, [
            {"type": "user", "message": {"role": "user", "content": "Review the auth middleware"}},
            {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta noise"}},
            {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "ignored"}]}},
            {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "Make it stricter"}]}},
        ])
        got = self.r.read("claude", "id", sid, str(self.home))
        self.assertEqual(got.messages, ("Review the auth middleware", "Make it stricter"))

    def test_codex_locates_rollout_and_reads_user_items(self):
        sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        path = self.home / ".codex/sessions/2026/12/29" / f"rollout-2026-12-29T10-00-00-{sid}.jsonl"
        self.write_lines(path, [
            {"type": "session_meta", "payload": {"cwd": "/work/demo"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Plan the migration"}},
            {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "Write the tests"}]}}},
        ])
        got = self.r.read("codex", "id", sid, str(self.home))
        self.assertEqual(got.messages, ("Plan the migration", "Write the tests"))

    def test_opencode_reads_user_rows_from_sqlite(self):
        db = self.home / ".local/share/opencode/opencode.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER, data TEXT)")
        con.execute("INSERT INTO session_message VALUES ('m1','ses_abc','user',1,?)",
                    (json.dumps({"text": "Install the plugin"}),))
        con.execute("INSERT INTO session_message VALUES ('m2','ses_abc','user',2,?)",
                    (json.dumps({"text": "Run its tests"}),))
        con.commit()
        con.close()
        got = self.r.read("opencode", "id", "ses_abc", "")
        self.assertEqual(got.messages, ("Install the plugin", "Run its tests"))

    def test_hermes_reads_user_messages_from_state_db(self):
        db = self.home / ".hermes/state.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE messages (id INTEGER, session_id TEXT, role TEXT, content TEXT)")
        con.execute("INSERT INTO messages VALUES (10, 'local-abc', 'user', 'Tidy the notes')")
        con.execute("INSERT INTO messages VALUES (11, 'local-abc', 'assistant', 'Done')")
        con.execute("INSERT INTO messages VALUES (12, 'local-abc', 'user', 'Push the changes')")
        con.commit()
        con.close()
        got = self.r.read("hermes", "id", "local-abc", "")
        self.assertEqual(got.messages, ("Tidy the notes", "Push the changes"))

    def test_grok_reads_chat_history_by_session_id(self):
        sid = "cccccccc-dddd-eeee-ffff-000000000000"
        path = self.home / ".grok/sessions" / "-tmp" / sid / "chat_history.jsonl"
        self.write_lines(path, [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "Draft the release notes"},
            {"role": "assistant", "content": "Here is a draft"},
            {"role": "user", "content": "Add the migration step"},
        ])
        got = self.r.read("grok", "id", sid, "")
        self.assertEqual(got.messages, ("Draft the release notes", "Add the migration step"))

    def test_antigravity_reads_brain_transcript(self):
        sid = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
        path = self.home / ".gemini/antigravity-cli/brain" / sid / ".system_generated/logs/transcript.jsonl"
        self.write_lines(path, [
            {"type": "USER_INPUT", "content": "<USER_REQUEST>\nSet up the mouse\n</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "content": "Working on it"},
        ])
        got = self.r.read("agy", "id", sid, "")
        self.assertEqual(got.messages, ("Set up the mouse",))


if __name__ == "__main__":
    unittest.main()
