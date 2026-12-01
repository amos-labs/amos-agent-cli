"""One advisory response to a user-approved brief, using existing CLI sign-ins."""
import json
import os
import subprocess
import tempfile

GUIDE = ("Give at most 100 words of advice using only the supplied brief. Identify one discriminating "
         "check and what result would change your advice. Use no tools and take no actions.")


def consult(provider, brief):
    if set(brief) != {"goal", "evidence", "tried", "question"} or not all(
        isinstance(v, str) and 0 < len(v.strip()) <= 1200 for v in brief.values()
    ):
        raise ValueError("Supply four short nonempty fields, at most 1200 characters each.")
    prompt = json.dumps(brief, ensure_ascii=False)
    with tempfile.TemporaryDirectory() as directory:
        if provider == "opus":
            command = ["aws", "bedrock-runtime", "converse", "--region", os.getenv("AWS_REGION") or "us-east-1",
                       "--model-id", "us.anthropic.claude-opus-5-5", "--system", json.dumps([{"text": GUIDE}]),
                       "--messages", json.dumps([{"role": "user", "content": [{"text": prompt}]}]),
                       "--inference-config", '{"maxTokens":400}', "--output", "json", "--no-cli-pager"]
            payload = json.loads(subprocess.run(command, cwd=directory, capture_output=True, text=True,
                                                check=True, timeout=120).stdout)
            answer = "".join(x.get("text", "") for x in payload["output"]["message"]["content"])
        elif provider == "sol":
            command = ["codex", "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
                       "--skip-git-repo-check", "-s", "read-only", "-c", 'web_search="disabled"',
                       "-c", 'model_reasoning_effort="low"', "-m", "gpt-6.2-sol"]
            for feature in ("shell_tool", "unified_exec", "apps", "plugins", "multi_agent", "skill_search",
                            "tool_suggest"):
                command.extend(["--disable", feature])
            command.extend(["--json", "-"])
            result = subprocess.run(command, cwd=directory, input=GUIDE + "\n" + prompt,
                                    capture_output=True, text=True, timeout=120, check=True)
            events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
            items = [e.get("item", {}) for e in events if e.get("type") == "item.completed"]
            if (not any(e.get("type") == "turn.completed" for e in events)
                    or any(i.get("type") not in ("agent_message", "reasoning", "plan") for i in items)):
                raise ValueError("Coach did not return an advice-only response.")
            answer = next((i["text"] for i in reversed(items) if i.get("type") == "agent_message"), "")
        else:
            raise ValueError("Select sol or opus.")
    if not answer.strip():
        raise ValueError("Coach returned an empty response.")
    return answer[:2400]
