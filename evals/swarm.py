"""Compare one coding agent, the production team runner, and a dynamic work queue on Qwen."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import teams
import jobs
import model_router
from coding_checks import run_check
from evals.coding import CASES as CODING_CASES, check_process, git, make_fixture
from evals.swarm_budget import Budget, metered_provider
from services import access_token, request

ARMS = ("single", "team", "swarm")
PROJECTS = ("api", "client")
CASES = {
    "two-checkouts": {**CODING_CASES["two-checkouts"], "probes": {
        "wire field": "from api.contract import payload; assert payload([{'name':'Ada'}]) == {'rows':[{'name':'Ada'}]}",
        "client accepts rows": "from client.view import labels; assert labels({'rows':['Ω'], 'items':[]}) == ['Ω']",
        "empty round trip": "from api.contract import payload; from client.view import labels; assert labels(payload([])) == []",
    }},
    "paged-rows": {
        "files": {"api/contract.py": "def page(items, start, limit):\n    return {'items': items[start:start + limit]}\n",
                  "client/view.py": "def gather(fetch, limit):\n    return fetch(0, limit)['items']\n"},
        "task": ("Implement forward pagination in page(items, start, limit). For nonnegative start and "
                 "positive limit, return {rows: slice, next: next offset or None when exhausted}. "
                 "gather(fetch, limit) calls fetch(offset, limit) starting at 0, follows each returned next "
                 "offset and returns all rows in order, preserving duplicates. Fetch each page only once. "
                 "Keep both function signatures."),
        "expected": {"api/contract.py", "client/view.py"},
        "check": ("from api.contract import page; from client.view import gather; "
                  "assert gather(lambda start, limit: page([1,2,3],start,limit),2)==[1,2,3]"),
        "probes": {
            "exact final boundary": "from api.contract import page; assert page([0,1,2,3],2,2)=={'rows':[2,3],'next':None}",
            "empty page": "from api.contract import page; assert page([],0,1)=={'rows':[],'next':None}",
            "follow returned offset": ("from client.view import gather\nseen=[]\ndef fetch(start,limit):\n"
                " assert limit==3 and start not in seen\n seen.append(start)\n"
                " return {0:{'rows':['a'],'next':7},7:{'rows':['a','b'],'next':None}}[start]\n"
                "assert gather(fetch,3)==['a','a','b'] and seen==[0,7]"),
        },
    },
}
COORDINATOR = """Coordinate a small coding swarm. Both checkout specialists use the same model.
Return a JSON object {"open":[{"project":"api or client","task":"specific instruction"}],
"retire":[pending task IDs],"done":false}. Tasks run in queue order, one per checkout concurrently.
Use worker reports and the changed files to open follow-up investigations or retire obsolete pending tasks.
Workers can inspect and edit their assigned checkout. Set done true only when you believe the work
is ready for independent grading. Do not include Markdown or commentary."""


def worker(root, project, task, profiles, *, both=False, timeout):
    argv = [sys.executable, str(teams.ENTRY), "--agent", "coding", "--provider", "bench",
            "--profiles", str(profiles), "--repo", str(root / project), "--no-bash",
            "--no-keep-awake", "--no-thinking", "--max-turns", "24"]
    if both:
        argv.extend(["--add-repo", str(root / "client")])
    proc = subprocess.run([*argv, task], cwd=root, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=timeout)
    return {"exit": proc.returncode, "report": proc.stdout[-1600:]}


def plan_wave(board, plan):
    if not isinstance(plan, dict) or type(plan.get("done")) is not bool:
        raise ValueError("invalid coordinator decision")
    retire, opened = plan.get("retire"), plan.get("open")
    if not isinstance(retire, list) or not isinstance(opened, list):
        raise ValueError("invalid task queue")
    pending = {item["id"] for item in board if item["status"] == "pending"}
    if any(type(key) is not int or key not in pending for key in retire):
        raise ValueError("can only retire pending tasks")
    if len(opened) > 8 or any(not isinstance(row, dict) or row.get("project") not in PROJECTS or
                              not isinstance(row.get("task"), str) or not 0 < len(row["task"].strip()) <= 2400
                              for row in opened):
        raise ValueError("invalid specialist assignment")
    if plan["done"] and (opened or pending.difference(retire)):
        raise ValueError("unfinished tasks on the board")
    for row in board:
        if row["id"] in retire:
            row["status"] = "retired"
    for row in opened:
        board.append({"id": len(board) + 1, "status": "pending", "project": row["project"], "task": row["task"]})
    wave = {}
    for row in board:
        if row["status"] == "pending":
            wave.setdefault(row["project"], row)
    if not wave and not plan["done"]:
        raise ValueError("decision leaves no work")
    return list(wave.values())


def adaptive(root, task, profiles, url, model, deadline):
    board = []
    last_issue = None
    while True:
        diffs = {project: git(root / project, "diff", "HEAD")[-3600:] for project in PROJECTS}
        context = dict(objective=task, board=board, diffs=diffs, last_issue=last_issue)
        reply, _ = request(url + "/chat/completions", {
            "model": model, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": COORDINATOR},
                         {"role": "user", "content": json.dumps(context)}],
        }, timeout=max(.1, deadline - time.monotonic()))
        try:
            plan = json.loads(reply["choices"][0]["message"]["content"])
            wave = plan_wave(board, plan)
        except (TypeError, ValueError, KeyError) as exc:
            last_issue = str(exc)
            continue
        if plan["done"]:
            return "completed"
        last_issue = None
        with ThreadPoolExecutor(max_workers=2) as pool:
            predecessors = [r for r in board if r["status"] == "finished"]
            outcomes = [(row, pool.submit(worker, root, row["project"],
                         task + "\nYour assignment: " + row["task"] +
                         "\nEarlier worker reports (unverified): " + json.dumps(predecessors)[-3000:],
                         profiles, timeout=max(.1, deadline-time.monotonic()))) for row in wave]
            for row, future in outcomes:
                row.update(status="finished", **future.result())
        (root.parent / "board.json").write_text(json.dumps(board, indent=2))


def fixed_team(root, task, profiles, model, check, deadline):
    spec = {"objective": task, "check": check, "tasks": [
        {"name": project, "repo": str(root / project), "task": f"Edit the {project} checkout. The other worker owns the other checkout."}
        for project in PROJECTS]}
    identifier = teams.start(spec, "comparison", profiles, "bench", model)["id"]
    try:
        while time.monotonic() < deadline:
            current = teams.status(identifier, "comparison")
            if current["status"] in teams.FINISHED:
                checkout = Path(current["integration"]) if current.get("integration") else None
                if not checkout:
                    # Grade the last worker files even if the team's acceptance gate failed.
                    checkout = root.parent / "worker-snapshot"
                    checkout.mkdir()
                    for part in current["tasks"]:
                        work = jobs.job_directory(part["id"]) / "worktree"
                        dest = checkout / part["name"]
                        original = root / part["name"]
                        shutil.copytree(work if work.is_dir() else original, dest,
                                        ignore=shutil.ignore_patterns(".git"), symlinks=True)
                        shutil.copytree(original / ".git", dest / ".git")
                return current["status"], checkout
            if current["status"] == "awaiting_input":
                return "awaiting_input", None
            time.sleep(.2)
        return "timeout", None
    finally:
        teams.control("cancel", identifier, "comparison")


def evaluate(folder, case, arm, upstream, model, headers, args):
    folder.mkdir()
    root = folder / "checkouts"
    root.mkdir()
    for project in PROJECTS:
        git(root, "clone", "--quiet", "--local", "--", str(folder.parent / "seed" / project), project)
    os.environ["XDG_STATE_HOME"] = str(folder / "state")
    profiles = folder / "profiles.json"
    budget = Budget(args.calls, args.output_tokens, args.input_bytes)
    check = shlex.join(["python3", "-c", case["check"]])
    # Give all arms the same public acceptance command, including the single worker.
    task = (case["task"] + "\nThe checkouts are api and client. The experiment runs the acceptance check "
            "automatically after you finish your assignment. Acceptance command: " + check)
    start = time.monotonic()
    deadline = start + args.timeout
    checkout = root
    with metered_provider(upstream, headers, model, budget, args.per_reply) as url:
        profiles.write_text(json.dumps({"mcp": {}, "profiles": {"bench": {
            "url": url, "model": model, "history_chars": 65000}}}))
        try:
            if arm == "single":
                result = worker(root, "api", task + f" Client checkout: {root / 'client'}",
                                profiles, both=True, timeout=args.timeout)
                status = "completed" if result["exit"] == 0 else "stopped"
            elif arm == "team":
                status, checkout = fixed_team(root, task, profiles, model, check, deadline)
            else:
                status = adaptive(root, task, profiles, url, model, deadline)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            status = type(exc).__name__
    paths = set()
    passed = False
    findings = {}
    if checkout and checkout.is_dir():
        for project in PROJECTS:
            repo = checkout / project
            paths.update(project + "/" + p for p in (git(repo, "diff", "--name-only", "HEAD").splitlines()
                         + git(repo, "ls-files", "--others", "--exclude-standard").splitlines()))
        passed = run_check(check, checkout, check_process)[0] == 0
        findings = {name: run_check(shlex.join(["python3", "-c", probe]), checkout, check_process)[0] == 0
                    for name, probe in case["probes"].items()}
    return dict(arm=arm, model=model, status=status, elapsed_seconds=round(time.monotonic()-start, 2),
                behavior_pass=passed, scope_pass=paths == case["expected"], changed=sorted(paths),
                findings=findings,
                passed=status == "completed" and passed and all(findings.values()) and paths == case["expected"] and not budget.errors,
                limits=budget.limits, usage=dict(budget.used), operator_requests=len(budget.questions),
                errors=budget.errors)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, action="append", help="Repeat to select multiple fixtures (default: all)")
    parser.add_argument("--profiles", type=Path, default=ROOT / "providers.json")
    parser.add_argument("--provider", default="amos-local")
    parser.add_argument("--model")
    parser.add_argument("--calls", type=int, default=36)
    parser.add_argument("--output-tokens", type=int, default=24000)
    parser.add_argument("--per-reply", type=int, default=2048)
    parser.add_argument("--input-bytes", type=int, default=1_200_000)
    parser.add_argument("--timeout", type=int, default=480)
    args = parser.parse_args()
    if min(args.calls, args.output_tokens, args.per_reply, args.input_bytes, args.timeout) < 1:
        parser.error("budgets must be positive")
    profile = model_router.load_providers_config(args.profiles)["profiles"][args.provider]
    if profile.get("mcp_auth"):
        parser.error("use a local or API-key evaluation profile")
    headers = {}
    if profile.get("key_env"):
        headers["Authorization"] = "Bearer " + access_token(profile["key_env"])
    folder = Path(tempfile.mkdtemp(prefix="amos-swarm-comparison-"))
    print(f"Experiment directory: {folder}", flush=True)
    for index, case_name in enumerate(dict.fromkeys(args.case or CASES)):
        case_dir = folder / case_name
        case_dir.mkdir()
        seed = case_dir / "seed"
        seed.mkdir()
        make_fixture(seed, CASES[case_name])
        for arm in ARMS[index % len(ARMS):] + ARMS[:index % len(ARMS)]:
            result = evaluate(case_dir / arm, CASES[case_name], arm, profile, args.model or profile["model"], headers, args)
            result["case"] = case_name
            (case_dir / (arm + ".json")).write_text(json.dumps(result, indent=2))
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
