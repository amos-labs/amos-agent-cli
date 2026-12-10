"""Exercise live controls through the CLI's real terminal, using a scripted model."""
import json
import os
from pathlib import Path
import pty
import select
import signal
import sys
import tempfile
import termios
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]


def run_cli_fixture(work):
    sys.path.insert(0, str(ROOT))
    import harness

    def bash(identifier, command):
        return {"id": identifier, "function": {"name": "bash", "arguments": json.dumps({"command": command})}}

    def replies():
        messages = yield {"tool_calls": [
            bash("first", "echo once >> effect; touch running; sleep 0.8; echo observed"),
            bash("stale", "touch stale-action"),
        ]}
        assert messages[-1]["content"] == "use the first result"
        assert any("observed" in m["content"] for m in messages if m["role"] == "tool")
        assert any("Skipped" in m["content"] for m in messages if m["role"] == "tool")
        yield {"content": "Verified tool steering."}
        print("WAITING_FOR_GUIDANCE", flush=True)
        yield None
        messages = yield {"content": "Verified model steering."}
        yield {"tool_calls": [bash("long", "sleep 40 & echo $! > grandchild; wait; touch stale-shell")]}
        messages = yield {"content": "Replace this response"}
        print("WAITING_FOR_CTRL_C", flush=True)
        yield None

    script = replies()
    number = 0

    def chat(profile, model, messages, tools, display):
        nonlocal number
        number += 1
        reply = next(script) if number == 1 else script.send(messages)
        if number == 2:
            print("STREAMING_REPLY", flush=True)
            for _ in range(8):
                time.sleep(.07)
                display("text", "Still working.\n")
        if number == 3:
            assert "Describe the example" in messages[-1]["content"]
        if number == 4:
            assert messages[-1]["content"] == "focus on blue and the green labels"
        if number == 6:
            assert "only summarize" in messages[-1]["content"]
            assert "Last operation may have run" in messages[-1]["content"]
            return {"content": "Verified stopped-task steering."}
        if reply is None:
            time.sleep(40)
            raise AssertionError("The model request was never interrupted")
        return reply

    harness.chat = chat
    sys.argv = ["agent", "--direct", "--agent", "coding", "--model", "qwen3.8-27b",
                "--repo", str(work), "--no-keep-awake", "--no-thinking"]
    return harness.main()


def run_orchestrator_fixture(work):
    sys.path.insert(0, str(ROOT))
    import harness

    def model(profile, model, messages, tools, display):
        if any(t["function"]["name"] == "select_thread" for t in tools):
            assert messages[-1]["content"].endswith("Who owns the report?")
            return {"content": "The preview team owns the report."}
        (work / "investigating").touch()
        time.sleep(20)
        raise AssertionError("The foreground model request was never interrupted")

    harness.chat = model
    sys.argv = ["agent", "--direct", "--agent", "orchestrator", "--repo", str(work),
                "--no-keep-awake", "--no-thinking"]
    return harness.main()


