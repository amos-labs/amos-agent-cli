import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from conversation_index import ConversationIndex
from session import Conversations, Session, state_directory

HARNESS = Path(__file__).resolve().parents[1] / "harness.py"


class ConversationTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=tmp))

    def chat(self, *commands, args=()):
        result = subprocess.run([sys.executable, str(HARNESS), *args], input="\n".join((*commands, "/quit", "")),
                                capture_output=True, text=True, check=True)
        return result.stdout, result.stderr

    def test_older_conversation_round_trip_and_restart(self):
        with Session.open("default") as session:
            session.history = [{"role": "user", "content": "old question"}, {"role": "assistant", "content": "old answer"}]
            session.pending = {"task": "unfinished", "repo": str(Path.cwd())}
            session.save()
            old = json.loads(session.path.read_text())
            old.pop("last_agent")
            session.path.write_text(json.dumps(old))

        output, errors = self.chat("/new experiment", "/history", "/chats", "/prev", "/history",
                                   "/next", "/archive default", "/archived", "/restore default", "/switch default")
        self.assertFalse(errors, errors)
        self.assertIn("No saved exchanges", output)
        self.assertIn("old answer", output)
        self.assertIn("Archived default.", output)
        self.assertIn("Restored default.", output)
        output, errors = self.chat("/checkpoint", "/archive", "/chats")
        self.assertIn("unfinished", output)
        self.assertFalse(errors, errors)
        self.assertTrue((state_directory() / "sessions/archive/default.json").is_file())
        output, _ = self.chat("/history")
        self.assertIn("session experiment", output)
        self.assertNotIn("old answer", output)

    def test_terminal_startup_choices_while_original_chat_is_open(self):
        import harness

        with (
            patch.object(sys, "argv", ["agent"]),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stdout, "isatty", return_value=True),
            patch.object(harness, "which", return_value="/usr/bin/tmux"),
            patch.object(harness.persistent_terminal, "attach", side_effect=SystemExit) as attach,
        ):
            with patch("builtins.input", side_effect=AssertionError), self.assertRaises(SystemExit):
                harness.main()
            attach.assert_called_with("default", ["--session", "default"], control=False)
            with Session.open("project") as original:
                original.mode = "orchestrator"
                original.repo = str(Path.cwd())
                original.agent_models = {"orchestrator": {"provider": "amos-local", "model": "my-35b"}}
                original.history = [{"role": "user", "content": "First turn"}, {"role": "assistant", "content": "Done"}]
                original.save()
                with patch("builtins.input", return_value=""), self.assertRaises(SystemExit):
                    harness.main()
                attach.assert_called_with("project", ["--session", "project"], control=False)
                with patch("builtins.input", return_value="new"), self.assertRaises(SystemExit):
                    harness.main()
                name = Conversations().last()
                self.assertTrue(name.startswith("chat-"))
                attach.assert_called_with(name, ["--session", name], control=False)
                with Session.open(name) as fresh:
                    self.assertFalse(fresh.history)
                    self.assertEqual(fresh.agent_models, original.agent_models)
                    self.assertEqual(fresh.workspaces["orchestrator"], original.repo)
                self.assertEqual(Session(original.path).history, original.history)

    def test_existing_partial_retry_grouped_and_completed_repetitions_preserved(self):
        with Session.open("default") as session:
            session.mode = "orchestrator"
            task = "Check the selected sample"
            session.pending = {"task": task, "repo": str(Path.cwd()), "evidence": [], "inflight": None}
            user = {"role": "user", "content": task}
            session.history = [user, {"role": "assistant", "content": "Complete."},
                               user, {"role": "assistant", "content": "The task is incomplete. Evidence collected: blue"},
                               {"role": "user", "content": f"Working directory: {Path.cwd()}\n\n{task}"},
                               {"role": "assistant", "content": "Found a sample."}]
            session.save()
        output, _ = self.chat("/history 2", "/history search blue")
        self.assertIn("Turns 2–2 of 2", output)
        self.assertIn("Turn 2 · 2 attempts · unfinished · /continue", output)
        self.assertIn("› You\n│ Check the selected sample", output)
        self.assertIn("◆ Assistant\nFound a sample.", output)
        self.assertIn("Evidence collected: blue", output)
        self.assertRegex(output, r"Turn 2 · [^\n]*Evidence collected: blue")

    def test_attached_projects_survive_relaunch_and_stay_with_primary_checkout(self):
        base = state_directory().parent
        primary, other = base / "api", base / "web app"
        for repo in (primary, other):
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
        args = ("--repo", str(primary))
        self.chat("/projects", args=(*args, "--add-repo", str(other)))
        output, errors = self.chat("/projects", "/cd ../web app", "/projects",
                                   "/cd ../api", "/projects remove ../web app", args=args)
        self.assertFalse(errors, errors)
        self.assertIn(f"{primary} (current)\n{other}\n", output)
        self.assertNotIn(f"{other} (current)\n{primary}\n", output)
        self.assertEqual(Session(state_directory() / "sessions/default.json").projects[str(primary)], [])

    def test_project_agent_switch_and_restart_keep_the_selected_root(self):
        from harness import Workspace

        base = state_directory().parent
        root = base / "code-projects"
        cli = root / "amos-agent-cli"
        sibling = root / "amos-agent"
        cli.mkdir(parents=True)
        sibling.mkdir()
        with Session.open("default") as session:
            session.workspaces.update(orchestrator=str(sibling), coding=str(cli))
            session.mode = "coding"
            session.save()

        # Opening the existing conversation as the orchestrator uses the last
        # foreground project. A subsequent /repo choice survives both switches.
        output, errors = self.chat("/projects", f"/repo {root}", "/agent coding", "/projects",
                                   "/agent orchestrator", "/projects", args=("--agent", "orchestrator"))
        self.assertFalse(errors, errors)
        self.assertIn(f"{cli} (current)", output)
        self.assertEqual(output.count(f"{root} (current)"), 2)
        with Session.open("default") as session:
            session.mode = "orchestrator"
            ws = Workspace(Path(session.repo), [], None, None)
            for checkout in (sibling, cli):
                file = checkout / "services.py"
                file.write_text("old")
                self.assertIn("old", ws.read_file(str(file), 1, 1))
                ws.apply_edit(str(file), "old", "new")
                self.assertEqual(file.read_text(), "new")
            outside = base / "elsewhere.py"
            with self.assertRaises(ValueError) as failed:
                ws.apply_edit(str(outside), "", "new")
            self.assertIn(str(root), str(failed.exception))
            self.assertIn(str(outside), str(failed.exception))
            self.assertFalse(outside.exists())

    def test_conflicts_keep_current_chat_and_history(self):
        with Session.open("busy") as busy:
            busy.save()
            _, errors = self.chat("/new mine", "/new mine", "/switch busy", "/archive busy",
                                  "/switch missing", "/new ../escape")
            self.assertIn("already open", errors)
            self.assertIn("No active conversation", errors)
            self.assertIn("Session name must", errors)
            self.assertEqual(Conversations().last(), "mine")

    def test_named_chat_reopens_confirmed_subject_only_in_its_own_history(self):
        index = ConversationIndex(state_directory())
        for name, record in (("first", "signed Cobalt amendment"), ("second", "signed Juniper contract")):
            with Session.open(name) as session:
                session.history = [
                    {"role": "user", "content": record}, {"role": "assistant", "content": "Received."},
                    {"role": "user", "content": "Cobalt", "subject_source": "1/user"} if name == "first"
                    else {"role": "user", "content": "Thanks"}, {"role": "assistant", "content": "Okay."},
                ]
                session.save()
        for name in ("first", "second"):
            with Session.open(name) as session:
                result = index.candidates_in_chat(name, session.history, "unmatchedword")
                if name == "first":
                    self.assertEqual(result["last_user_selection"]["source"], "1/user")
                    self.assertEqual(result["matches"][0]["text"], "signed Cobalt amendment")
                else:
                    self.assertIsNone(result["last_user_selection"])
                    self.assertEqual(result["matches"], [])
                    self.assertFalse(index.candidates_in_chat(name, session.history, "Cobalt")["matches"])

    def test_search_existing_chats_archive_retry_reset_and_source_removal(self):
        index = ConversationIndex(state_directory())
        with Session.open("alpha") as session:
            session.history = [{"role": "user", "content": "What was approved?"},
                               {"role": "assistant", "content": "Current decision " + "x" * 3000 + " ship it",
                                "attempts": ["Pending zirconium review"]}]
            session.save()  # Existing JSON saved by an older harness.
        with Session.open("beta") as other:
            other.history = [{"role": "user", "content": "What ships?"}, {"role": "assistant", "content": "zirconium"}]
            other.save(index_history=True)
            with index.database() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM turns WHERE chat='beta'").fetchone()[0], 1)
            volatile = other.in_memory()
            volatile.history[-1]["content"] = "privatemailfixture"
            volatile.save(index_history=True)
        self.assertEqual(index.path.stat().st_mode & 0o777, 0o600)
        results = index.search_conversations("zirconium")
        self.assertIn("alpha · turn 1", results)
        self.assertIn("beta · turn 1", results)
        self.assertIn("earlier attempt 1", index.read_conversation_turn("alpha", 1))
        self.assertIn("ship it", index.read_conversation_turn("alpha", 1, 3000))
        self.assertEqual(index.search_conversations("privatemailfixture"), "No matching turns.")
        self.chat("/archive alpha", "/restore alpha", "/archive alpha")
        self.assertIn("alpha · turn 1 (archived)", index.search_conversations("zirconium"))
        self.chat("/reset", args=("--session", "beta"))
        self.assertNotIn("beta", index.search_conversations("zirconium"))
        (state_directory() / "sessions/archive/alpha.json").unlink()
        self.assertEqual(index.search_conversations("zirconium"), "No matching turns.")

    def test_failed_queue_selection_leaves_prompt_available_and_task_unstarted(self):
        with Session.open("todo") as session:
            item = session.enqueue_prompt("Read the report")
            with patch("session.write_private_json", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    session.take_prompt(item, repo=Path.cwd())
            self.assertEqual(session.queued_prompts, {item: "Read the report"})
            self.assertIsNone(session.pending)
        self.chat("/archive todo", "/restore todo")
        with Session.open("todo") as restored:
            self.assertEqual(restored.queued_prompts, {item: "Read the report"})
            self.assertIsNone(restored.pending)

    def test_archive_preserves_long_history_and_private_mail(self):
        with Session.open("default") as session:
            session.history = [{"role": "user", "content": "a"*5000}, {"role": "assistant", "content": "b"*7000}] * 60
            session.save()
            expected = session.history
        self.chat("/archive")
        archived = state_directory() / "sessions/archive/default.json"
        self.assertEqual(expected, json.loads(archived.read_text())["history"])
        output, errors = self.chat("/archive", args=("--mail", "--session", "private"))
        self.assertIn("Private mail", errors)
        self.assertFalse((archived.parent / "private.json").exists())


if __name__ == "__main__":
    unittest.main()
