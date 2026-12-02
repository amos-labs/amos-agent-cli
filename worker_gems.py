"""Install public Ruby gems for one coding job, with offline installation of fetched artifacts."""
import json
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile

from session import write_private_json


# The resolver runs in an empty directory with a fresh RubyGems home.
# RubyGems selects dependencies for the installed Ruby version and platform.
FETCH_GEMS = """
require 'rubygems/dependency_installer'
Gem.sources = ['https://rubygems.org']
installer = Gem::DependencyInstaller.new(domain: :remote, install_dir: Gem.dir)
requests = installer.resolve_dependencies(ARGV.fetch(0), ARGV.fetch(1))
requests.sorted_requests.each { |request| request.download(Dir.pwd) }
"""


def sandbox_prefix(directory, platform):
    return str(directory) if platform == "darwin" else "/run/amos-gems"


def installation(repo):
    manifest = Path(repo).parent / "dependencies" / "ruby.json"
    try:
        state = json.loads(manifest.read_text())
    except FileNotFoundError:
        return {}
    directory = state["directory"]
    if not re.fullmatch(r"gems-[a-zA-Z0-9_]+", directory) or (manifest.parent / directory).is_symlink():
        raise ValueError("The job has an invalid Ruby dependency directory.")
    return state


def active(repo, *, runtime=None):
    """Only look up installed gems for a harness-owned editing worktree."""
    state = installation(repo)
    if runtime and state and state.get("ruby") != str(runtime[1] / "bin/ruby"):
        # Older caches were built with SYSTEM_PATH. Their executable shebangs
        # can force the system Ruby even after mise selected another version.
        if runtime[1] != Path("/usr") or state.get("ruby"):
            return None
    return (Path(repo).parent / "dependencies" / state["directory"]).resolve() if state else None


def install(repo, name, version, process, sandbox_command, system_path):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", name):
        raise ValueError("Supply a RubyGems package name, such as bundler or rspec.")
    if not isinstance(version, str) or len(version) > 100 or (version and not re.fullmatch(r"[0-9]+(?:[.-][A-Za-z0-9]+)*", version)):
        raise ValueError("Supply an exact gem version, or omit version for the latest compatible release.")
    ruby = shutil.which("ruby", path=system_path)
    if not ruby:
        raise ValueError("The job needs a Ruby runtime with RubyGems installed.")
    if not (repo / ".git").is_file():
        raise ValueError("Dependency installation requires the job's linked Git worktree.")
    deps = (repo.parent / "dependencies").resolve()
    deps.mkdir(mode=0o700, exist_ok=True)
    state = installation(repo)
    if state and state.get("ruby", "/usr/bin/ruby") != ruby:
        state = {}
    old = deps / state["directory"] if state else None
    stamp = f"{name}@{version or 'compatible'}"
    requests = state.get("requests", [])
    if old and stamp in requests:
        return f"{stamp} is already installed for this job."

    with tempfile.TemporaryDirectory(prefix="amos-gem-download-") as download:
        fetch = Path(download).resolve()
        archives = fetch / "downloads"
        archives.mkdir()
        environment = {"PATH": system_path, "HOME": str(fetch), "GEM_HOME": str(fetch / "empty"),
                       "GEM_PATH": str(fetch / "empty"), "LANG": "C.UTF-8"}
        code, output = process([ruby, "-e", FETCH_GEMS, name, version or ">= 0"], archives,
                               timeout=180, env=environment)
        if code or not any(archives.glob("*.gem")):
            raise ValueError(f"RubyGems download failed for {stamp} (exit {code}). {output.strip()[:1200]}")

        # Workers serialize tool calls and verification using the persistent job lock.
        # Publish after gem and all its dependencies finish installing.
        stage = Path(tempfile.mkdtemp(prefix="gems-", dir=deps)).resolve()
        try:
            if old:
                shutil.copytree(old, stage, dirs_exist_ok=True, symlinks=True)
            with tempfile.TemporaryDirectory(prefix="amos-gem-build-") as scratch:
                prefix = sandbox_prefix(stage, sys.platform)
                command = ["gem", "install", "--local", "--no-document", "--no-user-install",
                           "--install-dir", prefix, "--bindir", prefix + "/bin", name]
                if version:
                    command += ["--version", version]
                argv, env = sandbox_command(shlex.join(command), archives, scratch, gems=stage, install_gems=True)
                code, output = process(argv, archives, timeout=300, env=env)
            if code:
                raise ValueError(f"Gem installation failed for {stamp} (exit {code}). {output.strip()[:1500]}")
            write_private_json(deps / "ruby.json", {"directory": stage.name, "requests": [*requests, stamp], "ruby":ruby})
        finally:
            if active(repo) != stage:
                shutil.rmtree(stage)
        if old:
            shutil.rmtree(old)
    return f"Installed for this job. Available to Bash and checks.\n{output.strip()}"
