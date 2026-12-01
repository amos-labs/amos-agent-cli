"""Interactive command picker, with plain input for pipes and minimal installs."""
import os
import re
import sys
from shutil import get_terminal_size
from coding_verification import LEVELS as VERIFICATION_LEVELS
from services import EFFORT_LEVELS

try:
    from wcwidth import wcswidth
except ImportError:
    from unicodedata import combining, east_asian_width

    def wcswidth(text):
        return sum(0 if combining(c) else 2 if east_asian_width(c) in {"W", "F"} else 1 for c in text)


MODEL_COMMANDS = {"/model", "/planner"}
PICKER_COMMANDS = MODEL_COMMANDS | {"/agent", "/jobs", "/switch", "/restore"}
THINKING_CHOICES = {"/thinking": EFFORT_LEVELS, "/thinking-preview": ("on", "off"),
                    "/verification": VERIFICATION_LEVELS}

COLORS = {
    "agent": "1;36",
    "user": "1;33",
    "model": "35",
    "tool": "36",
    "thinking": "2",
    "delegate": "1;35",
    "success": "32",
    "warning": "1;33",
    "error": "1;31",
    "heading": "1;36",
    "code": "36",
    "bold": "1",
}


def color_enabled(stream):
    return stream.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"


def paint(text, role, stream=None):
    stream = sys.stdout if stream is None else stream
    return f"\033[{COLORS[role]}m{text}\033[0m" if color_enabled(stream) else text


def status(text, role, *, stream=None):
    stream = sys.stdout if stream is None else stream
    print(paint(text, role, stream), file=stream)


def agent_prompt(agent, provider, workspace, conversation="default"):
    label = {"orchestrator": "AMOS", "amos": "amos-labs"}.get(agent, agent)
    prefix = paint(label + ":", "agent") if agent != "coding" else ""
    return f"[{conversation}] {prefix}{paint(provider, 'model')}:{paint(workspace, 'agent')}> "


def message_heading(label, user=False, stream=None):
    return paint(("› " if user else "◆ ") + label, "user" if user else "agent", stream)


def terminal_columns(stream):
    try:
        width = os.get_terminal_size(stream.fileno()).columns
    except (OSError, ValueError, AttributeError):
        width = 0
    return width or get_terminal_size().columns


class WordLines:
    """Keep the last streamed word until its display width is known."""

    def __init__(self):
        self.column = 0
        self.word = ""
        self.space = ""

    def render(self, text, width, *, final=False):
        output = []
        parts = re.split(r"(\n|[^\S\n]+)", self.word + text)
        self.word = "" if final else parts.pop()
        for part in parts:
            if part == "\n":
                output.extend((self.space, part))
                self.column = 0
                self.space = ""
            elif part.isspace():
                self.space += part
            elif part:
                cells = max(0, wcswidth(re.sub(r"\033\[[0-9;]*m", "", part)))
                gap = len((" " * self.column + self.space).expandtabs()) - self.column
                if self.column and self.column + gap + cells > width:
                    output.append("\n")
                    self.column = 0
                else:
                    output.append(self.space)
                    self.column += gap
                self.space = ""
                output.append(part)
                self.column += cells
                if self.column > width:
                    self.column = (self.column - 1) % width + 1
        if final:
            output.append(self.space)
            self.space = ""
        return "".join(output)


def wrap_display(text, stream=None, *, margin=0):
    stream = sys.stdout if stream is None else stream
    if stream.isatty():
        return WordLines().render(text, max(1, terminal_columns(stream) - margin), final=True)
    return text


def user_block(text, stream=None):
    text = wrap_display(text, stream, margin=2)
    return message_heading("You", user=True, stream=stream) + "\n│ " + text.replace("\n", "\n│ ")


def answer_heading(label):
    if sys.stdout.isatty():
        print("\n" + message_heading(label), flush=True)


