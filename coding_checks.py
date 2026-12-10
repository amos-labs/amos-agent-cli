"""Platform sandboxes for independent checks and editable coding worktrees."""
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

import worker_env
import worker_gems


SYSTEM_PATH = ("/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin" if sys.platform == "darwin"
               else "/usr/local/bin:/usr/bin:/bin")

DATABASE_ERROR = r"ActiveRecord::(DatabaseConnectionError|ConnectionNotEstablished|NoDatabaseError)|PG::ConnectionBad"
# Only instrument a simple RSpec invocation piped into a display-only tail.
RSPEC_TAIL = re.compile(r"(\s*bundle\s+exec\s+rspec(?:\s+[\w./=:-]+)*\s+2>&1\s*)\|(\s*tail\s+(?:-n\s+\d+|-\d+)\s*)")


def check_command(command, repo, scratch, *, platform=None, git_objects=None, gems=None, install_gems=False, runtime=None, rails=False, postgres=None):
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
        runtime_args, prefixes = worker_env.runtime_mounts(runtime)
        checkout = ["--bind" if git_objects else "--ro-bind", str(repo), "/work"]
        if rails:
            checkout = ["--tmpfs", "/work"]
            for child in sorted(repo.iterdir()):
                if child.name in {".git", "tmp", "log", "storage"} or child.name.startswith(".env"):
                    continue
                target = "/work/" + child.name
                if child.is_symlink():
                    checkout.extend(["--symlink", os.readlink(child), target])
                else:
                    checkout.extend(["--ro-bind", str(child), target])
            for name in ("tmp", "log", "storage"):
                checkout.extend(["--tmpfs", "/work/" + name])
            for name in ("config/master.key", "config/credentials"):
                target = repo / name
                if target.exists() and not target.is_symlink() and not (repo / "config").is_symlink():
                    checkout.extend(["--tmpfs", "/work/" + name] if target.is_dir()
                                    else ["--ro-bind", "/dev/null", "/work/" + name])
            checkout.extend(["--remount-ro", "/work"])
            runtime_args += ["--setenv", "BUNDLE_FROZEN", "true", "--setenv", "RAILS_ENV", "test", "--setenv", "DISABLE_SSE", "true",
                             "--setenv", "SECRET_KEY_BASE", "amos-synthetic-test-key-" * 4]
        if postgres:
            if postgres != Path("/usr"):
                runtime_args.extend(["--ro-bind", str(postgres), "/run/amos-pg"])
                prefixes.insert(0, "/run/amos-pg/bin")
            passwd = scratch / "passwd"
            passwd.write_text(f"amos:x:{os.getuid()}:{os.getgid()}:AMOS:/tmp:/bin/sh\n")
            setup = scratch / "setup"
            setup.mkdir()
            runtime_args += ["--ro-bind", str(passwd), "/etc/passwd", "--bind", str(setup), "/run/amos-setup",
                             "--setenv", "PGHOST", "/tmp/pg/socket", "--setenv", "PGIP", "/tmp/pg/socket",
                             "--setenv", "PGUSER", "amos", "--setenv", "DATABASE_URL",
                             "postgresql:///amos_test?host=/tmp/pg/socket&user=amos"]
            args = ["/bin/bash", "-c", worker_env.POSTGRES_SETUP, "amos-test-db", *args]
        path = ":".join([*prefixes, path])
        return [
            sandbox, "--unshare-all", "--die-with-parent", "--clearenv",
            "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64", "--ro-bind-try", "/bin", "/bin",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            *checkout, *git_mounts, *gem_mounts, *alias, *runtime_args, "--chdir", "/work",
            "--setenv", "PATH", path, "--setenv", "HOME", "/tmp",
            "--setenv", "TMPDIR", "/tmp", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--", *args,
        ], environment
    raise ValueError("No approved-check sandbox is configured for this operating system.")


def run_check(command, repo, process, *, worker=False, test_database=False, gems=None):
    with tempfile.TemporaryDirectory(prefix="amos-coding-check-") as scratch:
        rails = worker and sys.platform.startswith("linux") and worker_env.rails_postgres(repo)
        if rails and not test_database and (pipeline := RSPEC_TAIL.fullmatch(command)):
            # Retain the first actual database exception even when tail drops it.
            diagnostic = 'awk ' + shlex.quote('{print} !seen && /' + DATABASE_ERROR
                                               + '/ {print > "/dev/stderr"; seen=1}')
            command = pipeline[1] + '| ' + diagnostic + ' |' + pipeline[2]
        if worker:
            # Interpret the original approved expression inside the read-only sandbox.
            command = shlex.join(["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", command])
        runtime = worker_env.ruby_runtime(repo) if worker else None
        postgres = worker_env.postgres_prefix() if rails and test_database else None
        argv, environment = check_command(command, repo, scratch, runtime=runtime, rails=rails, postgres=postgres,
                                          gems=gems or (worker_gems.active(repo,runtime=runtime) if worker else None))
        result = process(argv, repo, timeout=300, env=environment)
        if rails and not postgres and result[0] and re.search(DATABASE_ERROR, result[1]):
            raise worker_env.EnvironmentBlocked("database_permission", "The Rails checks need an isolated test database.",
                                                authority="isolated_postgres")
        if postgres and not (Path(scratch) / "setup/ready").exists():
            raise worker_env.EnvironmentBlocked("database_setup", "Test environment setup failed. " + result[1][-1800:])
        return result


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
        runtime=worker_env.ruby_runtime(repo)
        argv, env = check_command(shlex.join(["/bin/bash", "--noprofile", "--norc", "-c", command]),
                                  repo, scratch, git_objects=objects, gems=worker_gems.active(repo,runtime=runtime), runtime=runtime)
        return process(argv, repo, timeout=timeout, env=env)


def install_gem(repo, name, version, process):
    runtime = worker_env.ruby_runtime(repo)
    path = f"{runtime[1]}/bin:{SYSTEM_PATH}" if runtime else SYSTEM_PATH

    def command(*args, **kwargs):
        return check_command(*args, runtime=runtime, **kwargs)
    return worker_gems.install(repo, name, version, process, command, path)


def project_preflight(repo, process):
    runtime=worker_env.ruby_runtime(repo)
    if not runtime:
        return
    rail=worker_env.rails_postgres(repo)
    with tempfile.TemporaryDirectory(prefix="amos-preflight-") as scratch:
        probe=["ruby","--disable-gems","-e","exit(RUBY_VERSION == ARGV.fetch(0) ? 0 : 1)",runtime[0]]
        argv,env=check_command(shlex.join(probe),repo,scratch,runtime=runtime,rails=rail)
        code,output=process(argv,repo,timeout=20,env=env)
        if code:
            raise worker_env.EnvironmentBlocked("ruby_probe",f"Could not verify Ruby {runtime[0]} inside the sandbox. "+output[-600:])
        if (repo/"Gemfile.lock").is_file():
            argv,env=check_command("bundle check",repo,scratch,runtime=runtime,rails=rail,gems=worker_gems.active(repo,runtime=runtime))
            code,output=process(argv,repo,timeout=60,env=env)
            if code:
                raise worker_env.EnvironmentBlocked("bundle_check","Locked dependencies are unavailable in the worker. "+output[-1000:])
