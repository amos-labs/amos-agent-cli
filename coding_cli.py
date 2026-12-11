"""Machine-readable local coding jobs; submission never contacts a model or service."""
import argparse
import importlib.util
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import jobs
import model_router
import worker_questions
from coding_verification import LEVELS as VERIFICATION_LEVELS
from services import EFFORT_LEVELS, thinking_settings
from session import Session

HERE = Path(__file__).resolve().parent
PROVIDERS = ("amos-local", "amos-qwen", "gemini", "openai", "anthropic")
OWNER = "coding-cli"
MAX_PATCH_BYTES = 2 * 1024 * 1024


def add_step_limit(parser):
    limits = parser.add_mutually_exclusive_group()
    limits.add_argument("--max-turns", type=int, choices=range(1, 1001), metavar="1-1000", default=180,
                        help="Maximum model steps per attempt (default 180).")
    limits.add_argument("--no-max-turns", dest="max_turns", action="store_const", const=0,
                        help="Run without a model-step or cumulative tool-call cap.")


def require_search_tool():
    if shutil.which("rg") is None:
        raise ValueError("Coding jobs require ripgrep (rg). Install it with `brew install ripgrep` "
                         "on macOS, or your Linux package manager, then start the job again.")


def _git(repo, *args):
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "--no-optional-locks", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
    )
    if result.returncode:
        raise ValueError("Choose an existing Git checkout with a committed HEAD.")
    return result.stdout.strip()


def start(args):
    repo = Path(args.repo).expanduser()
    if not repo.is_absolute() or not repo.is_dir():
        raise ValueError("--repo must be an existing absolute directory.")
    if not 1 <= len(args.task.strip()) <= jobs.MAX_BRIEF:
        raise ValueError(f"Provide a task of 1–{jobs.MAX_BRIEF} characters.")
    if len(args.check) > 10 or any(not command.strip() or len(command.encode("utf-8")) > 1024 for command in args.check):
        raise ValueError("Provide at most ten nonempty approved checks, up to 1024 UTF-8 bytes each.")
    for command in args.check:
        if not shlex.split(command):
            raise ValueError("An approved check must contain a command.")
    acceptance = jobs.acceptance_checks(
        [{"outcome": name, "command": cmd} for name, cmd in getattr(args, "acceptance", [])], args.check)
    checks = list(dict.fromkeys(row["command"] for row in acceptance))
    require_search_tool()
    repo = Path(_git(repo, "rev-parse", "--show-toplevel")).resolve()
    base = _git(repo, "rev-parse", "--verify", "HEAD")
    config_path = HERE / "providers.json"
    config = model_router.load_providers_config(config_path)
    profile = config.get("profiles", {}).get(args.provider)
    model = (getattr(args, "model", None) or (profile or {}).get("model") or "").strip()
    if not profile or not model:
        raise ValueError("Choose a configured coding provider and supply --model if it has no default.")
    # Only explicit per-job overrides may send a CLI planning or review stage to another provider.
    effort = getattr(args, "effort", None)
    if effort and not (thinking_settings(profile, model).get("thinking_budgets") or thinking_settings(profile, model).get("native_reasoning_efforts")):
        raise ValueError("This provider has no configured effort levels.")
    workflow_models = {"coding": [args.provider, model], "reviewer": [args.provider, model]}
    if not model_router.is_frontier_profile(args.provider, profile):
        routed_reviewer = (model_router.load_routing_overrides().get("roles") or {}).get("reviewer")
        if routed_reviewer and not model_router.effective_routing(config).get("offline_mode"):
            for entry in routed_reviewer:
                rev_provider = (entry.get("provider") or "").strip() if isinstance(entry, dict) else ""
                rev_profile = config.get("profiles", {}).get(rev_provider)
                rev_model = ((entry.get("model") if isinstance(entry, dict) else None) or (rev_profile or {}).get("model") or "").strip()
                if rev_profile and rev_model and not model_router.is_circuit_open(rev_provider, rev_model):
                    workflow_models["reviewer"] = [rev_provider, rev_model]
                    break
    if getattr(args, "plan", False):
        workflow_models["planner"] = [args.provider, model]
    for role in ("planner", "reviewer"):
        choice = getattr(args, f"{role}_model", None)
        if choice:
            role_provider, role_model = choice
            if role_provider not in config["profiles"] or not role_model.strip():
                raise ValueError(f"Choose a configured provider and a model ID for the {role}.")
            workflow_models[role] = [role_provider, role_model.strip()]
    session = Session(HERE / "unused-coding-session.json", load=False)
    session.mode = "coding"
    session.repo = str(repo)
    session.base_model = [args.provider, model]
    from coding_sync import review_metadata
    from continuity_sync import configured
    link=configured() if getattr(args,"sync_decisions",False) else None
    if getattr(args,"sync_decisions",False) and not link:
        raise ValueError("Connect the intended company with /continuity connect before sharing worker decisions.")
    job = jobs.create_job(
        HERE / "harness.py", OWNER, session.snapshot(), coding_cli=True, effort=effort,
        verification_level=getattr(args, "verification", None),
        title=args.task.strip().splitlines()[0][:120], agent="coding", task=args.task.strip(),
        repo=str(repo), provider=args.provider, model=model, profiles=str(config_path),
        github=None, web=False, mcp=[], max_turns=getattr(args, "max_turns", 180), keep_awake=True,
        base=base, checks=checks, acceptance=acceptance, review_patch=None, worktree_bash=getattr(args, "bash", True),
        workflow_models=workflow_models,
        continuity=link,
        review_sync=review_metadata(args.share_patch),
    )
    return jobs.receipt(job)


