"""Read-only delivery receipts for a worker patch integrated by the orchestrator."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import quote

import jobs


def read(repo, command, *, env=None):
    try:
        result = subprocess.run(command, cwd=repo, env=env, capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=15, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def github(repo, path):
    raw = read(repo, ["gh", "api", "--hostname", "github.com", path])
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def contains_patch(repo, head, artifact):
    path = Path(artifact.get("patch") or "")
    if not path.is_file() or jobs.patch_digest(path.read_bytes()) != artifact.get("patch_sha256"):
        return False
    base = artifact.get("base") or ""
    if not re.fullmatch(r"[0-9a-f]{40,64}", base) or base == head:
        return False
    if read(repo, ["git", "merge-base", "--is-ancestor", base, head]) is None:
        return False
    with tempfile.TemporaryDirectory() as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index")}
        return (read(repo, ["git", "read-tree", head], env=env) is not None
                and read(repo, ["git", "apply", "--reverse", "--cached", "--check", "--", str(path.resolve())],
                         env=env) is not None)


def github_origin(repo):
    remote = read(repo, ["git", "remote", "get-url", "origin"]) or ""
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                         r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", remote)
    return "/".join(match.groups()) if match else None


def branch_pull_requests(repo, branch=""):
    repository = github_origin(repo)
    if not repository:
        raise ValueError("Choose a checkout with a GitHub origin.")
    branch = branch or read(repo, ["git", "symbolic-ref", "--quiet", "--short", "HEAD"])
    if not branch or read(repo, ["git", "check-ref-format", "refs/heads/" + branch]) is None:
        raise ValueError("Specify the feature branch to check.")
    owner = repository.split("/")[0]
    rows = github(repo, f"repos/{repository}/pulls?state=open&head={quote(owner + ':' + branch, safe='')}")
    target = f"{repository} (branch {branch})"
    if not isinstance(rows, list):
        return f"GitHub lookup failed for {target}. Open PR status is unverified."
    if not rows:
        return f"GitHub shows no open PR for {target}."
    return f"Open PRs on GitHub for {target}: " + ", ".join(row["html_url"] for row in rows)


def inspect(artifact, branch="", base_branch=""):
    repo = artifact["repo"]
    branch = branch or read(repo, ["git", "symbolic-ref", "--quiet", "--short", "HEAD"])
    receipt = {"branch": branch, "commit": None, "includes_patch": False, "pushed": None,
               "pr": None, "ci": "unverified"}
    if not branch or read(repo, ["git", "check-ref-format", "refs/heads/" + branch]) is None:
        return receipt
    head = read(repo, ["git", "rev-parse", "--verify", "refs/heads/" + branch + "^{commit}"])
    if not head:
        return receipt
    receipt.update(commit=head, includes_patch=contains_patch(repo, head, artifact))
    repository = github_origin(repo)
    if not repository or not receipt["includes_patch"]:
        return receipt
    owner, name = repository.split("/")
    endpoint = f"repos/{owner}/{name}"
    ref = github(repo, f"{endpoint}/git/ref/heads/{quote(branch, safe='/')}")
    if not isinstance(ref, dict) or not ref.get("object", {}).get("sha"):
        return receipt
    receipt["pushed"] = ref["object"]["sha"] == head
    if not receipt["pushed"]:
        return receipt
    pulls = github(repo, f"{endpoint}/pulls?state=open&head={quote(owner + ':' + branch, safe='')}"
                   + (f"&base={quote(base_branch, safe='')}" if base_branch else ""))
    if not isinstance(pulls, list):
        return receipt
    receipt["pr"] = ""
    for pr in pulls:
        source = pr["head"]
        if (source["sha"] == head and source["ref"] == branch and pr["state"] == "open"
                and source["repo"] and source["repo"]["full_name"].lower() == f"{owner}/{name}".lower()
                and (not base_branch or pr["base"]["ref"] == base_branch)):
            receipt["pr"] = pr["html_url"]
            break
    checks = github(repo, f"{endpoint}/commits/{head}/check-runs?per_page=100")
    statuses = github(repo, f"{endpoint}/commits/{head}/status?per_page=100")
    if not isinstance(checks, dict) or not isinstance(statuses, dict):
        return receipt
    runs = checks["check_runs"]
    if len(runs) != checks["total_count"] or len(statuses["statuses"]) != statuses["total_count"]:
        return receipt
    states = [r.get("conclusion") if r.get("status") == "completed" else "pending" for r in runs]
    states.extend(s["state"] for s in statuses["statuses"])
    if states:
        if all(s in {"success", "neutral", "skipped"} for s in states) and "success" in states:
            receipt["ci"] = "passed"
        elif any(s in {"failure", "error", "timed_out", "cancelled", "action_required", "startup_failure"} for s in states):
            receipt["ci"] = "failed"
        elif "pending" in states:
            receipt["ci"] = "pending"
    else:
        receipt["ci"] = "no checks reported"
    return receipt


def report(artifact, receipt):
    checks = artifact.get("verification", [])
    passed = sum(row["status"] == "passed" for row in checks)
    sha = receipt["commit"]
    lines = [f"Job {artifact['id']} · {artifact['status']} · {passed}/{len(checks)} worker checks passed",
             f"Review · {artifact.get('verdict') or 'unverified'}",
             f"Local branch · {receipt['branch'] or 'unknown'} · {sha or 'commit unverified'}",
             "Worker patch in commit · " + ("verified" if receipt["includes_patch"] else "unverified"),
             "Remote branch at this commit · " + {True: "verified", False: "different head", None: "unverified"}[receipt["pushed"]],
             "Open PR · " + ("none found for this head" if receipt["pr"] == "" else receipt["pr"] or "unverified"),
             f"CI · {receipt['ci']}"]
    if artifact.get("detail") and artifact["status"] != "completed":
        lines.append("Worker detail · " + artifact["detail"])
    if artifact.get("publication", "local") != "local":
        if not receipt["includes_patch"]:
            lines.append("Next · Verify the integrated patch on the assigned branch.")
        elif not receipt["pushed"]:
            lines.append("Next · Verify the remote head for the assigned branch.")
        elif artifact["publication"] in {"pr", "ci"} and not receipt["pr"]:
            lines.append("Next · Verify the open PR for this head and target branch.")
        elif artifact["publication"] == "ci" and receipt["ci"] != "passed":
            lines.append("Next · Inspect the CI results for this commit.")
    return "\n".join(lines)
