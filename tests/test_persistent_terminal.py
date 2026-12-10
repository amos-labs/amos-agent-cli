import json
import os
from pathlib import Path
import pty
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import unittest

import persistent_terminal


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("tmux"), "tmux required for live client tests")
class PersistentTerminalTest(unittest.TestCase):
    def test_detach_mid_command_and_rejoin_same_conversation(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            env = dict(os.environ, TERM="xterm-256color", XDG_STATE_HOME=temp, XDG_CONFIG_HOME=temp, PROMPT_TOOLKIT_NO_CPR="1")
            from unittest.mock import patch
            with patch.dict(os.environ, XDG_STATE_HOME=temp):
                server = persistent_terminal.server()

            def launch():
                pid, fd = pty.fork()
                if pid == 0:
                    termios.tcsetwinsize(0, (30, 90))
                    os.execve(sys.executable, [sys.executable, str(ROOT / "harness.py"),
                                              "--session", "integration", "--repo", temp], env)
                return pid, fd

            def wait_for(predicate, description):
                deadline = time.monotonic() + 10
                while not predicate():
                    if time.monotonic() >= deadline:
                        self.fail(description)
                    time.sleep(.04)

            def capture():
                return subprocess.run([*server, "capture-pane", "-p"], capture_output=True).stdout

            pid, fd = launch()
            try:
                wait_for(lambda: b"auto \xc2\xb7 " in capture(), "missing live prompt")
                os.write(fd, b"!touch started && sleep 1 && echo once >> finished\r")
                wait_for(lambda: (work / "started").exists(), "foreground command never began")
                os.close(fd)
                fd = None
                os.waitpid(pid, 0)
                pid = None
                wait_for(lambda: (work / "finished").exists(), "work stopped on disconnect")
                pid, fd = launch()
                wait_for(lambda: subprocess.run([*server, "list-clients"], capture_output=True).stdout,
                         "second client did not reattach")
                os.write(fd, b"/new switched\r")
                renamed = persistent_terminal.session_name("switched")
                wait_for(lambda: renamed.encode() in subprocess.run(
                    [*server, "list-sessions", "-F", "#{session_name}"], capture_output=True).stdout,
                         "conversation switch did not update the live session")
                os.write(fd, b"/quit\r")
                self.assertEqual(os.waitpid(pid, 0)[1], 0)
                pid = None
                self.assertEqual((work / "finished").read_text(), "once\n")
                events = (work / "coding-harness/logs/integration.jsonl").read_text().splitlines()
                self.assertEqual(sum(json.loads(e)["event"] == "session_started" for e in events), 1)
            finally:
                subprocess.run([*server, "kill-server"], capture_output=True)
                if fd is not None:
                    os.close(fd)
                if pid and os.waitpid(pid, os.WNOHANG)[0] == 0:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
