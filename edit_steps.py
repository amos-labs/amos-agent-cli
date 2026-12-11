"""Per-conversation history for exact-text edits, including uncommitted file content."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4

from session import state_directory, write_private_json


def digest(value):
    return hashlib.sha256(value).hexdigest() if value is not None else None


def write_change(path, before, after):
    """Serialize AMOS writers and check the preimage while holding the path lock."""
    locks = state_directory() / "edit-locks"
    locks.mkdir(parents=True, mode=0o700, exist_ok=True)
    key = digest(os.fsencode(path.resolve()))
    with open(locks / key, "ab", opener=private_open) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        install(path, before, after)


def install(path, before, after):
    """Install new bytes atomically and preserve an existing file's permissions."""
    if path.is_symlink() or (before is not None and
            (not path.is_file() or path.stat().st_size != len(before) or path.read_bytes() != before)):
        raise ValueError("The file has changed. Read it before editing or restoring.")
    if after is None:
        path.unlink()
        return
    if before is None:
        path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(".amos-edit-" + uuid4().hex)
    try:
        with temp.open("xb") as output:
            output.write(after)
            if before is not None:
                os.fchmod(output.fileno(), path.stat().st_mode & 0o7777)
            output.flush()
            os.fsync(output.fileno())
        if before is None:
            os.link(temp, path)
        else:
            if path.is_symlink() or path.read_bytes() != before:
                raise ValueError("The file changed during the edit.")
            temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


class EditSteps:
    def __init__(self, session_path):
        self.directory = session_path.parent / "edit-steps" / session_path.stem

    def apply(self, root, path, before, after, *, agent, turn):
        if before == after:
            return ""
        identifier = uuid4().hex[:12]
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        record = dict(id=identifier, created=time.time_ns(), root=str(root), path=str(path.relative_to(root)),
                      agent=agent, turn=turn, before=digest(before), after=digest(after), status="prepared")
        if before is not None:
            with open(self.directory / (identifier + ".before"), "xb", opener=private_open) as output:
                output.write(before)
                output.flush()
                os.fsync(output.fileno())
        meta = self.directory / (identifier + ".json")
        write_private_json(meta, record)
        try:
            write_change(path, before, after)
        except (ValueError, FileExistsError):
            record["status"] = "conflict"
            write_private_json(meta, record)
            raise
        record["status"] = "applied"
        write_private_json(meta, record)
        return identifier

    def entries(self):
        records = [json.loads(path.read_text()) for path in self.directory.glob("*.json")]
        return sorted(records, key=lambda step: step["created"], reverse=True)

    def restore(self, identifier, scopes, *, applied_patch=False):
        if not re.fullmatch(r"[0-9a-f]{12}", identifier):
            raise ValueError("Choose an edit ID from /edits.")
        meta = self.directory / (identifier + ".json")
        if not meta.is_file():
            raise ValueError("Unknown edit ID.")
        record = json.loads(meta.read_text())
        if record["status"] == "conflict":
            raise ValueError("This edit conflicted with another change and was never applied.")
        if record["status"] == "restored" and not applied_patch:
            return "Already restored."
        scope = scopes.get(Path(record["root"]))
        if not scope:
            raise ValueError("Reattach the recorded checkout before restoring this edit.")
        path = scope.path(record["path"])
        if path.is_file() and path.stat().st_size > 33 * 1024 * 1024:
            raise ValueError("The file changed after this edit.")
        current = path.read_bytes() if path.exists() else None
        fingerprint = digest(current)
        if fingerprint != record["before"]:
            if fingerprint != record["after"]:
                raise ValueError("The file changed after this edit. Restore newer edits first or review the diff.")
            original = None
            if record["before"] is not None:
                original = (self.directory / (identifier + ".before")).read_bytes()
                if digest(original) != record["before"]:
                    raise ValueError("The saved edit snapshot is damaged.")
            write_change(path, current, original)
        if not applied_patch:
            record["status"] = "restored"
            write_private_json(meta, record)
        return f"Restored {path}."


def private_open(path, flags):
    return os.open(path, flags, 0o600)
