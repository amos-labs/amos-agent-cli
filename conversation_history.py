"""Saved conversation turns, terminal history views, and bounded model context."""
import re

from terminal import message_heading, user_block, wrap_display


INCOMPLETE = "The task is incomplete. Evidence collected:"


def answer_prose(text):
    """Hide a legacy appended checkpoint card while retaining standalone fallback reports."""
    while True:
        before, marker, card = text.rpartition("\n\nWork summary")
        if not marker or not before.strip() or not re.fullmatch(
            r"(?: · [^\n]*)?\nPaused · [^\n]*\n(?:[^\n]+\n)*Next · [^\n]*\nInput needed · [^\n]*", card
        ):
            return text
        text = re.sub(r"\n\nPlan step still open: [^\n]+$", "", before)


def request_text(message):
    content = message["content"]
    if content.startswith("Working directory: ") and "\n\n" in content:
        return content.split("\n\n", 1)[1]
    return content


def merge_attempt(user, answer, previous):
    attempts = [*previous.get("attempts", []), previous["content"]]
    return [user, {**answer, "attempts": attempts}]


def load_history(messages):
    # Older sessions appended a second exchange for a retry. Only coalesce
    # adjacent matching requests following the harness's own incomplete marker.
    history = []
    for index in range(0, len(messages), 2):
        pair = messages[index:index + 2]
        if (len(pair) == 2 and len(history) >= 2 and not pair[1].get("turn_id")
                and not history[-1].get("turn_id") and history[-1]["content"].startswith(INCOMPLETE)
                and request_text(pair[0]) == request_text(history[-2])):
            history[-2:] = merge_attempt(*pair, history[-1])
        else:
            history.extend(pair)
    return history


def pending_index(history, pending):
    if pending:
        for index in range(len(history) - 2, -1, -2):
            answer = history[index + 1]
            if pending.get("turn_id"):
                if pending["turn_id"] == answer.get("turn_id"):
                    return index
            elif not answer.get("turn_id") and request_text(history[index]) == pending["task"]:
                user = history[index]["content"]
                if not user.startswith("Working directory: ") or user.startswith(f"Working directory: {pending['repo']}\n\n"):
                    return index
    return None


def record_exchange(history, repo, task, content, pending, *, unfinished, resume):
    user = {"role": "user", "content": f"Working directory: {repo}\n\n{task}"}
    if pending and pending.get("subject_source"):
        user["subject_source"] = pending["subject_source"]
    if pending and pending.get("supersedes"):
        user["supersedes"] = pending["supersedes"]
    answer = {"role": "assistant", "content": content}
    if pending and pending.get("history_lookups"):
        answer["history_lookups"] = pending["history_lookups"]
    index = pending_index(history, pending) if resume else None
    if pending and "turn_id" in pending:
        answer["turn_id"] = pending["turn_id"]
    if unfinished:
        answer["unfinished"] = True
    if index is None:
        history.extend([user, answer])
    else:
        history[index:index + 2] = merge_attempt(user, answer, history[index + 1])


def excerpt(text, cap, marker):
    if cap == 0:
        return ""
    if len(text) <= cap:
        return text
    if cap < len(marker):
        marker = "…"
    available = cap - len(marker)
    tail = available // 3
    return text[:available - tail] + marker + (text[-tail:] if tail else "")