class InteractiveControlsTest(unittest.TestCase):
    def test_interrupted_orchestrator_preserves_order_of_speech_and_explicit_commands(self):
        sys.path.insert(0, str(ROOT))
        import turn_input
        from unittest.mock import patch, Mock

        controls = turn_input.TurnInput(Mock(encoding="utf-8"), conversation=True)
        with patch.object(controls, "read_lines", side_effect=[
            ["What happened to the report?", "/steer use the latest draft", "Something else entirely."], [], []
        ]):
            for exception, expected in [(turn_input.ConversationInput, "What happened to the report?"),
                                        (turn_input.SteeringRequested, "use the latest draft"),
                                        (turn_input.ConversationInput, "Something else entirely.")]:
                with self.assertRaises(exception) as caught:
                    controls.check()
                self.assertIs(type(caught.exception), exception)
                self.assertEqual(controls.take_updates(), [expected])

    def test_ordinary_message_while_the_orchestrator_is_inside_a_model_call(self):
        self.check_orchestrator_interruption()

    def test_live_prompt_on_an_already_noncanonical_terminal(self):
        self.check_orchestrator_interruption(noncanonical=True)

    def check_orchestrator_interruption(self, *, noncanonical=False):
        with tempfile.TemporaryDirectory() as home:
            work = Path(home) / "work"
            work.mkdir()
            pid, fd = pty.fork()
            if pid == 0:
                env = dict(os.environ, AMOS_STATE_DIR=home, TERM="xterm-256color", NO_COLOR="1",
                           PROMPT_TOOLKIT_NO_CPR="1")
                termios.tcsetwinsize(0, (30, 120))
                if noncanonical:
                    import tty
                    tty.setraw(0)
                os.execve(sys.executable, [sys.executable, __file__, "--orchestrator-fixture", str(work)], env)

            transcript = bytearray()
            def until(marker):
                deadline = time.monotonic() + 8
                while marker not in transcript:
                    if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                        self.fail(f"Missing {marker!r}: {bytes(transcript[-800:])!r}")
                    transcript.extend(os.read(fd, 65536))
            try:
                until(str(work).encode())
                os.write(fd, b"Prepare the preview report.\r")
                deadline = time.monotonic() + 8
                while not (work / "investigating").exists():
                    if time.monotonic() >= deadline:
                        self.fail("The first foreground task did not start.")
                    time.sleep(.02)
                os.write(fd, b"Who owns the report?")
                until("› Who owns the report?".encode())
                def publish_question(number, marker):
                    folder = Path(home) / "jobs" / "aaaa1111bbbb"
                    folder.mkdir(parents=True, exist_ok=True)
                    question = {"id": f"q{number}", "text": "Diagnostic detail. " * 16 + marker}
                    data = {"id": folder.name, "owner": "default", "agent": "coding", "repo": str(work),
                            "task": "Check the patch", "updated": time.time(),
                            "status": "awaiting_answer", "questions": [question]}
                    tmp = folder / "pending"
                    tmp.write_text(json.dumps(data))
                    tmp.replace(folder / "job.json")
                if not noncanonical:
                    publish_question(1, "Which database should verify the patch?")
                    until(b"Which database should verify the patch?")
                    until(b"/jobs answer aaaa1111bbbb q1 YOUR ANSWER")
                os.write(fd, b"\r")
                until(b"The preview team owns the report.")
                if not noncanonical:
                    publish_question(2, "Which check should run next?")
                    until(b"/jobs answer aaaa1111bbbb q2 YOUR ANSWER")
                    self.assertEqual(transcript.count(b"Which database should verify the patch?"), 1)
                if noncanonical:
                    (work / "investigating").unlink()
                    os.write(fd, b"/continue\r")
                    deadline = time.monotonic() + 8
                    while not (work / "investigating").exists():
                        if time.monotonic() >= deadline:
                            self.fail("The interrupted task did not resume.")
                        time.sleep(.02)
                    os.write(fd, b"\x03")
                    until(b"Stopped.")
                os.write(fd, b"/quit\r")
                self.assertEqual(os.waitpid(pid, 0)[1], 0)
                state = json.loads((Path(home) / "sessions/default.json").read_text())
                self.assertEqual(state["checkpoints"]["orchestrator"]["task"], "Prepare the preview report.")
                self.assertTrue(any("Who owns the report?" in entry["content"] for entry in state["history"]))
            finally:
                try:
                    if os.waitpid(pid, os.WNOHANG)[0] == 0:
                        os.kill(pid, signal.SIGTERM)
                        os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
                os.close(fd)

    def test_hangup_preserves_unsent_draft_and_logs_the_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            draft = Path(temp) / "coding-harness/sessions/default.draft"
            log = Path(temp) / "coding-harness/logs/default.jsonl"
            def start():
                pid, fd = pty.fork()
                if pid == 0:
                    termios.tcsetwinsize(0, (24, 80))
                    env = dict(os.environ, TERM="xterm-256color", XDG_STATE_HOME=temp, XDG_CONFIG_HOME=temp, NO_COLOR="1")
                    os.execve(sys.executable, [sys.executable, str(ROOT / "harness.py"), "--direct", "--session", "default", "--repo", temp], env)
                return pid, fd

            def until(fd, marker):
                out = b""
                end = time.monotonic() + 6
                while marker not in out:
                    if not select.select([fd], [], [], max(0, end - time.monotonic()))[0]:
                        self.fail(f"Missing terminal output {marker!r}")
                    out += os.read(fd, 65536)

            pid, fd = start()
            try:
                until(fd, b"auto \xc2\xb7 ")
                os.write(fd, b"unfinished cross-project note")
                until(fd, b"cross-project note")
                os.kill(pid, signal.SIGHUP)
                _, status = os.waitpid(pid, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 128 + signal.SIGHUP)
            finally:
                os.close(fd)
            self.assertEqual(json.loads(draft.read_text())["text"], "unfinished cross-project note")
            self.assertEqual(draft.stat().st_mode & 0o777, 0o600)
            last = json.loads(log.read_text().splitlines()[-1])
            self.assertEqual((last["event"], last["reason"]), ("session_exit", "SIGHUP"))
            pid, fd = start()
            try:
                until(fd, b"cross-project note")
                os.kill(pid, signal.SIGKILL)
                _, status = os.waitpid(pid, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
            finally:
                os.close(fd)
            pid, fd = start()
            try:
                until(fd, b"cross-project note")
                self.assertTrue(any(json.loads(line)["event"] == "previous_exit_unrecorded"
                                    for line in log.read_text().splitlines()))
                os.write(fd, b"\x15/quit\r")
                self.assertEqual(os.waitpid(pid, 0)[1], 0)
            finally:
                os.close(fd)
            self.assertFalse(draft.exists())
            self.assertNotIn("cross-project note", log.read_text())

    def test_steer_and_stop_in_the_same_conversation(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "work"
            work.mkdir()
            pid, fd = pty.fork()
            if pid == 0:
                env = dict(os.environ, TERM="xterm-256color", NO_COLOR="1", PROMPT_TOOLKIT_NO_CPR="1",
                           XDG_STATE_HOME=temp)
                os.execve(sys.executable, [sys.executable, __file__, "--fixture", str(work)], env)
            termios.tcsetwinsize(fd, (32, 110))
            transcript = bytearray()

            def expect(text):
                target = text.encode()
                deadline = time.monotonic() + 8
                while target not in transcript:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                        self.fail(f"Waiting for {text!r}: {bytes(transcript[-1200:])!r}")
                    transcript.extend(os.read(fd, 65536))
                del transcript[:transcript.index(target) + len(target)]

            def send(line):
                os.write(fd, line.encode() + b"\r")

            def wait_file(name):
                deadline = time.monotonic() + 8
                while not (work / name).exists():
                    if time.monotonic() >= deadline:
                        self.fail(f"Missing tool side effect {name}: {bytes(transcript[-800:])!r}")
                    time.sleep(.02)

            try:
                expect(f"qwen3.8-27b · {work}")
                send("/cd ..")
                expect(f"qwen3.8-27b · {work.parent}")
                send("/cd work")
                expect(f"qwen3.8-27b · {work}")
                send("/model amos-local fixture-model")
                expect(f"fixture-model · {work}")
                send("Run the example")
                wait_file("running")
                send("use the first result")
                expect("STREAMING_REPLY")
                os.write(fd, b"Describe the exam")
                expect("› Describe the exam")
                draft = Path(temp) / "coding-harness/sessions/default.draft"
                self.assertEqual(json.loads(draft.read_text())["text"], "Describe the exam")
                expect(f"fixture-model · {work}\x1b[31;20H")
                self.assertEqual((work / "effect").read_text(), "once\n")
                self.assertFalse((work / "stale-action").exists())

                # The default editor restores the draft entered during streaming.
                expect("› Describe the exam")
                expect(f"fixture-model · {work}")
                send("ple")
                expect("WAITING_FOR_GUIDANCE")
                send("/queue inspect the second project")
                expect("Queued prompt #1.")
                send("/queue another follow-up")
                expect("Queued prompt #2.")
                send("/queue run 2")
                expect("once you're back at the prompt.")
                send("/queue remove 1")
                expect("Removed queued prompt #1.")
                send("/queue")
                expect("#2  another follow-up")
                send("/history 1")
                expect("Turns 1–1 of 2")
                send("/continue")
                expect("This turn is already running.")
                termios.tcsetwinsize(fd, (16, 21))
                os.write(fd, b"/steer focus on blxe\x1b[D\x7fu\x1b[C and the green labels")
                expect("› /steer focus on ")
                expect("  blue and the green ")
                expect("  labels")
                os.write(fd, b"\r")
                termios.tcsetwinsize(fd, (32, 110))
                expect("Verified model steering.")

                expect(f"fixture-model · {work}")
                send("Run the long command")
                wait_file("grandchild")
                send("/stop")
                expect("Stopped.")
                self.assertFalse((work / "stale-shell").exists())
                if sys.platform.startswith("linux"):
                    stat = Path("/proc") / (work / "grandchild").read_text().strip() / "stat"
                    self.assertTrue(not stat.exists() or stat.read_text().split()[2] == "Z")

                expect(f"fixture-model · {work}")
                send("/steer only summarize")
                expect("Verified stopped-task steering.")
                expect(f"fixture-model · {work}")
                send("One more request")
                expect("WAITING_FOR_CTRL_C")
                os.write(fd, b"\x03")
                expect("Stopped.")
                expect(f"fixture-model · {work}")
                send("/quit")
                session = Path(temp) / "coding-harness/sessions/default.json"
                data = json.loads(session.read_text())
                self.assertIn("focus on blue", str(data["history"]))
                self.assertEqual(data["pending"]["task"], "One more request")
                self.assertEqual(data["queued_prompts"], {"2": "another follow-up"})
                self.assertNotIn("another follow-up", str(data["history"]))
            finally:
                if os.waitpid(pid, os.WNOHANG)[0] == 0:
                    os.kill(pid, signal.SIGTERM)
                    os.waitpid(pid, 0)
                os.close(fd)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--orchestrator-fixture"]:
        sys.exit(run_orchestrator_fixture(Path(sys.argv[2])))
    if sys.argv[1:2] == ["--fixture"]:
        sys.exit(run_cli_fixture(Path(sys.argv[2])))
    unittest.main()
