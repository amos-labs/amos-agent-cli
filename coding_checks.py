"""Platform sandboxes for independent checks and editable coding worktrees."""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

import worker_gems


SYSTEM_PATH = ("/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin" if sys.platform == "darwin"
               else "/usr/local/bin:/usr/bin:/bin")


def check_command(command, repo, scratch, *, platform=None, git_objects=None, gems=None, install_gems=False):
    platform = platform or sys.platform
    repo, scratch = Path(repo).resolve(), Path(scratch).resolve()
    args = shlex.split(command)
    if not args:
        raise ValueError("An approved check must contain a command.")
    path = SYSTEM_PATH
    if gems:
        prefix = worker_gems.sandbox_prefix(gems, platform)
        path = f"{prefix}/bin:{path}"
    environment = {
        "PATH": path, "HOME": str(scratch), "TMPDIR": str(scratch),
        "XDG_CONFIG_HOME": str(scratch), "XDG_CACHE_HOME": str(scratch),
        "PYTHONDONTWRITEBYTECODE": "1", "LANG": "en_US.UTF-8",
    }
    if gems:
        environment["GEM_HOME"] = prefix
    if git_objects:
        environment.update(GIT_DIR=str(scratch / "git"), GIT_WORK_TREE=str(repo), GIT_OPTIONAL_LOCKS="0")
    if platform == "darwin":
        sandbox = "/usr/bin/sandbox-exec"
        if not Path(sandbox).is_file():
            raise ValueError("macOS sandbox-exec is unavailable; the approved check was not run.")
        readable = [str(repo), str(scratch), "/System", "/usr", "/bin", "/sbin",
                    "/opt/homebrew", "/usr/local", "/Library/Frameworks", "/Library/Apple",
                    "/private/var/db/dyld"]
        writes = [str(scratch)]
        if gems:
            readable.append(str(gems))
            if install_gems:
                writes.append(str(gems))
        if git_objects:
            readable.append(str(git_objects))
            writes.append(str(repo))
        profile = "\n".join([
            "(version 1)", "(deny default)", "(allow process-exec)", "(allow process-fork)", "(allow sysctl-read)",
            "(allow file-read-metadata)",
            # macOS dyld opens the filesystem root during process startup. This
            # literal directory allowance does not grant its descendants.
            '(allow file-read-data (literal "/"))',
            "(allow file-read* " + " ".join("(subpath " + json.dumps(p) + ")" for p in readable) + ")",
            '(allow file-read* (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom"))',
            "(allow file-write* " + " ".join("(subpath " + json.dumps(p) + ")" for p in writes) + ' (literal "/dev/null"))',
            ("(deny file-write* (subpath " + json.dumps(str(repo / ".git")) + "))") if git_objects else "",
            '(allow mach-lookup (global-name "com.apple.system.logger"))',
            "(deny network*)",
        ])
        return [sandbox, "-p", profile, *args], environment
    if platform.startswith("linux"):
        sandbox = shutil.which("bwrap")
        if not sandbox:
            raise ValueError("Bubblewrap is unavailable; the approved check was not run.")
        # Checks may use absolute paths observed by the agent. Alias only the
        # existing read-only checkout, leaving the sandbox's own mounts intact.
        alias = []
        mounted = {"/work", "/usr", "/lib", "/lib64", "/bin", "/dev", "/proc"}
        if repo not in (Path("/"), Path("/tmp")) and not any(repo.is_relative_to(p) for p in mounted):
            alias = ["--symlink", "/work", str(repo)]
        git_mounts = []
        if git_objects:
            git_mounts = ["--ro-bind", str(repo / ".git"), "/work/.git",
                          "--ro-bind", str(scratch / "git"), "/run/amos-git",
                          "--ro-bind", str(git_objects), "/run/amos-git/objects",
                          "--setenv", "GIT_DIR", "/run/amos-git", "--setenv", "GIT_WORK_TREE", "/work",
                          "--setenv", "GIT_OPTIONAL_LOCKS", "0"]
        gem_mounts = (["--bind" if install_gems else "--ro-bind", str(gems), prefix, "--setenv", "GEM_HOME", prefix]
                      if gems else [])
        return [
            sandbox, "--unshare-all", "--die-with-parent", "--clearenv",
            "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64", "--ro-bind-try", "/bin", "/bin",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            "--bind" if git_objects else "--ro-bind", str(repo), "/work", *git_mounts, *gem_mounts, *alias, "--chdir", "/work",
            "--setenv", "PATH", path, "--setenv", "HOME", "/tmp",
            "--setenv", "TMPDIR", "/tmp", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--", *args,
        ], environment
    raise ValueError("No approved-check sandbox is configured for this operating system.")


def run_check(command, repo, process, *, worker=False):
    with tempfile.TemporaryDirectory(prefix="amos-coding-check-") as scratch:
        if worker:
            # Interpret the original approved expression inside the read-only sandbox.
            command = shlex.join(["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", command])
        argv, environment = check_command(command, repo, scratch, gems=worker_gems.active(repo) if worker else None)
        return process(argv, repo, timeout=300, env=environment)


def shell_available():
    if sys.platform.startswith("linux"):
        return shutil.which("bwrap") is not None
    return sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file()


def run_worktree_shell(command, repo, process, *, timeout):
    # The linked worktree's real Git directory also controls the user's checkout.
    # Give Git a disposable detached HEAD/index and read-only objects for status, log and diff.
    def git_path(*args):
        return subprocess.check_output(["git", "-C", str(repo), "rev-parse", *args], text=True).strip()

    if not (repo / ".git").is_file():
        raise ValueError("The coding shell requires the job's linked Git worktree.")
    objects = Path(git_path("--path-format=absolute", "--git-path", "objects"))
    index = Path(git_path("--path-format=absolute", "--git-path", "index"))
    with tempfile.TemporaryDirectory(prefix="amos-coding-shell-") as temporary:
        scratch = Path(temporary).resolve()
        view = scratch / "git"
        (view / "refs").mkdir(parents=True)
        head = git_path("--verify", "HEAD")
        (view / "HEAD").write_text(head + "\n")
        if len(head) == 64:
            (view / "config").write_text("[core]\nrepositoryformatversion=1\n[extensions]\nobjectformat=sha256\n")
        shutil.copyfile(index, view / "index")
        if sys.platform == "darwin":
            (view / "objects").symlink_to(objects, target_is_directory=True)
        else:
            (view / "objects").mkdir()
        argv, env = check_command(shlex.join(["/bin/bash", "--noprofile", "--norc", "-c", command]),
                                  repo, scratch, git_objects=objects, gems=worker_gems.active(repo))
        return process(argv, repo, timeout=timeout, env=env)


def install_gem(repo, name, version, process):
    return worker_gems.install(repo, name, version, process, check_command, SYSTEM_PATH)
