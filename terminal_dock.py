"""Keep the wrapped prompt and status outside the scrolling output of a foreground turn."""
from bisect import bisect_right
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import asyncio
import os
import re
import sys
import termios
from threading import RLock
import tty

from prompt_toolkit.document import Document
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.processors import Processor, Transformation
from prompt_toolkit.layout.utils import explode_text_fragments
from terminal import user_block
from prompt_toolkit.layout import FormattedTextControl, HSplit, Window
from prompt_toolkit.layout.containers import FloatContainer, VerticalAlign
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.utils import get_cwidth


def printable(value):
    return "".join(c if c.isprintable() else " " for c in str(value))


def fit(text, width, *, tail=False):
    size = 0
    chars = []
    for char in reversed(text) if tail else text:
        size += get_cwidth(char)
        if size > width:
            break
        chars.append(char)
    return "".join(reversed(chars) if tail else chars)


PROMPT = "› "


def wrap_starts(text, width):
    """Source indices of display rows. Whitespace is part of the editable text."""
    width = max(1, width)
    starts = [0]
    column = 0
    for token in re.finditer(r"\s+|\S+", text):
        word = token.group()
        if column and not word.isspace() and column + get_cwidth(word) > width:
            starts.append(token.start())
            column = 0
        for index, char in enumerate(word, token.start()):
            cells = get_cwidth(char)
            if column and column + cells > width:
                starts.append(index)
                column = 0
            column += cells
    return starts


class WordWrap(Processor):
    """Pad partial rows for the toolkit's cell wrapper, keeping cursor mappings."""

    def apply_transformation(self, ti):
        text = "".join(fragment[1] for fragment in ti.fragments)
        width = max(1, ti.width - len(PROMPT))
        starts = wrap_starts(text, width)
        if len(starts) == 1:
            return Transformation(ti.fragments)
        padding = {end: max(0, width - get_cwidth(text[start:end]))
                   for start, end in zip(starts, starts[1:])}
        fragments = []
        positions = []
        for i, fragment in enumerate(explode_text_fragments(ti.fragments)):
            if spaces := padding.get(i, 0):
                fragments.extend([("", " ")] * spaces)
            positions.append(len(fragments))
            fragments.append(fragment)
        positions.append(len(fragments))
        return Transformation(fragments, lambda i: positions[min(i, len(positions) - 1)],
                              lambda i: bisect_right(positions, i) - 1)


