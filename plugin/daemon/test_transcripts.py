"""A Claude Code transcript read as chat items (transcripts.py).
Run: python3 -m unittest discover -s plugin/daemon -p test_transcripts.py"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import transcripts  # noqa: E402


def rec(kind, content, uuid, **extra):
    return {"type": kind, "uuid": uuid, "timestamp": "2026-12-01T10:00:00Z", "message": {"content": content}, **extra}


class TailTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="peerlink-transcript-")
        self.path = os.path.join(self.dir, "s.jsonl")
        open(self.path, "w").close()
        self.store = transcripts.Transcripts(lambda name, inp: f"{name}:{(inp or {}).get('command', '')}")
        self.old = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = self.dir
        os.makedirs(os.path.join(self.dir, "projects", "-x-proj"))
        self.path = os.path.join(self.dir, "projects", "-x-proj", "sid-0001.jsonl")
        open(self.path, "w").close()

    def tearDown(self):
        if self.old is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = self.old

    def write(self, *records, partial=""):
        with open(self.path, "a", encoding="utf-8", newline="") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
            f.write(partial)

    def test_it_finds_the_file_by_folder_or_by_session_id_alone(self):
        self.assertEqual(transcripts.transcript_path("/x/proj", "sid-0001"), self.path)
        self.assertEqual(transcripts.transcript_path("/moved/elsewhere", "sid-0001"), self.path)
        self.assertEqual(transcripts.transcript_path("/x/proj", "../../etc"), "")
        self.assertEqual(transcripts.transcript_path("/x/proj", "sid-9999"), "")

    def test_text_tools_and_results_become_items_and_a_cursor_returns_only_what_is_new(self):
        self.write(rec("user", "<system-reminder>ignore</system-reminder>fix the build", "u1"),
                   rec("assistant", [{"type": "text", "text": "On it."},
                                     {"type": "tool_use", "id": "tool1", "name": "Bash", "input": {"command": "make", "x": 1}}], "a1"),
                   rec("user", "side", "u0", isSidechain=True))
        page = self.store.page("sid-0001", "/x/proj", "")
        self.assertEqual([(i["role"], i["kind"], i.get("text") or i.get("summary")) for i in page["items"]],
                         [("user", "text", "fix the build"), ("assistant", "text", "On it."), ("assistant", "tool", "Bash:make")])
        self.assertEqual(page["items"][0]["source"], "human")
        self.assertEqual(page["items"][2]["input"], {"command": "make"})
        self.assertTrue(page["cursor"].startswith("sid-0001."))
        # Nothing new: nothing back, same cursor.
        again = self.store.page("sid-0001", "/x/proj", page["cursor"])
        self.assertEqual((again["items"], again["cursor"]), ([], page["cursor"]))
        # The tool's result patches its item, which comes back after the cursor with the result; a half-written
        # line waits.
        self.write(rec("user", [{"type": "tool_result", "tool_use_id": "tool1", "content": "ok", "is_error": False}], "u2"),
                   rec("assistant", [{"type": "text", "text": "Built."}], "a2"), partial='{"type": "user", "mess')
        later = self.store.page("sid-0001", "/x/proj", page["cursor"])
        self.assertEqual([(i["id"], i.get("result")) for i in later["items"]],
                         [("tool1", {"text": "ok", "truncated": False, "isError": False}), ("a2:0", None)])
        with open(self.path, "a", encoding="utf-8", newline="") as f:
            f.write('age": {"content": "thanks"}, "uuid": "u3"}\n')
        last = self.store.page("sid-0001", "/x/proj", later["cursor"])
        self.assertEqual([i["text"] for i in last["items"]], ["thanks"])

    def test_a_cursor_from_another_session_resets_and_a_long_gap_says_so(self):
        self.write(*[rec("user", f"message {n}", f"u{n}") for n in range(5)])
        page = self.store.page("sid-0001", "/x/proj", "sid-old.120", limit=3)
        self.assertEqual((page.get("reset"), page.get("gap")), (True, True))
        self.assertEqual([i["text"] for i in page["items"]], ["message 2", "message 3", "message 4"])

    def test_plugin_messages_and_commands_are_cleaned(self):
        self.write(rec("user", "The peerlink plugin sent a message:\nhello from a peer\n\n(Reply with send_message, ...)", "u1"),
                   rec("user", "<command-name>/review</command-name>\n<command-args>now</command-args>", "u2"))
        items = self.store.page("sid-0001", "/x/proj", "")["items"]
        self.assertEqual([(i["text"], i["source"]) for i in items], [("hello from a peer", "peerlink"), ("/review now", "command")])


if __name__ == "__main__":
    unittest.main()