def retry(directory):
    """A retry is a new review, preserving the original pinned base and result."""
    previous = jobs.inspect_job(directory)
    if previous["status"] in jobs.ACTIVE:
        raise ValueError("This coding job is still active.")
    require_search_tool()
    from coding_sync import retry_metadata
    fields = {key: previous[key] for key in (
        "coding_cli", "title", "agent", "task", "repo", "provider", "model", "profiles",
        "github", "web", "mcp", "max_turns", "keep_awake", "base", "checks", "review_patch",
        "workflow_models",
    )}
    fields["acceptance"] = previous.get("acceptance", jobs.acceptance_checks(None, previous["checks"]))
    fields["task"] += "".join("\n\nUser update\n" + text for text in jobs.guidance(directory))
    fields["retry_of"] = previous["id"]
    fields["worktree_bash"] = previous.get("worktree_bash", True)
    if "verification_level" in previous:
        fields["verification_level"] = previous["verification_level"]
    if "effort" in previous:
        fields["effort"] = previous["effort"]
    fields["review_sync"] = retry_metadata(directory, previous)
    fields["continuity"] = previous.get("continuity")
    snapshot = json.loads((Path(directory) / "session.json").read_text())
    snapshot.update(history=[], pending=None, checkpoints={}, plan=None)
    job = jobs.create_job(HERE / "harness.py", OWNER, snapshot, **fields)
    return {**jobs.receipt(job), "retry_of": previous["id"]}


def _directory(identifier):
    directory = jobs.job_directory(identifier)
    if not jobs.read_job(directory).get("coding_cli"):
        raise ValueError("Coding job was not found.")
    return directory


def local_review(directory):
    """Return a bounded local view. Cloud sync decides separately what to share."""
    directory = Path(directory)
    job = jobs.inspect_job(directory)
    jobs.maybe_export_verified_coding_trace(directory, job)
    summary = job.get("result") or job.get("detail") or job.get("progress") or ""
    patch = None
    patch_path = directory / "changes.patch"
    if patch_path.is_file() and not patch_path.is_symlink():
        with patch_path.open("rb") as source:
            data = source.read(MAX_PATCH_BYTES + 1)
        if len(data) <= MAX_PATCH_BYTES:
            patch = data.decode("utf-8", errors="replace") or None
        else:
            summary += "\nPatch exceeds the desktop preview limit; inspect changes.patch in the local job directory."
    result = {
        "id": job["id"], "provider": job["provider"],
        "title": (job.get("title") or job.get("task") or "Coding review").splitlines()[0][:120],
        "status": job["status"], "summary": summary[:32000],
        "checks": [{"command": check["command"], "status": check["status"]}
                   for check in job.get("verification", [])],
        "patch": patch,
    }
    if job.get("patch_sha256"):
        result.update(base=job["base"], patch_sha256=job["patch_sha256"],
                      acceptance=job.get("verification", []), verdict=job.get("verdict"))
    if job.get("progress"):
        result["progress"] = job["progress"][:500]
    return result


