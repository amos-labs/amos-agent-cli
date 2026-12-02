"""One state root for every local AMOS entry point."""

import os
from pathlib import Path


def state_directory():
    explicit = os.environ.get("AMOS_STATE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    branded = state / "amos-agent-cli"
    legacy = state / "coding-harness"
    if branded.exists() and legacy.exists() and not branded.samefile(legacy):
        if any(legacy.iterdir()) and any(branded.iterdir()):
            raise ValueError(
                "Two AMOS state directories contain data. Set AMOS_STATE_DIR to the intended existing store."
            )
        return legacy if any(legacy.iterdir()) else branded
    if legacy.is_dir() and not branded.exists():
        try:
            branded.symlink_to(legacy.name, target_is_directory=True)
        except FileExistsError:
            pass
        except PermissionError:
            return legacy
    return branded.resolve() if branded.exists() else legacy
