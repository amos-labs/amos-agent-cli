"""Install the AMOS cockpit into the current user's Omarchy shell."""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = "amos.cockpit"


def run(*args):
    return subprocess.run(args, check=True, text=True)


def install():
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    for name in ("amos-desktop", "amos-coding-agent"):
        if not shutil.which(name):
            raise SystemExit(f"Install {name} on the desktop session PATH first.")
    source = ROOT / "omarchy" / PLUGIN
    run("omarchy", "plugin", "validate", str(source))
    unit = config / "systemd/user/amosd.service"
    if not unit.exists():
        unit.parent.mkdir(parents=True, exist_ok=True)
        template = (ROOT / "systemd/amosd.service").read_text()
        unit.write_text(template.replace("__AMOSD_SCRIPT__", '"' + str(ROOT / "amosd.py") + '"'))
    elif str(ROOT / "amosd.py") not in unit.read_text():
        raise SystemExit(f"The existing {unit} targets a different supervisor. Select the canonical service before installing.")
    dest = config / "omarchy/plugins" / PLUGIN
    dest.mkdir(parents=True, exist_ok=True)
    for f in source.iterdir():
        if f.is_file() and (not (dest / f.name).is_file() or f.read_bytes() != (dest / f.name).read_bytes()):
            with tempfile.NamedTemporaryFile(dir=dest, delete=False) as out:
                with f.open("rb") as contents:
                    shutil.copyfileobj(contents, out)
            os.replace(out.name, dest / f.name)
    run("omarchy", "plugin", "validate", str(dest))
    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "enable", "--now", "amosd.service")
    run("systemctl", "--user", "restart", "amosd.service")
    run("omarchy", "bar", "put", PLUGIN, "--section", "right")
    bindings = config / "hypr/bindings.lua"
    existing = bindings.read_text() if bindings.exists() else ""
    marker = "-- BEGIN AMOS Cockpit"
    if marker not in existing:
        keys = subprocess.check_output(["omarchy", "menu", "keybindings", "--print"], text=True)
        bound = {line.partition("→")[0].strip() for line in keys.splitlines()}
        if "SUPER ALT + A" not in bound:
            bindings.parent.mkdir(parents=True, exist_ok=True)
            if bindings.exists():
                with tempfile.NamedTemporaryFile(dir=bindings.parent, prefix="bindings.lua.pre-amos-", delete=False) as backup:
                    backup.write(existing.encode())
            with bindings.open("a") as stream:
                stream.write('\n' + marker + '\no.bind("SUPER + ALT + A", "AMOS Cockpit", { panel = "amos.cockpit" })\n-- END AMOS Cockpit\n')
            run("hyprctl", "reload")
    errors = subprocess.check_output(["hyprctl", "configerrors"], text=True).strip()
    if errors:
        raise SystemExit(errors)
    run("systemctl", "--user", "is-active", "amosd.service")


if __name__ == "__main__":
    install()