class MarkdownOutput:
    """Style complete terminal lines, including markup split across model chunks."""

    def __init__(self, stream):
        self.stream = stream
        self.enabled = color_enabled(stream)
        self.words = WordLines() if stream.isatty() else None
        self.pending = ""
        self.fence = None

    def line(self, text):
        fence = re.fullmatch(r" {0,3}(`{3,}|~{3,})(.*)", text)
        if self.fence:
            if fence and fence[1].startswith(self.fence) and not fence[2].strip():
                self.fence = None
                return ""
            return paint(text, "code", self.stream)
        if fence:
            self.fence = fence[1]
            return paint(fence[2].strip() or "Code", "thinking", self.stream)
        if heading := re.fullmatch(r" {0,3}#{1,6}\s+(.+)", text):
            return paint(heading[1], "heading", self.stream)
        if re.fullmatch(r"\s*(?:-{3,}|\*{3,}|_{3,})\s*", text):
            return paint(text, "thinking", self.stream)
        return re.sub(
            r"`([^`\n]+)`|\*\*(.+?)\*\*",
            lambda match: paint(match[1] or match[2], "code" if match[1] else "bold", self.stream),
            text,
        )

    def write(self, text):
        if self.words is None:
            print(text, end="", file=self.stream, flush=True)
            return
        width = terminal_columns(self.stream)
        if not self.enabled:
            print(self.words.render(text, width), end="", file=self.stream, flush=True)
            return
        *lines, self.pending = (self.pending + text).split("\n")
        if lines:
            rendered = "\n".join(map(self.line, lines)) + "\n"
            print(self.words.render(rendered, width), end="", file=self.stream, flush=True)

    def finish(self):
        if self.words is not None:
            tail = self.line(self.pending) if self.pending else ""
            print(self.words.render(tail, terminal_columns(self.stream), final=True), end="", file=self.stream, flush=True)
            self.pending = ""


def model_choices(profiles):
    for provider, profile in profiles.items():
        for choice in profile.get("models", []):
            yield provider, choice["id"], choice["label"]
        if profile.get("model") and not profile.get("models"):
            yield provider, profile["model"], profile.get("label", provider)