def recent_history(history, limit=6500, *, query="", lookup=False):
    """Prefer complete exchanges within the shared character budget."""
    if limit <= 0:
        return []
    pairs = []
    for i in range(0, len(history) - 1, 2):
        pair = [{"role": msg["role"], "content": answer_prose(msg["content"]) if msg["role"] == "assistant"
                 else msg["content"]} for msg in history[i:i + 2]]
        pairs.append((pair, sum(len(m["content"]) for m in pair)))

    def partial_pair(i, budget):
        user, reply = pairs[i][0]
        # Give unused space from a short message to its longer partner.
        user_cap = min(len(user["content"]), max(budget // 2, budget - len(reply["content"])))
        marker = (f"\n[Middle omitted. Read turn {i + 1} with conversation_lookup.]\n"
                  if lookup else "\n[Middle omitted.]\n")
        return [{"role": msg["role"], "content": excerpt(msg["content"], cap, marker)}
                for msg, cap in zip((user, reply), (user_cap, budget - user_cap))]

    selected = {}
    remaining = limit
    # Give recent discussion most of the window. Fill the rest with older
    # exchanges relevant to this request, then with the next most recent ones.
    terms = {w for w in re.findall(r"[\w@.-]+", query.casefold()) if len(w) >= 4}
    reserve = limit // 4 if terms and len(pairs) > 3 else 0
    for i in reversed(range(len(pairs))):
        pair, size = pairs[i]
        if selected and size > remaining - reserve:
            break
        if size > remaining:
            # The latest exchange alone exceeds the entire history window.
            selected[i] = partial_pair(i, remaining - reserve)
            remaining = reserve
            break
        selected[i] = pair
        remaining -= size
    if remaining and len(selected) < len(pairs):
        def rank(i):
            body = (request_text(history[i * 2]) + "\n" + history[i * 2 + 1]["content"]).casefold()
            return sum(term in body for term in terms), i
        ranked = sorted(set(range(len(pairs))) - selected.keys(), key=rank, reverse=True)
        for i in ranked:
            pair, size = pairs[i]
            if size <= remaining:
                selected[i] = pair
                remaining -= size
        # Use spare room for the most relevant omitted turn once all whole
        # exchanges that fit have been considered.
        for i in ranked:
            if remaining >= 160 and i not in selected:
                selected[i] = partial_pair(i, remaining)
                break
    return [message for i in sorted(selected) for message in selected[i]]


def history_view(history, argument="", pending=None, *, running=False, display=False):
    turns = list(zip(history[::2], history[1::2]))
    active = pending_index(history, pending)
    if pending and active is None:
        active = len(history)
        turns.append(({"content": pending["task"]}, {"content": "Checkpoint saved."}))
    count = len(turns)
    if not count:
        return "No saved exchanges."
    mode, _, query = argument.strip().partition(" ")
    if mode == "search" and query.strip():
        results = []
        needle = query.strip().casefold()
        for number, (user, reply) in enumerate(turns, 1):
            for text in (request_text(user), reply["content"], *reversed(reply.get("attempts", []))):
                pos = text.casefold().find(needle)
                if pos >= 0:
                    snippet = " ".join(text[max(0, pos - 40):pos + len(needle) + 90].split())
                    results.append(f"Turn {number} · {snippet}")
                    break
        return "\n".join(results) or "No matching turns."
    if not argument:
        start, end = max(1, count - 4), count
    elif argument == "all":
        start, end = 1, count
    elif match := re.fullmatch(r"(\d+)(?:-(\d+))?", argument):
        start, end = int(match[1]), int(match[2] or match[1])
        if not 1 <= start <= end <= count:
            raise ValueError(f"Choose turns between 1 and {count}.")
    else:
        raise ValueError("Use /history, /history N, /history N-M, /history all, or /history search TEXT.")
    def heading(label):
        return message_heading(label) if display else label

    lines = [f"Turns {start}–{end} of {count}"]
    for number in range(start, end + 1):
        user, reply = turns[number - 1]
        attempts = reply.get("attempts", [])
        labels = [f"Turn {number}"]
        if attempts:
            labels.append(f"{len(attempts) + 1} attempts")
        if active == (number - 1) * 2:
            labels.append("in progress" if running else "unfinished · /continue")
        elif reply.get("unfinished") or reply["content"].startswith(INCOMPLETE):
            labels.append("unfinished")
        task = pending["task"] if active == (number - 1) * 2 else request_text(user)
        lines.extend(["", " · ".join(labels), "", user_block(task) if display else "User\n" + task])
        if argument.isdecimal():
            for i, content in enumerate(attempts, 1):
                content = answer_prose(content)
                lines.extend(["", heading(f"Assistant · Attempt {i}"), wrap_display(content) if display else content])
        content = answer_prose(reply["content"])
        lines.extend(["", heading("Assistant"), wrap_display(content) if display else content])
    if not argument and start > 1:
        lines.append("\nUse /history N-M for older turns or /history search TEXT.")
    return "\n".join(lines)
