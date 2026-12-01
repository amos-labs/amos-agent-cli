"""Attach interactive clients to a private, local tmux server."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

from session import state_directory


def server():
    namespace = hashlib.sha256(os.fsencode(state_directory().resolve())).hexdigest()[:16]
    return ["tmux", "-L", "amos-" + namespace, "-f", "/dev/null"]


def session_name(name):
    return "amos-" + name.encode().hex()


def attach(name, argv, *, control=False):
    if not shutil.which("tmux"):
        raise ValueError("Persistent sessions require tmux. Install tmux or use agent --direct.")
    command = server()
    if control:
        command.append("-C")
    command.extend(["new-session", "-A", "-s", session_name(name), "-c", os.getcwd(),
                    sys.executable, str(Path(__file__).with_name("harness.py")), "--owned-terminal", *argv])
    env = os.environ.copy()
    env.pop("TMUX", None)
    os.execvpe(command[0], command, env)


def renamed(name):
    if os.environ.get("TMUX_PANE") and os.environ.get("AMOS_PERSISTENT_PANE") == os.environ["TMUX_PANE"]:
        subprocess.run([*server(), "rename-session", "-t", os.environ["TMUX_PANE"], session_name(name)],
                       check=True)
