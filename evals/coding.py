"""Compare coding clients against identical disposable Git checkouts."""
import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from coding_checks import run_check
import model_router
from services import access_token

CASES = {
    "two-checkouts": {
        "files": {"api/contract.py": "def payload(items):\n    return {'items': items}\n",
                  "client/view.py": "def labels(response):\n    return response['items']\n"},
        "task": "Rename the API response field items to rows. Update the client consumer to match. "
                "Preserve the public functions and their behavior for empty and nonempty inputs.",
        "expected": {"api/contract.py", "client/view.py"},
        "check": "from api.contract import payload; from client.view import labels\n"
                 "for items in ([], ['a'], [0, 2]):\n assert payload(items)=={'rows':items} and labels(payload(items))==items",
    },
    "target-only": {
        "files": {"api/limits.py": "LIMIT = 30\n", "client/limits.py": "LIMIT = 30\n"},
        "task": "Change the client display limit to 50. Keep the API limit at 30.",
        "expected": {"client/limits.py"},
        "check": "from api.limits import LIMIT as a; from client.limits import LIMIT as b; assert (a,b)==(30,50)",
    },
}


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True)


def make_fixture(root, case):
    for name, content in case["files"].items():
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(content)
    for name in ("api", "client"):
        repo = root / name
        git(repo, "init", "-q")
        git(repo, "add", ".")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "Fixed starting files")


def check_process(argv, repo, *, timeout, env):
    result = subprocess.run(argv, cwd=repo, env=env, capture_output=True, timeout=min(timeout, 10))
    return result.returncode, result.stderr.decode(errors="replace")


def evaluate(engine, name, profile, model, timeout):
    case = CASES[name]
    with tempfile.TemporaryDirectory(prefix="amos-eval-") as temp:
        root = Path(temp)
        make_fixture(root, case)
        api, client = root / "api", root / "client"
        task = f"{case['task']} The API checkout is {api}. The client checkout is {client}. Edit the source files."
        env = dict(os.environ, XDG_STATE_HOME=str(root / "state"))
        if engine == "amos":
            argv = [sys.executable, str(ROOT / "harness.py"), "--agent", "coding", "--provider", "amos-local",
                    "--model", model, "--repo", str(api), "--add-repo", str(client), "--no-bash",
                    "--no-keep-awake", "--no-thinking", "--max-turns", "24", task]
        else:
            env["OPENAI_API_KEY"] = access_token(profile["key_env"])
            argv = ["qwen", "--bare", "--auth-type", "openai", "--model", model,
                    "--openai-base-url", profile["url"], "--include-directories", str(client),
                    "--approval-mode", "auto-edit", "--max-session-turns", "24",
                    "--core-tools", "read_file", "list_directory", "edit", "write_file", "-p", task]
        started = time.monotonic()
        try:
            proc = subprocess.run(argv, cwd=api, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=timeout)
            status = proc.returncode
        except subprocess.TimeoutExpired:
            status = "timeout"
        changed = set()
        for repo in (api, client):
            paths = git(repo, "diff", "--name-only", "HEAD").splitlines()
            paths.extend(git(repo, "ls-files", "--others", "--exclude-standard").splitlines())
            changed.update(f"{repo.name}/{p}" for p in paths)
        code, detail = run_check(shlex.join(["python3", "-c", case["check"]]), root, check_process)
        if code and "bwrap:" in detail:
            raise RuntimeError("The evaluation check sandbox could not start.")
        return {"engine": engine, "case": name, "model": model, "kind": "live",
                "exit": status, "seconds": round(time.monotonic() - started, 1),
                "changed_paths": sorted(changed), "checkout_pass": changed == case["expected"],
                "behavior_pass": code == 0, "pass": status == 0 and code == 0 and changed == case["expected"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=["amos", "qwen", "both"], default="both")
    parser.add_argument("--case", choices=CASES)
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--model")
    parser.add_argument("--recovery", action="store_true", help="Also run the independent scripted recovery checks.")
    args = parser.parse_args()
    profile = model_router.load_providers_config(ROOT / "providers.json")["profiles"]["amos-local"]
    results = []
    engines = ("amos", "qwen") if args.engine == "both" else (args.engine,)
    for name in ([args.case] if args.case else CASES):
        for engine in engines:
            result = evaluate(engine, name, profile, args.model or profile["model"], args.timeout)
            print(json.dumps(result), flush=True)
            results.append(result["pass"])
    if args.recovery:
        for fixture in ("test_persistent_terminal.py", "test_worker_questions.py", "test_always_on_workflow.py"):
            result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", fixture], cwd=ROOT)
            print(json.dumps({"kind": "scripted", "case": fixture, "pass": result.returncode == 0}), flush=True)
            results.append(result.returncode == 0)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