def footer(model, directory, columns):
    model, directory = printable(model), printable(directory)
    available = max(0, columns - 3)
    if get_cwidth(model) + get_cwidth(directory) > available:
        model_width = min(get_cwidth(model), max(available // 2, available - get_cwidth(directory)))
        if get_cwidth(model) > model_width:
            model = fit(model, model_width - 1) + "…"
        path_width = available - get_cwidth(model)
        if get_cwidth(directory) > path_width:
            directory = "…" + fit(directory, path_width - 1, tail=True)
    return fit(f"{model} · {directory}", columns)


class BottomOutput(Vt100_Output):
    def get_rows_below_cursor_position(self):
        # PromptSession asks for its origin on startup and again after a resize.
        rows = self.get_size().rows
        self.cursor_goto(max(1, rows - 1), 1)
        return min(2, rows)


class DockedReader:
    def __init__(self, session):
        self.session = session
        self.draft = Document()
        self.save_draft = lambda doc: None
        self.notice = lambda: ""
        self.new_worker_notices = lambda: []
        self.resume_ready = lambda: False
        self.model = self.directory = ""
        # Keep the existing editor and key bindings. Its picker opens above it.
        for container in session.layout.walk():
            if isinstance(container, FloatContainer):
                container.floats = [item for item in container.floats if not item.ycursor]
        session.layout.container = HSplit([
            CompletionsMenu(max_height=8),
            session.layout.container,
            Window(FormattedTextControl(self.status), height=1, wrap_lines=False),
        ], align=VerticalAlign.BOTTOM)

    def status(self):
        columns = self.session.output.get_size().columns
        return fit(printable(self.notice()), columns) or footer(self.model, self.directory, columns)

    def __call__(self, message, model, directory):
        self.model, self.directory = model, directory
        # Make room if the last command filled the terminal.
        self.session.output.write_raw("\r\n")
        buffer = self.session.default_buffer

        def changed(sender):
            self.save_draft(sender.document)

        buffer.on_text_changed += changed
        automatic = False
        async def wake_on_worker():
            nonlocal automatic
            while True:
                await asyncio.sleep(2)
                app = self.session.app
                if not app.is_done:
                    for message in self.new_worker_notices():
                        await run_in_terminal(lambda text=message: print(text + "\n", flush=True))
                if not app.is_done and not buffer.text and self.resume_ready():
                    automatic = True
                    app.exit(result="/continue")
                    return

        try:
            # The synchronous Playwright driver can own this thread's asyncio loop.
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                threaded = False
            else:
                threaded = True
            line = self.session.prompt(PROMPT, default=self.draft, in_thread=threaded,
                                       pre_run=lambda: self.session.app.create_background_task(wake_on_worker()))
        except KeyboardInterrupt:
            self.save_draft(Document())
            raise
        finally:
            buffer.on_text_changed -= changed
            self.draft = Document()
        self.save_draft(self.draft)
        if automatic:
            print("Coding job returned. Resuming the saved task.")
        elif line:
            print(user_block("\n".join(printable(part) for part in line.split("\n"))))
        return line

    @contextmanager
    def working(self, model, directory):
        dock = TurnDock(self.session.input, model, directory, self.draft, self.save_draft, self.notice,
                        self.new_worker_notices)
        try:
            with dock.running():
                yield dock
        finally:
            self.draft = dock.document


class TranscriptStream:
    def __init__(self, dock, stream):
        self.dock = dock
        self.stream = stream

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, text):
        if text:
            self.dock.write(self.stream, text)
        return len(text)


class TurnDock:
    def __init__(self, keyboard, model, directory, draft, save_draft=lambda doc: None, notice=lambda: "",
                 new_worker_notices=lambda: []):
        self.save_draft = save_draft
        self.notice = notice
        self.new_worker_notices = new_worker_notices
        self.last_notice = ""
        self.keyboard = keyboard
        self.model = model
        self.directory = directory
        self.document = draft
        self.screen = sys.stdout
        self.size = None
        self.editor_top = 1
        self.lock = RLock()
        self.active = False

    def emit(self, text):
        self.screen.write(text)
        self.screen.flush()

    def resize(self):
        size = os.get_terminal_size(self.screen.fileno())
        with self.lock:
            notice = self.notice()
            if size == self.size:
                for message in self.new_worker_notices():
                    self.emit("\0338\n" + message + "\n\0337" + self.cursor)
                if notice != self.last_notice:
                    self.last_notice = notice
                    self.draw()
                return
            self.last_notice = notice
            if self.size:
                self.emit(f"\033[{min(self.editor_top, size.lines)};1H\033[J")
            self.size = size
            self.editor_top = max(1, size.lines - 1)
            # DECSTBM limits all transcript scrolling to the rows above the editor.
            bottom = max(1, size.lines - 2)
            self.emit(f"\033[1;{bottom}r\033[{bottom};1H\0337")
            self.draw()

    def draw(self):
        rows, columns = self.size.lines, self.size.columns
        doc = self.document
        text = printable(doc.text)
        prefix = fit(PROMPT, max(0, columns - 1))
        width = max(1, columns - get_cwidth(prefix))
        starts = wrap_starts(text, width)
        if get_cwidth(text[starts[-1]:]) >= width:
            starts.append(len(text))
        row = bisect_right(starts, doc.cursor_position) - 1
        count = min(len(starts), max(1, rows - 2))
        first = max(0, row - count + 1)
        top = max(1, rows - count)
        if top != self.editor_top:
            # Shift the transcript up as the input grows, keeping the saved
            # output cursor at the same column even halfway through a reply.
            extra = self.editor_top - top
            self.emit("\0338")
            if extra > 0:
                self.emit(f"\033[{extra}S\033[{extra}A")
            self.emit(f"\0337\033[{min(top, self.editor_top)};1H\033[J"
                      f"\033[1;{max(1, top - 1)}r")
            self.editor_top = top
        for i in range(first, first + count):
            end = starts[i + 1] if i + 1 < len(starts) else len(text)
            leader = prefix if i == 0 else " " * len(prefix)
            self.emit(f"\033[{top + i - first};1H\033[2K{leader}{text[starts[i]:end]}")
        column = min(columns, get_cwidth(prefix + text[starts[row]:doc.cursor_position]) + 1)
        self.cursor = f"\033[{top + row - first};{column}H"
        self.emit(f"\033[{rows};1H\033[2K{fit(printable(self.last_notice), columns) or footer(self.model, self.directory, columns)}"
                  f"{self.cursor}\033[?25h")

    def write(self, stream, text):
        with self.lock:
            if not self.active:
                stream.write(text)
                return
            self.resize()
            # The saved cursor belongs to the transcript, including mid-line
            # streaming, spinner frames and multi-line thinking previews.
            stream.write("\0338" + text + "\0337" + self.cursor)
            stream.flush()

    def start(self):
        with self.lock:
            self.attributes = termios.tcgetattr(self.keyboard.fileno())
            tty.setcbreak(self.keyboard.fileno(), termios.TCSANOW)
            self.active = True
            self.size = None
            try:
                self.emit("\r\n\n\033[?2004h")
                self.resize()
            except BaseException:
                self.stop()
                raise

    def stop(self):
        with self.lock:
            try:
                if self.size:
                    self.emit(f"\033[{self.editor_top};1H\033[J\033[r\0338")
                self.emit("\033[?2004l")
            finally:
                self.active = False
                termios.tcsetattr(self.keyboard.fileno(), termios.TCSANOW, self.attributes)

    @contextmanager
    def running(self):
        self.start()
        try:
            stderr = sys.stderr
            if stderr.isatty() and os.path.samestat(os.fstat(stderr.fileno()), os.fstat(self.screen.fileno())):
                stderr = TranscriptStream(self, stderr)
            with redirect_stdout(TranscriptStream(self, self.screen)), redirect_stderr(stderr):
                yield self
        finally:
            self.stop()

    @contextmanager
    def paused(self):
        self.stop()
        try:
            yield
        finally:
            self.start()

    def read_lines(self):
        lines = []
        with self.lock:
            self.resize()
            original = self.document
            for press in self.keyboard.read_keys():
                key = press.key
                doc = self.document
                left, right = doc.text_before_cursor, doc.text_after_cursor
                if key == Keys.ControlC:
                    # Raw terminals can deliver Ctrl+C as a key instead of SIGINT.
                    raise KeyboardInterrupt
                if key in (Keys.Enter, Keys.ControlJ):
                    lines.append(doc.text)
                    if doc.text:
                        self.write(self.screen, "\n" + user_block(printable(doc.text), self.screen) + "\n")
                    left, right = "", ""
                elif key == Keys.Backspace:
                    left = left[:-1]
                elif key in (Keys.Delete, Keys.ControlD):
                    right = right[1:]
                elif key in (Keys.Left, Keys.ControlB):
                    left, right = left[:-1], left[-1:] + right
                elif key in (Keys.Right, Keys.ControlF):
                    left, right = left + right[:1], right[1:]
                elif key in (Keys.Home, Keys.ControlA):
                    left, right = "", doc.text
                elif key in (Keys.End, Keys.ControlE):
                    left, right = doc.text, ""
                elif key == Keys.ControlU:
                    left = ""
                elif key == Keys.ControlK:
                    right = ""
                elif key == Keys.ControlW:
                    left = left.rstrip()
                    start = Document(left).find_start_of_previous_word()
                    left = left[:start] if start else ""
                elif key == Keys.BracketedPaste or not isinstance(key, Keys):
                    left += printable(press.data)
                self.document = Document(left + right, len(left))
            if self.document != original:
                self.save_draft(self.document)
            self.draw()
        return lines
