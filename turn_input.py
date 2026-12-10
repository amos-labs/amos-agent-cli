"""Live controls for foreground CLI turns on a POSIX terminal."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import os
import select
import signal
import sys
import termios


_current = ContextVar("turn_input", default=None)


class SteeringRequested(Exception):
    """Discard the old plan at a tool boundary and apply pending user input."""


class ConversationInput(SteeringRequested):
    """A new operator message is waiting for an independent conversation turn."""


class TurnStopped(KeyboardInterrupt):
    """Explicit /stop uses the same cleanup paths as Ctrl+C."""


class TurnInput:
    def __init__(self, stream, job_command=None, dock=None, history_command=None, queue_command=None, conversation=False):
        self.history_command = history_command
        self.queue_command = queue_command
        self.dock = dock
        self.job_command = job_command
        self.fd = stream.fileno()
        self.encoding = stream.encoding or "utf-8"
        self.inputs = []
        self.conversation = conversation
        self.eof = False

    def read_lines(self):
        while not self.eof and select.select([self.fd], [], [], 0)[0]:
            if self.dock:
                yield from self.dock.read_lines()
                self.eof = self.dock.keyboard.closed
            else:
                data = os.read(self.fd, 65536)
                self.eof = not data
                yield from data.decode(self.encoding, errors="replace").splitlines()

    def check(self, *, can_steer=True):
        if self.dock:
            if not self.dock.active:
                return
            self.dock.resize()
        for text in self.read_lines():
            line = text.strip()
            if self.job_command and line.startswith(("/jobs steer ", "/jobs cancel ", "/jobs answer ")):
                try:
                    self.job_command(line[6:])
                except (OSError, ValueError) as error:
                    print(str(error), file=sys.stderr)
                continue
            command, _, value = line.partition(" ")
            if command == "/queue":
                if self.queue_command:
                    try:
                        self.queue_command(value.strip())
                    except (OSError, ValueError) as error:
                        print(str(error), file=sys.stderr)
                else:
                    print("Use /queue at the conversation prompt.", file=sys.stderr)
                continue
            if command == "/history" and self.history_command:
                try:
                    self.history_command(value.strip())
                except ValueError as error:
                    print(error, file=sys.stderr)
                continue
            if line == "/continue":
                print("This turn is already running.", file=sys.stderr)
                continue
            if line == "/stop":
                raise TurnStopped
            if line == "/steer":
                continue
            explicit = line.startswith("/steer ")
            if explicit:
                line = line[7:].strip()
            if line:
                self.inputs.append((self.conversation and not explicit, line))
        if self.inputs and can_steer:
            if self.inputs[0][0]:
                raise ConversationInput
            raise SteeringRequested

    def take_updates(self):
        messages = []
        if self.inputs:
            kind = self.inputs[0][0]
            while self.inputs and self.inputs[0][0] == kind:
                messages.append(self.inputs.pop(0)[1])
        return messages


@contextmanager
def foreground(enabled, stream=None, *, job_command=None, dock=None, history_command=None, queue_command=None, conversation=False):
    stream = sys.stdin if stream is None else stream
    # The dock reads individual keys and restores the terminal mode it inherits.
    # Only the plain line reader relies on the terminal to buffer whole lines.
    active = enabled and stream.isatty() and _current.get() is None and (
        dock is not None or termios.tcgetattr(stream.fileno())[3] & termios.ICANON
    )
    with (dock if active and dock else nullcontext()) as editor:
        controls = TurnInput(stream, job_command, editor, history_command, queue_command, conversation) if active else None
        with bind(controls):
            yield controls


def confirm(message):
    controls = _current.get()
    pause = controls.dock.paused() if controls and controls.dock else nullcontext()
    with bind(None), pause:
        return input(message)


@contextmanager
def bind(controls):
    token = _current.set(controls)
    try:
        yield controls
    finally:
        _current.reset(token)


def take_updates():
    return _current.get().take_updates()


def boundary():
    if controls := _current.get():
        controls.check()


@contextmanager
def interruptible_wait(*, can_steer):
    """Wake a blocked model read or subprocess wait without a competing stdin reader."""
    controls = _current.get()
    if controls is None:
        yield
        return
    controls.check(can_steer=can_steer)
    # Leave an application's existing timeout alone. Boundary checks still run.
    if signal.getitimer(signal.ITIMER_REAL) != (0, 0):
        yield
    else:
        def poll(signum, frame):
            controls.check(can_steer=can_steer)

        previous = signal.signal(signal.SIGALRM, poll)
        try:
            signal.setitimer(signal.ITIMER_REAL, .12, .12)
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
    controls.check(can_steer=can_steer)
