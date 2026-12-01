"""Own the Wayland compositor and session buses used for agent-launched apps."""
from contextlib import ExitStack
from functools import wraps
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time


def display_environment(settings):
    drop = {"DISPLAY", "SWAYSOCK", "I3SOCK", "WAYLAND_SOCKET", "WAYLAND_DISPLAY", "DBUS_STARTER_ADDRESS",
            "XDG_ACTIVATION_TOKEN", "DESKTOP_STARTUP_ID", "AT_SPI_BUS_ADDRESS", "HYPRLAND_INSTANCE_SIGNATURE",
            "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XAUTHORITY", "SESSION_MANAGER"}
    return {**{k: v for k, v in os.environ.items() if k not in drop}, **settings}


class PrivateDesktop:
    local_bin = Path.home() / ".local/share/coding-harness/headless-sway/usr/bin"

    @classmethod
    def available(cls):
        return bool(shutil.which("sway") or (cls.local_bin / "sway").is_file())

    def __init__(self):
        self.owner = self.env = None

    def close(self):
        if self.owner:
            self.owner.stdin.close()
            try:
                self.owner.wait(8)
            except subprocess.TimeoutExpired:
                self.owner.terminate()
                self.owner.wait()
            self.owner.stdout.close()
            self.owner = self.env = None

    def ensure(self):
        if self.owner and self.owner.poll() is None:
            return self.env
        self.close()
        self.owner = subprocess.Popen([sys.executable, str(Path(__file__).resolve())],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            if not select.select([self.owner.stdout], [], [], 18)[0]:
                raise ValueError("Timed out starting the private app display.")
            ready = json.loads(self.owner.stdout.readline())
            if "error" in ready:
                raise ValueError(ready["error"])
            self.env = display_environment(ready)
            return self.env
        except Exception:
            self.close()
            raise

    def bind(self, function):
        from computer_use import COMMAND_ENV

        @wraps(function)
        def run(*args, **kwargs):
            token = COMMAND_ENV.set(self.ensure())
            try:
                return function(*args, **kwargs)
            finally:
                COMMAND_ENV.reset(token)
        return run


def serve(root, stack):
    prefix = PrivateDesktop.local_bin.parent
    # The legacy portal fallback can start the host's Hyprland backend under Sway.
    config_dir = root / "config"
    portal_dir = config_dir / "xdg-desktop-portal"
    portal_dir.mkdir(parents=True)
    wlr_portal = Path("/usr/share/xdg-desktop-portal/portals/wlr.portal")
    capture_backend = "wlr" if wlr_portal.is_file() else "none"
    (portal_dir / "sway-portals.conf").write_text(
        "[preferred]\n"
        "default=gtk\n"
        f"org.freedesktop.impl.portal.Screenshot={capture_backend}\n"
        f"org.freedesktop.impl.portal.ScreenCast={capture_backend}\n"
        "org.freedesktop.impl.portal.GlobalShortcuts=none\n"
        "org.freedesktop.impl.portal.InputCapture=none\n"
    )
    config_dirs = os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg"
    settings = {
        "XDG_CONFIG_DIRS": f"{config_dir}:{config_dirs}",
        "XDG_RUNTIME_DIR": str(root), "WAYLAND_DISPLAY": "wayland-1",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={root}/session-bus",
        "AT_SPI_BUS_ADDRESS": f"unix:path={root}/accessible-bus",
        "XDG_CURRENT_DESKTOP": "sway", "XDG_SESSION_DESKTOP": "sway", "XDG_SESSION_TYPE": "wayland",
        "GDK_BACKEND": "wayland", "QT_QPA_PLATFORM": "wayland", "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1",
        "ACCESSIBILITY_ENABLED": "1", "GTK_A11Y": "atspi", "GIO_USE_VFS": "local",
        "WLR_BACKENDS": "headless", "WLR_HEADLESS_OUTPUTS": "1", "WLR_RENDERER": "pixman",
        "WLR_LIBINPUT_NO_DEVICES": "1", "LIBGL_ALWAYS_SOFTWARE": "1", "QT_QUICK_BACKEND": "software",
    }
    if not shutil.which("sway") and (prefix / "bin/sway").is_file():
        settings.update(PATH=str(prefix / "bin") + ":" + os.environ["PATH"],
                        LD_LIBRARY_PATH=str(prefix / "lib"))
    env = display_environment(settings)
    config = root / "sway.conf"
    config.write_text("output * mode 1280x800\nseat seat0 fallback true\n"
                      "xwayland disable\nfocus_follows_mouse no\ndefault_border pixel 0\n")
    log = stack.enter_context((root / "display.log").open("w+"))

    def spawn(argv):
        process = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        def stop():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        stack.callback(stop)
        return process

    spawn(["dbus-daemon", "--session", "--nofork", "--address=" + settings["DBUS_SESSION_BUS_ADDRESS"]])
    spawn(["dbus-daemon", "--nofork", "--config-file=/usr/share/defaults/at-spi2/accessibility.conf",
           "--address=" + settings["AT_SPI_BUS_ADDRESS"]])
    compositor = spawn(["sway", "-c", str(config)])
    for _ in range(150):
        if compositor.poll() is not None:
            log.seek(0)
            raise ValueError("Private compositor could not start: " + log.read()[-500:])
        ipc = list(root.glob("sway-ipc.*.sock"))
        displays = [p for p in root.glob("wayland-*") if p.is_socket()]
        if ipc and displays and (root / "accessible-bus").is_socket() and (root / "session-bus").is_socket():
            settings.update(SWAYSOCK=str(ipc[0]), WAYLAND_DISPLAY=displays[0].name)
            env.update(settings)
            spawn(["/usr/lib/at-spi2-registryd"])
            pointer = Path(__file__).resolve().parent / ".deps/wayland-pointer/pointer-device"
            if not pointer.is_file():
                raise ValueError("Build the private display pointer with make -C native.")
            device = spawn([str(pointer)])
            for _ in range(40):
                if device.poll() is not None:
                    break
                seats = subprocess.check_output(["swaymsg", "-r", "-t", "get_seats"], env=env, timeout=2)
                if any(s["capabilities"] & 1 for s in json.loads(seats)):
                    break
                time.sleep(.05)
            else:
                raise ValueError("Private pointer did not initialize.")
            if device.poll() is not None:
                raise ValueError("Private pointer disconnected at startup.")
            print(json.dumps(settings), flush=True)
            sys.stdin.buffer.read()  # EOF also cleans up after a CLI crash or exec.
            return
        time.sleep(.08)
    raise ValueError("Private compositor did not publish its display sockets.")


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(prefix="amos-display-") as directory, ExitStack() as stack:
            serve(Path(directory), stack)
    except Exception as error:
        print(json.dumps({"error": str(error)}), flush=True)
        sys.exit(1)
