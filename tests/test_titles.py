import importlib.util
import logging
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "herdr-live-title.py"
spec = importlib.util.spec_from_file_location("live_title", SCRIPT)
live_title = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live_title)


class FakeClient:
    def __init__(self, snapshot):
        self.snapshot_data = snapshot
        self.calls = []

    def snapshot(self):
        return self.snapshot_data

    def rename_tab(self, tab_id, label):
        self.calls.append(("tab", tab_id, label))

    def rename_pane(self, pane_id, label):
        self.calls.append(("pane", pane_id, label))


def pane(pid, tab, agent="pi", status="working", label=None, revision=1):
    data = {
        "pane_id": pid,
        "tab_id": tab,
        "agent": agent,
        "agent_status": status,
        "revision": revision,
        "cwd": "/home/xavier",
        "agent_session": {"agent": agent, "kind": "path", "value": f"/tmp/{pid}.jsonl"},
    }
    if label is not None:
        data["label"] = label
    return data


def tab(tid, number, label):
    return {"tab_id": tid, "label": label, "number": number, "workspace_id": "w1"}


class CleanLabelTests(unittest.TestCase):
    def test_strips_wrappers_and_limits_length(self):
        self.assertEqual(live_title.clean_label('"Fix login redirect."\n', ""), "Fix login redirect")
        self.assertEqual(live_title.clean_label("Title: Review auth middleware", ""), "Review auth middleware")
        long = live_title.clean_label("Refactor the entire authentication middleware layer", "")
        self.assertLessEqual(len(long), 32)
        self.assertFalse(long.endswith(" "))

    def test_keeps_current_when_model_has_nothing(self):
        self.assertEqual(live_title.clean_label("(none)", "Current task"), "Current task")


class TabChoiceTests(unittest.TestCase):
    def test_focused_agent_speaks_for_the_tab(self):
        panes = [pane("p1", "t1", status="idle"), pane("p2", "t1", status="working")]
        labels = {"p1": "Review docs", "p2": "Fix tests"}
        self.assertEqual(live_title.choose_tab_label(tab("t1", 1, "x"), panes, {"t1": "p1"}, labels), "Review docs")

    def test_working_agent_speaks_when_focus_is_elsewhere(self):
        shell = {"pane_id": "p0", "tab_id": "t1", "cwd": "/home/xavier"}
        panes = [shell, pane("p2", "t1", status="working")]
        labels = {"p2": "Fix tests"}
        self.assertEqual(live_title.choose_tab_label(tab("t1", 1, "x"), panes, {"t1": "p0"}, labels), "Fix tests")

    def test_no_agent_clears_our_tab_name(self):
        self.assertEqual(live_title.choose_tab_label(tab("t1", 1, "x"), [], {}, {}), "")


class LabelStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.json"
        self.log = logging.getLogger("test")
        self.state = live_title.LabelState(self.path, self.log)

    def tearDown(self):
        self.tmp.cleanup()

    def test_first_pass_names_existing_label_then_writes(self):
        self.calls = []
        self.state.observe("tabs", [("t1", "xavier", {"xavier", "1", ""})], settled=False)
        self.state.data["settled"] = True
        self.state.apply("tabs", "t1", "xavier", "Fix login", lambda i, l: self.calls.append((i, l)))
        self.assertEqual(self.calls, [("t1", "Fix login")])
        self.state.observe("tabs", [("t1", "Fix login", {"xavier", "1"})], settled=True)
        self.assertFalse(self.state.data["tabs"]["t1"]["locked"])

    def test_manual_rename_is_locked_until_cleared(self):
        self.calls = []
        self.state.observe("tabs", [("t1", "xavier", {"xavier", "1", ""})], settled=True)
        self.state.observe("tabs", [("t1", "My tab", {"xavier", "1", ""})], settled=True)
        self.assertEqual(self.state.data["tabs"]["t1"]["locked"], "My tab")
        self.state.apply("tabs", "t1", "My tab", "Fix login", lambda i, l: self.calls.append((i, l)))
        self.assertEqual(self.calls, [])

        # Clearing the name hands the tab back.
        self.state.observe("tabs", [("t1", "", {"xavier", "1", ""})], settled=True)
        self.assertEqual(self.state.data["tabs"]["t1"]["locked"], "")
        self.state.apply("tabs", "t1", "", "Fix login", lambda i, l: self.calls.append((i, l)))
        self.assertEqual(self.calls, [("t1", "Fix login")])

    def test_new_tab_with_a_custom_name_after_start_is_locked(self):
        self.state.observe("tabs", [("t1", "xavier", {"xavier", "1"})], settled=True)
        self.assertEqual(self.state.data["tabs"]["t1"]["locked"], "")
        self.state.observe("tabs", [("t1", "xavier", {"xavier", "1"}), ("t2", "Work log", {"xavier", "2"})], settled=True)
        self.assertEqual(self.state.data["tabs"]["t2"]["locked"], "Work log")
        self.state.observe("tabs", [("t1", "xavier", {"xavier", "1"}), ("t2", "Other manual", {"tmp", "2"})], settled=True)
        self.assertEqual(self.state.data["tabs"]["t2"]["locked"], "Other manual")

    def test_clear_only_removes_a_label_we_wrote(self):
        self.calls = []
        self.state.observe("panes", [("p1", "", {""})], settled=True)
        self.state.apply("panes", "p1", "", "Fix login", lambda i, l: self.calls.append((i, l)))
        self.state.observe("panes", [("p1", "Fix login", {""})], settled=True)
        self.state.apply("panes", "p1", "Fix login", "", lambda i, l: self.calls.append((i, l)))
        self.assertEqual(self.calls, [("p1", "Fix login"), ("p1", "")])


class DaemonTests(unittest.TestCase):
    def test_poll_renames_agent_pane_and_tab_and_leaves_shell_alone(self):
        snapshot = {
            "tabs": [tab("t1", 1, "xavier"), tab("t2", 2, "shell")],
            "panes": [
                pane("p1", "t1", label="xavier"),
                {"pane_id": "p2", "tab_id": "t2", "cwd": "/home/xavier", "revision": 2, "label": "shell"},
            ],
            "layouts": [{"tab_id": "t1", "focused_pane_id": "p1"}, {"tab_id": "t2", "focused_pane_id": "p2"}],
        }
        client = FakeClient(snapshot)
        with tempfile.TemporaryDirectory() as tmp:
            state = live_title.LabelState(Path(tmp) / "state.json", logging.getLogger("test"))
            state.data["sessions"]["pi:/tmp/p1.jsonl"] = {"label": "Fix login", "summarized_fp": "x"}
            daemon = live_title.Daemon(client, state, logging.getLogger("test"))
            daemon.readers.read = lambda *a, **k: None
            daemon.poll_once()
            self.assertIn(("pane", "p1", "Fix login"), client.calls)
            self.assertIn(("tab", "t1", "Fix login"), client.calls)
            self.assertNotIn(("pane", "p2", "x"), client.calls)
            self.assertFalse(any(call[1] == "t2" for call in client.calls))


if __name__ == "__main__":
    unittest.main()