def prompt_reader(help_text, models=lambda: (), agents=lambda: (), jobs=lambda: (), conversations=lambda archived=False: ()):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return lambda message, model, directory: input(message)
    try:
        from prompt_toolkit import PromptSession
        from terminal_dock import BottomOutput, DockedReader, WordWrap
        from prompt_toolkit.application import get_app
        from prompt_toolkit.completion import Completer, Completion
        from prompt_toolkit.filters import Condition, has_completions
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.output import ColorDepth
        from prompt_toolkit.styles import Style
    except ImportError:
        return lambda message, model, directory: input(message)

    commands = []
    for line in help_text.splitlines():
        if line.lstrip().startswith("/"):
            usage, *detail = re.split(r"\s{2,}", line.strip(), maxsplit=1)
            command, _, arguments = usage.partition(" ")
            commands.append((command, bool(arguments), detail[0] if detail else ""))

    class SlashCompleter(Completer):
        def get_completions(self, document, complete_event):
            prefix = document.text_before_cursor
            if document.text_after_cursor:
                return
            command, separator, query = prefix.partition(" ")
            if separator and command in THINKING_CHOICES:
                for value in THINKING_CHOICES[command]:
                    if value.startswith(query.casefold()):
                        yield Completion(value, start_position=-len(query))
                return
            if command in {"/switch", "/restore", "/archive"} and separator:
                for name in conversations(archived=command == "/restore"):
                    if query.casefold() in name.casefold():
                        yield Completion(f"{command} {name}", start_position=-len(prefix), display=name)
                return
            if command == "/jobs" and separator:
                if not query:
                    yield Completion("/jobs", start_position=-len(prefix), display="List jobs")
                action, space, term = query.partition(" ")
                target_actions = {"steer", "answer", "cancel", "wait", "resume", "diff", "edits", "replay", "export"}
                lead = action + " " if space and action in target_actions else ""
                for identifier, label in jobs():
                    if (term if lead else query).casefold() in f"{identifier} {label}".casefold():
                        yield Completion(f"/jobs {lead}{identifier}", start_position=-len(prefix),
                                         display=identifier, display_meta=label)
                return
            if command == "/agent" and separator:
                for name, label in agents():
                    if query.casefold() in f"{name} {label}".casefold():
                        yield Completion(f"/agent {name}", start_position=-len(prefix),
                                         display=label, display_meta=name)
                return
            if command in MODEL_COMMANDS and separator:
                terms = re.findall(r"[a-z0-9]+", query.casefold())
                for provider, identifier, label in models():
                    searchable = f"{provider} {identifier} {label}".casefold()
                    if all(term in searchable for term in terms):
                        yield Completion(
                            f"{command} {provider} {identifier}", start_position=-len(prefix),
                            display=label, display_meta=f"{provider} · {identifier}",
                        )
                return
            if not re.fullmatch(r"/[a-z-]*", prefix):
                return
            for command, takes_args, label in commands:
                if command.startswith(prefix):
                    yield Completion(command + (" " if takes_args else ""),
                                     start_position=-len(prefix), display=command, display_meta=label)

    keys = KeyBindings()

    @keys.add("/")
    def open_commands(event):
        buffer = event.current_buffer
        buffer.insert_text("/")
        if buffer.text == "/":
            buffer.start_completion(select_first=False)

    def open_picker(buffer):
        buffer.cancel_completion()
        if not buffer.text.endswith(" "):
            buffer.insert_text(" ")
        buffer.start_completion(select_first=False)

    @keys.add(" ", filter=Condition(lambda: get_app().current_buffer.text in PICKER_COMMANDS
                                   or get_app().current_buffer.text in THINKING_CHOICES))
    def open_picker_on_space(event):
        open_picker(event.current_buffer)

    @keys.add("enter", filter=has_completions)
    def select_command(event):
        buffer = event.current_buffer
        state = buffer.complete_state
        completion = state.current_completion
        if completion is not None:
            # Highlighting a row previews its replacement in the buffer.
            # The original text identifies which menu the row came from.
            command, separator, _ = state.original_document.text.partition(" ")
            choosing_option = bool(separator) and (command in PICKER_COMMANDS or command in THINKING_CHOICES)
            buffer.apply_completion(completion)
            if choosing_option:
                buffer.validate_and_handle()
            elif buffer.text.strip() in PICKER_COMMANDS:
                open_picker(buffer)
        else:
            buffer.cancel_completion()
            if buffer.text == "/":
                buffer.start_completion(select_first=True)
            else:
                buffer.validate_and_handle()

    @keys.add("enter", filter=Condition(
        lambda: get_app().current_buffer.text in PICKER_COMMANDS
        and (get_app().current_buffer.complete_state is None
             or get_app().current_buffer.complete_state.current_completion is None)
    ))
    def open_picker_on_enter(event):
        open_picker(event.current_buffer)

    colors = color_enabled(sys.stdout)
    # Use the TTY output explicitly so TERM=dumb does not disable key bindings
    # and completion in terminal hosts that support cursor movement.
    session = PromptSession(
        completer=SlashCompleter(), key_bindings=keys, reserve_space_for_menu=0,
        refresh_interval=2, erase_when_done=True, wrap_lines=True, prompt_continuation="  ",
        input_processors=[WordWrap()],
        output=BottomOutput.from_pty(sys.stdout, term=os.environ.get("TERM")),
        color_depth=None if colors else ColorDepth.DEPTH_1_BIT,
        style=Style.from_dict({
            "completion-menu.completion.current": "bg:#3a546e #ffffff" if colors else "reverse",
            "completion-menu.meta.completion.current": "bg:#3a546e #bbbbbb" if colors else "reverse",
        }),
    )
    return DockedReader(session)
