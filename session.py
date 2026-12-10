"""Private, atomically saved interactive sessions."""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import tempfile
from uuid import uuid4


from state_paths import state_directory


def write_private_json(path, data, *, newline=False):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as file:
            temporary = Path(file.name)
            json.dump(data, file, ensure_ascii=False)
            if newline:
                file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


from conversation_index import ConversationIndex
from conversation_history import load_history, pending_index, recent_history


class Notes:
    def __init__(self, path):
        self.path = path

    @classmethod
    def for_repo(cls, root):
        key = hashlib.sha256(os.fsencode(root)).hexdigest()
        return cls(state_directory() / "memory" / (key + ".json"))

    @classmethod
    def for_user(cls):
        return cls(state_directory() / "preferences.json")

    def read(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []

    def edit(self, *, note=None, forget=None):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = self.path.with_suffix(".lock")
        with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            notes = self.read()
            if note is not None:
                if not 1 <= len(note) <= 500:
                    raise ValueError("Memory notes must be 1–500 characters.")
                if len(notes) >= 50:
                    raise ValueError("This list has fifty notes. Remove a note before adding another.")
                notes.append(note)
            elif forget is not None and 1 <= forget <= len(notes):
                del notes[forget - 1]
            else:
                raise ValueError("That note number is not in the list.")
            write_private_json(self.path, notes)


class SessionInUse(ValueError):
    pass


class Session:
    def __init__(self, path, *, load=True):
        self.path = path
        self.mode = "omarchy" if path.stem == "omarchy" else "coding"
        self.last_agent = None
        self.projects = {}
        self.workspaces = {}
        self.checkpoints = {}
        self.waiting_turns = []
        self.agent_models = {}
        self.base_model = None
        self.thinking_effort = None
        self.verification_level = None
        self.thinking_preview = True
        self.custom_agents = {}
        self.agent_settings = {}
        self.agent_memories = {}
        self.agent_proposals = {}
        self.volatile = False
        self.continuity = None
        self.history = []
        self.queued_prompts = {}
        self.next_prompt_id = 1
        self.coach = None
        self.planner = None
        self.plan = None
        self.mcp_enabled = []
        self.mcp_disabled = []
        self.mcp_allow = {}
        if load and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != 1:
                raise ValueError(f"Unsupported session format in {path}.")
            self.projects = data.get("projects", {})
            self.workspaces = data.get("workspaces", {self.mode: data["repo"]})
            self.continuity = data.get("continuity")
            self.history = load_history(data["history"])
            self.queued_prompts = data.get("queued_prompts", {})
            self.next_prompt_id = data.get("next_prompt_id", 1)
            self.last_agent = data.get("last_agent")
            self.checkpoints = data.get("checkpoints", {self.mode: data["pending"]})
            self.waiting_turns = data.get("waiting_turns", [])
            for pending in self.checkpoints.values():
                if pending and not pending.get("turn_id"):
                    index = pending_index(self.history, pending)
                    pending["turn_id"] = uuid4().hex
                    if index is not None:
                        self.history[index + 1]["turn_id"] = pending["turn_id"]
            self.agent_models = data.get("agent_models", {})
            self.base_model = data.get("base_model")
            self.thinking_effort = data.get("thinking_effort")
            self.verification_level = data.get("verification_level")
            self.thinking_preview = data.get("thinking_preview", True)
            self.custom_agents = data.get("custom_agents", {})
            self.agent_settings = data.get("agent_settings", {})
            self.agent_memories = data.get("agent_memories", {})
            self.agent_proposals = data.get("agent_proposals", {})
            self.coach = data.get("coach")
            self.planner = data.get("planner")
            self.plan = data.get("plan")
            self.mcp_enabled = data.get("mcp_enabled", [])
            self.mcp_disabled = data.get("mcp_disabled", [])
            self.mcp_allow = data.get("mcp_allow", {})

    @property
    def repo(self):
        return self.workspaces.get(self.mode)

    @repo.setter
    def repo(self, value):
        self.workspaces[self.mode] = value

    @property
    def pending(self):
        return self.checkpoints.get(self.mode)

    @pending.setter
    def pending(self, value):
        self.checkpoints[self.mode] = value

    @classmethod
    @contextmanager
    def lock(cls, name):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
            raise ValueError("Session name must be 1–64 letters, digits, dots, dashes or underscores.")
        directory = state_directory() / "sessions"
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        lock = directory / (name + ".lock")
        with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SessionInUse(f"Session {name!r} is already open. Use --session NAME for another session.") from None
            yield directory / (name + ".json")

    @classmethod
    @contextmanager
    def open(cls, name):
        with cls.lock(name) as path:
            if (path.parent / "archive" / path.name).exists():
                raise ValueError(f"Conversation {name!r} is archived. Use /restore {name}.")
            yield cls(path)

    def save(self, *, index_history=False):
        if self.volatile:
            return
        # The queue belongs to this chat. Worker snapshots contain only assigned work.
        # Live terminal input polls with SIGALRM and can itself enqueue and save.
        # Finish this replacement before accepting another write to the same session.
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        try:
            state = self.snapshot()
            if self.continuity:
                if index_history:
                    from conversation_events import capture
                    capture(self)
                state.update(continuity=self.continuity, history=[])
            write_private_json(self.path, {**state, "queued_prompts": self.queued_prompts,
                                           "next_prompt_id": self.next_prompt_id,
                                           "waiting_turns": self.waiting_turns})
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        if index_history and self.path.parent == state_directory() / "sessions":
            ConversationIndex(state_directory()).saved(self.path.stem)

    def load_draft(self):
        if not self.volatile:
            try:
                draft = json.loads(self.path.with_suffix(".draft").read_text())
                if isinstance(draft["text"], str) and type(draft["cursor"]) is int:
                    return draft["text"], max(0, min(len(draft["text"]), draft["cursor"]))
            except (FileNotFoundError, ValueError, TypeError, KeyError):
                pass
        return "", 0

    def save_draft(self, text, cursor):
        if self.volatile:
            return
        path = self.path.with_suffix(".draft")
        if text:
            write_private_json(path, {"text": text, "cursor": cursor})
        else:
            path.unlink(missing_ok=True)

    def snapshot(self):
        return {
            "version": 1, "repo": self.repo, "history": self.history, "last_agent": self.mode,
            "pending": self.pending, "mcp_enabled": self.mcp_enabled, "mcp_allow": self.mcp_allow,
            "planner": self.planner, "plan": self.plan, "coach": self.coach,
            "mcp_disabled": self.mcp_disabled,
            "projects": self.projects, "workspaces": self.workspaces, "checkpoints": self.checkpoints,
            "agent_models": self.agent_models,
            "verification_level": self.verification_level,
            "thinking_effort": self.thinking_effort, "thinking_preview": self.thinking_preview,
            "base_model": self.base_model, "custom_agents": self.custom_agents,
            "agent_settings": self.agent_settings, "agent_memories": self.agent_memories,
            "agent_proposals": self.agent_proposals,
        }

    def in_memory(self):
        session = deepcopy(self)
        session.volatile = True
        session.continuity = None
        session.queued_prompts = {}
        session.next_prompt_id = 1
        return session

    def enqueue_prompt(self, text):
        number = str(self.next_prompt_id)
        self.queued_prompts[number] = text
        self.next_prompt_id += 1
        try:
            self.save()
        except OSError:
            del self.queued_prompts[number]
            self.next_prompt_id -= 1
            raise
        return number

    def take_prompt(self, number, *, repo=None):
        # Selecting work and creating its resumable checkpoint are one atomic JSON write.
        remaining = self.queued_prompts.copy()
        text = remaining.pop(number)
        original = self.queued_prompts
        self.queued_prompts = remaining
        previous = self.pending
        try:
            if repo is None:
                self.save()
            else:
                self.start(repo, text)
        except OSError:
            self.queued_prompts = original
            self.pending = previous
            raise
        return text

    def start(self, repo, task, *, plan=None, planned=False, conversation=False):
        previous = self.pending
        park = self.mode == "orchestrator" and previous and (conversation or previous.get("wait_jobs") or previous.get("worker_results"))
        if park:
            self.waiting_turns.append(previous)
        self.pending = {"turn_id": uuid4().hex, "repo": str(repo), "task": task, "evidence": [], "inflight": None}
        if conversation:
            self.pending["conversation"] = True
        if planned:
            self.pending["plan_required"] = True
        if plan is not None:
            self.pending["plan"] = plan
        try:
            self.save()
        except OSError:
            self.pending = previous
            if park:
                self.waiting_turns.pop()
            raise

    def checkpoint(self, evidence, inflight=None):
        self.pending["evidence"] = [entry[:1000] for entry in evidence[-10:]]
        self.pending["inflight"] = inflight
        self.save()


class Conversations:
    """Keep the current session locked until its replacement is ready."""

    def __init__(self):
        self.directory = state_directory() / "sessions"
        self.archive = self.directory / "archive"
        self.selection = state_directory() / "current-conversation.json"
        self.guard = ExitStack()
        self.current = None

    def names(self, archived=False):
        folder = self.archive if archived else self.directory
        return sorted(path.stem for path in folder.glob("*.json") if path.is_file())

    def last(self):
        try:
            name = json.loads(self.selection.read_text())
        except FileNotFoundError:
            name = None
        active = self.names()
        if name in active:
            return name
        if "default" in self.names(archived=True):
            return active[0] if active else self.fresh_name()
        return "default"

    @staticmethod
    def fresh_name():
        return "chat-" + uuid4().hex[:10]

    def choose_at_start(self, name):
        path = self.directory / (name + ".json")
        if not path.is_file():
            candidates = (self.directory / (saved + ".json") for saved in self.names()
                          if saved not in {"mail", "omarchy"} and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", saved))
            path = max(candidates, key=lambda item: item.stat().st_mtime_ns, default=None)
            if path is None:
                return name
            name = path.stem
        while True:
            choice = input(f"Continue conversation {name} [Enter] or start a new one [n]? ").strip().lower()
            if choice in {"", "c", "continue"}:
                return name
            if choice in {"n", "new"}:
                source = Session(path)
                source.mode = "orchestrator"
                target = self.enter(self.fresh_name(), create=True, remember=True, template=source)
                self.guard.close()
                return target.path.stem
            print("Press Enter to continue or type n for a new conversation.")

    def enter(self, name, *, create=False, existing=False, remember=False, archive_current=False, template=None):
        with ExitStack() as next_guard:
            try:
                target = next_guard.enter_context(Session.open(name))
            except SessionInUse:
                if create:
                    raise
                source = Session(self.directory / (name + ".json"))
                if not source.continuity:
                    raise
                # Each open window owns its drafts and checkpoints. Both read the same event feed.
                target = next_guard.enter_context(Session.open("window-" + uuid4().hex))
                for field in ("continuity", "repo", "workspaces", "mode", "last_agent", "agent_models", "base_model",
                              "custom_agents", "agent_settings", "planner", "thinking_effort", "verification_level"):
                    setattr(target, field, deepcopy(getattr(source, field)))
                target.save()
            if create and target.path.exists():
                raise ValueError(f"Conversation {name!r} already exists. Use /switch {name}.")
            if existing and not target.path.exists():
                raise ValueError(f"No active conversation named {name!r}. Use /chats.")
            if create:
                source = template or self.current
                target.mode = source.mode
                target.last_agent = source.mode
                target.repo = source.repo
                for field in ("custom_agents", "agent_settings", "agent_models", "base_model", "planner",
                              "thinking_effort", "thinking_preview", "verification_level"):
                    setattr(target, field, deepcopy(getattr(source, field)))
                target.save()
            if remember:
                write_private_json(self.selection, name)
            if archive_current:
                self.move(self.current.path, archive=True)
            self.guard.close()
            self.guard = next_guard.pop_all()
            self.current = target
            return target

    def move(self, path, *, archive):
        self.archive.mkdir(exist_ok=True, mode=0o700)
        stored = self.archive / path.name
        source, dest = (path, stored) if archive else (stored, path)
        if not source.is_file() or dest.exists():
            raise ValueError(f"Cannot {'archive' if archive else 'restore'} {path.stem!r}. Check /chats and /archived.")
        source.rename(dest)
        ConversationIndex(state_directory()).saved(path.stem)

    def command(self, action, name):
        current = self.current.path.stem
        if action in {"/chats", "/archived"}:
            names = self.names(archived=action == "/archived")
            print("\n".join(("* " if n == current else "  ") + n for n in names) or "No conversations.")
        elif action == "/restore" or (action == "/archive" and name and name != current):
            with Session.lock(name) as path:
                self.move(path, archive=action == "/archive")
            print(f"{'Restored' if action == '/restore' else 'Archived'} {name}.")
        elif action == "/new":
            return self.enter(name or self.fresh_name(), create=True, remember=True)
        elif action == "/archive":
            others = [n for n in self.names() if n != current]
            target = self.enter(others[0] if others else self.fresh_name(), create=not others,
                                existing=bool(others), remember=True, archive_current=True)
            print(f"Archived {current}.")
            return target
        else:
            if action in {"/next", "/prev"}:
                names = self.names()
                step = 1 if action == "/next" else -1
                name = names[(names.index(current) + step) % len(names)]
            if name == current:
                print(f"Already in {current}.")
            else:
                return self.enter(name, existing=True, remember=True)
