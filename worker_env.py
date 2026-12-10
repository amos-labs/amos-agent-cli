"""Resolve a project's test runtime without importing or evaluating project configuration."""

import json
import os
from pathlib import Path
import re
import sys

try:
    import tomllib
except ImportError:  # Python 3.10 harness installations.
    tomllib = None


class EnvironmentBlocked(ValueError):
    def __init__(self, code, message, *, authority=None):
        super().__init__(message)
        self.blocker = {
            "stage": "preflight",
            "category": "environment",
            "error_code": code,
            "summary": message,
            "required_authority": authority,
        }


class VerifyBlockedCheck(Exception):
    """Finish the coding stage and issue a decision bound to the verified patch."""


def ruby_runtime(repo):
    if not sys.platform.startswith("linux"):
        return None
    version = None
    for name in (".ruby-version", ".tool-versions", "mise.toml", "Gemfile.lock"):
        pin = Path(repo) / name
        if not pin.is_file() or pin.is_symlink():
            continue
        with pin.open() as source:
            content = source.read(262144)
        if name == ".ruby-version":
            version = content.strip().removeprefix("ruby-")
        elif name == "mise.toml":
            if tomllib is None:
                match = re.search(r'(?m)^ruby\s*=\s*["\'](\d+\.\d+\.\d+)["\']', content)
                if match:
                    version = match[1]
                    break
                continue
            try:
                version = tomllib.loads(content).get("tools", {}).get("ruby")
            except tomllib.TOMLDecodeError:
                continue
        elif name == ".tool-versions":
            match = re.search(r"(?m)^ruby\s+([^\s#]+)", content)
            version = match[1] if match else None
        else:
            match = re.search(r"(?m)^RUBY VERSION\s*\n +ruby (\d+\.\d+\.\d+)", content)
            version = match[1] if match else None
        if isinstance(version, str):
            break
    if not isinstance(version, str):
        return None
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[\w.]+)?", version):
        return None
    candidates = [Path.home() / ".local/share/mise/installs/ruby", Path.home() / ".rbenv/versions"]
    if root := os.environ.get("MISE_DATA_DIR"):
        candidates.insert(0, Path(root) / "installs/ruby")
    for root in candidates:
        runtime = root / version
        if (runtime / "bin/ruby").is_file():
            return version, runtime.resolve()
    # A system Ruby can legitimately satisfy a pin without a version manager.
    import subprocess

    if Path("/usr/bin/ruby").is_file():
        p = subprocess.run(
            ["/usr/bin/ruby", "--disable-gems", "-e", "print RUBY_VERSION"],
            cwd="/",
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            timeout=5,
        )
        if p.stdout.decode() == version:
            return version, Path("/usr")
    raise EnvironmentBlocked(
        "ruby_missing", f"Install the project's pinned Ruby {version} and replay the saved checks."
    )


def rails_postgres(repo):
    config = Path(repo) / "config/database.yml"
    return (
        (Path(repo) / "bin/rails").is_file()
        and config.is_file()
        and not config.is_symlink()
        and not config.parent.is_symlink()
        and b"postgresql" in config.read_bytes()[:131072]
    )


def postgres_prefix():
    managed = (
        Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        / "amos-agent-cli/runtimes/postgresql"
    )
    candidates = (
        [Path(os.environ["AMOS_TEST_POSTGRES_PREFIX"])]
        if os.environ.get("AMOS_TEST_POSTGRES_PREFIX")
        else [managed, Path("/usr")]
    )
    for prefix in candidates:
        if all((prefix / "bin" / name).is_file() for name in ("pg_ctl", "initdb", "postgres")):
            return prefix.resolve()
    raise EnvironmentBlocked("postgres_missing", "The local test runtime needs PostgreSQL server binaries.")


def manifest(repo):
    runtime = ruby_runtime(repo)
    package = Path(repo) / "package.json"
    engines = {}
    if package.is_file() and not package.is_symlink() and package.stat().st_size < 1048576:
        try:
            parsed = json.loads(package.read_text()).get("engines", {})
            engines = {k: v[:80] for k, v in parsed.items() if k in ("node", "npm") and isinstance(v, str)}
        except (ValueError, AttributeError):
            pass
    return {
        "version": 1,
        "declared_node_engines": engines,
        "ruby": {"version": runtime[0], "prefix": str(runtime[1])} if runtime else None,
        "service": "postgresql" if rails_postgres(repo) else None,
        "scratch": ["tmp", "log", "storage"],
    }


def runtime_mounts(runtime):
    if not runtime:
        return [], []
    version, prefix = runtime
    mounts = ["--dir", "/tmp/mise/installs/ruby", "--symlink", str(prefix), f"/tmp/mise/installs/ruby/{version}"]
    if prefix != Path("/usr"):
        mounts += ["--ro-bind", str(prefix), str(prefix)]
    mounts += [
        "--setenv",
        "MISE_DATA_DIR",
        "/tmp/mise",
        "--setenv",
        "MISE_OFFLINE",
        "1",
        "--setenv",
        "MISE_NO_CONFIG",
        "1",
    ]
    return mounts, [str(prefix / "bin")]


# One PostgreSQL cluster per sandbox invocation. The PID and network namespaces
# and tmpfs disappear together on success, failure, timeout or worker death.
POSTGRES_SETUP = """
set -eu
umask 077
mkdir -p /tmp/pg/socket
initdb -U amos --no-locale -E UTF8 -A trust -D /tmp/pg/data >/tmp/init.log 2>&1 || { cat /tmp/init.log; exit 1; }
pg_ctl -D /tmp/pg/data -l /tmp/pg.log -o "-c listen_addresses='' -k /tmp/pg/socket" -w start >/dev/null || { cat /tmp/pg.log; exit 1; }
createdb amos_test
bundle check >/dev/null
bundle exec rails db:schema:load
touch /run/amos-setup/ready
exec "$@"
"""