def list_jobs(args):
    """Return a bounded JSON listing of this account's coding jobs, newest first."""
    limit = max(1, min(200, args.limit))
    items = []
    for job in jobs.list_jobs(OWNER):
        if not job.get("coding_cli"):
            continue
        if args.status is not None and job.get("status") != args.status:
            continue
        item = {key: job.get(key) for key in ("id", "title", "repo", "provider", "model", "status")}
        if job.get("verdict") is not None:
            item["verdict"] = job["verdict"]
        if job.get("patch_sha256") is not None:
            item["patch_sha256"] = job["patch_sha256"]
        if job.get("updated") is not None:
            item["updated"] = job["updated"]
        items.append(item)
        if len(items) >= limit:
            break
    return {"jobs": items}


def apply_patch(directory, *, repo=None, check_only=False, allow_unapproved=False):
    """Apply a job's reviewed patch to its repository, verifying the digest and verdict first."""
    job = jobs.read_job(directory)
    patch_path = Path(directory) / "changes.patch"
    if not patch_path.is_file() or patch_path.is_symlink():
        raise ValueError("This job has no local changes.patch to apply.")
    digest = jobs.patch_digest(patch_path.read_bytes())
    if digest != job.get("patch_sha256"):
        raise ValueError("changes.patch no longer matches the recorded patch_sha256.")
    if not allow_unapproved and job.get("verdict") != "APPROVE":
        raise ValueError("This patch is not approved; pass --allow-unapproved to apply it anyway.")
    target_repo = Path(repo).expanduser() if repo else Path(job["repo"])
    if not target_repo.is_dir():
        raise ValueError("--repo must be an existing directory.")
    arguments = ["apply"] + (["--check"] if check_only else ["--3way"]) + ["--", str(patch_path)]
    try:
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(target_repo), *arguments],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=True)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or "").strip()
        raise ValueError(detail or "git apply failed.") from error
    return {"id": job["id"], "repo": str(target_repo), "applied": not check_only,
            "check_only": bool(check_only), "patch_sha256": job["patch_sha256"]}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["sync"]:
        from coding_sync import sync_command
        return sync_command(argv[1:])
    parser = argparse.ArgumentParser(prog="agent coding")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("inbox", help="List outstanding worker questions and recent human answers.")
    decide=commands.add_parser("decide", help="Decide a local worker environment request.")
    review = commands.add_parser("review-decision", help="Resolve a shared decision in its linked account.")
    for sub in (decide, review):
        for field in ("owner", "job", "action"):
            sub.add_argument("--" + field, required=True)
    decide.add_argument("--choice",choices=("approve","decline"),required=True)
    answer = commands.add_parser("answer", help="Read the worker question answer from standard input.")
    for field in ("owner", "job", "question"):
        answer.add_argument("--" + field, required=True)
    create = commands.add_parser("start", help="Create a detached coding job from a task and repository.")
    create.add_argument("--repo", required=True)
    create.add_argument("--provider", choices=PROVIDERS, required=True)
    create.add_argument("--model", help="Coding model ID for the selected provider.")
    create.add_argument("--task", required=True)
    create.add_argument("--verification", choices=VERIFICATION_LEVELS, help="Override coding verification effort")
    create.add_argument("--effort", choices=EFFORT_LEVELS, help="Reasoning effort for every supported stage")
    create.add_argument("--sync-decisions", action="store_true", help="Send blocked decisions to the linked company.")
    create.add_argument("--share-patch", action="store_true")
    create.add_argument("--plan", action="store_true", help="Run a separate planner before coding.")
    create.add_argument("--planner-model", nargs=2, metavar=("PROFILE", "MODEL"),
                        help="Run the planning stage with this provider and model.")
    create.add_argument("--reviewer-model", nargs=2, metavar=("PROFILE", "MODEL"),
                        help="Review the worker patch with this provider and model.")
    create.add_argument("--acceptance", action="append", nargs=2, default=[], metavar=("OUTCOME", "COMMAND"),
                        help="Verify a requirement with this command in the edited checkout.")
    create.add_argument("--check", action="append", default=[])
    create.add_argument("--bash", action=argparse.BooleanOptionalAction, default=True, help="Enable the worktree coding shell.")
    add_step_limit(create)
    SHOW_HELP = {
        "show": "Show a coding job's bounded local review including its saved patch.",
        "retry": "Retry a finished coding job as a new job preserving its pinned base.",
        "cancel": "Cancel an active coding job.",
        "steer": "Deliver guidance to a coding job while it runs.",
    }
    for name, help_text in SHOW_HELP.items():
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("id")
        if name == "steer":
            sub.add_argument("message")
    listing = commands.add_parser("list", help="List this account's coding jobs, newest first.")
    listing.add_argument("--status", help="Keep only jobs with this exact status.")
    listing.add_argument("--limit", type=int, default=20, help="Maximum jobs to return (default 20, clamped 1-200).")
    waiting = commands.add_parser("wait", help="Wait for a coding job to leave its active state, then review it.")
    waiting.add_argument("id")
    waiting.add_argument("--seconds", type=int, default=15, choices=range(0, 31),
                         help="Maximum wait in 0-30 second steps (default 15).")
    applying = commands.add_parser("apply", help="Apply a reviewed coding patch to its repository with git apply.")
    applying.add_argument("id")
    applying.add_argument("--repo", help="Apply against this checkout instead of the job's repository.")
    applying.add_argument("--check-only", action="store_true", help="Run git apply --check without changing files.")
    applying.add_argument("--allow-unapproved", action="store_true",
                          help="Apply even when the job lacks an APPROVE verdict.")
    # Actual sync arguments belong to coding_sync's parser, dispatched above.
    commands.add_parser("sync", help="Connect and deliver saved reviews; use coding sync --help")
    args = parser.parse_args(argv)
    try:
        if args.command == "inbox":
            result = worker_questions.inbox()
        elif args.command == "review-decision":
            result = worker_questions.decision_review(args.owner, args.job, args.action)
        elif args.command == "decide":
            result=worker_questions.decide(args.owner,args.job,args.action,args.choice)
        elif args.command == "answer":
            result = worker_questions.submit(args.owner, args.job, args.question, sys.stdin.read(4001))
        elif args.command == "start":
            sys.path.append(str(HERE / ".deps"))
            missing = [name for name in ("prompt_toolkit", "yaml") if importlib.util.find_spec(name) is None]
            if missing:
                raise ValueError("Install the harness dependencies before starting a coding job: "
                                 "uv pip install --python .venv/bin/python -r requirements.txt")
            result = start(args)
        elif args.command == "list":
            result = list_jobs(args)
        elif args.command == "wait":
            directory = _directory(args.id)
            jobs.wait_job(str(directory), args.seconds)
            result = local_review(directory)
            from coding_sync import review_state
            result["review_state"] = review_state(directory, jobs.read_job(directory))
        elif args.command == "apply":
            directory = _directory(args.id)
            result = apply_patch(directory, repo=args.repo, check_only=args.check_only,
                                 allow_unapproved=args.allow_unapproved)
        else:
            directory = _directory(args.id)
            if args.command == "retry":
                result = retry(directory)
            elif args.command == "steer":
                result = {"id": args.id, "guidance": jobs.steer_job(directory, args.message)}
            elif args.command == "cancel":
                job = jobs.cancel_job(directory)
                result = {"id": job["id"], "status": job["status"]}
            else:
                result = local_review(directory)
                from coding_sync import review_state
                result["review_state"] = review_state(directory, jobs.read_job(directory))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(json.dumps({"error": str(error)[:500]}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
