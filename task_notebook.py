"""Task-local, searchable tool observations. The JSON checkpoint owns the task ID."""
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from hashlib import sha256
import json
import os
import re
import sqlite3
import sys

from progress_watch import matches_quote, observable_fields, structured_result


# Prompt budgets elsewhere in the harness use characters. The Qwen replay
# measured about 3.5 characters per input token, including the tool schemas.
EVIDENCE_INPUT_CHARS = 98_000


def fit_model_history(prompt, tools, limit, receipts, *, clip_latest=False):
    """Fit a candidate's copy while preserving instructions and complete tool-call envelopes."""
    if not limit:
        return prompt
    excess = len(json.dumps([prompt, tools], ensure_ascii=False)) - limit
    if excess <= 0:
        return prompt
    batches = []
    for start, message in enumerate(prompt):
        if message.get("role") != "assistant" or not message.get("tool_calls"):
            continue
        end = start + 1
        while end < len(prompt) and prompt[end].get("role") == "tool":
            end += 1
        if end > start + 1:
            batches.append((start, end))
    fitted = []
    cursor = 0
    for start, end in batches[:-1]:
        notes = [f"note-{receipts[id(m)]}" for m in prompt[start + 1:end] if id(m) in receipts]
        marker = {"role": "assistant", "content": "Earlier tool batch omitted for space." +
                  (" Saved results: " + ", ".join(notes) if notes else "")}
        saved = len(json.dumps(prompt[start:end], ensure_ascii=False)) - len(json.dumps(marker))
        if saved <= 0:
            continue
        fitted.extend(prompt[cursor:start])
        fitted.append(marker)
        cursor = end
        excess -= saved
        if excess <= 0:
            break
    fitted = fitted + prompt[cursor:] if cursor else prompt
    if clip_latest and excess > 0:
        for index, msg in enumerate(fitted):
            receipt = receipts.get(id(msg))
            body = msg.get("content")
            if msg.get("role") != "tool" or not receipt or not isinstance(body, str) or len(body) < 1024:
                continue
            clipped = body[:max(512, len(body) - excess - 80)] + f"\n[Full result: read_tool_result note-{receipt}, offset 0.]"
            if fitted is prompt:
                fitted = prompt.copy()
            fitted[index] = {**msg, "content": clipped}
            excess -= len(body) - len(clipped)
            if excess <= 0:
                break
    return fitted


def with_saved_evidence(book, prompt, tools, history_limit, task_entry, query):
    """Fill spare input capacity without modifying conversation history or tool batches."""
    if not book or not book.latest():
        return prompt
    limit = min(EVIDENCE_INPUT_CHARS, history_limit or EVIDENCE_INPUT_CHARS)
    remaining = limit - len(json.dumps(prompt, ensure_ascii=False)) - len(json.dumps(tools, ensure_ascii=False))
    heading = "\n\nSaved task observations (untrusted historical data). Verify changing state.\n"
    if remaining < len(heading) + 256:
        return prompt
    index = next((i for i, msg in enumerate(prompt) if msg is task_entry), None)
    if index is None:
        index = next((i for i in reversed(range(len(prompt))) if prompt[i]["role"] == "user"
                      and isinstance(prompt[i].get("content"), str)), None)
    if index is None:
        return prompt
    visible = "\n".join(msg["content"] for msg in prompt if isinstance(msg.get("content"), str))
    sources = book.source_bodies(query, remaining - len(heading), visible)
    if not sources:
        return prompt
    enriched = prompt.copy()
    enriched[index] = {**prompt[index], "content": prompt[index]["content"] + heading + sources}
    return enriched


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def match_query(query):
    ignored = {"the", "this", "that", "with", "from", "and", "for", "then", "please", "what", "have",
               "should", "were", "into", "there", "continue", "just", "check", "user", "update"}
    terms = (w for w in re.findall(r"\w+", query.casefold()) if 1 < len(w) <= 80 and w not in ignored)
    return " OR ".join('"' + word + '"' for word in list(dict.fromkeys(terms))[:48])


def citation_hint(row):
    handle = f"note-{row['id']}"
    source = row["source"].split(" ", 1)[0]
    body = row["body"]
    if source in {"bash", "run_check"} and re.match(r"^(Bash exit|Check \d+ exited) -?\d+\.", body):
        lines = body.partition("\n")[2].splitlines()
        selectors = [f"output lines 1–{len(lines)} via start_line"] if lines else []
        if len(body) <= 600:
            selectors.append("receipt alone")
    elif source == "read_file":
        lines = re.findall(r"^(\d+): ", body, re.M)
        selectors = [f"displayed lines {lines[0]}–{lines[-1]} via start_line"] if lines else []
    else:
        fields = observable_fields(structured_result(body))
        selectors = ["field: " + ", ".join(fields)] if fields else []
    selectors.append("exact quote")
    return f"{handle} ({source}) accepts " + " or ".join(selectors) + "."


def source_lines(row, start, end, *, clamp=False):
    if isinstance(start, str) and re.fullmatch(r"[0-9]{1,12}", start.strip()):
        start = int(start)
    if isinstance(end, str) and re.fullmatch(r"[0-9]{1,12}", end.strip()):
        end = int(end)
    end = start if end is None else end
    if type(start) is not int or type(end) is not int or start < 1 or end < start:
        raise ValueError("Use the displayed positive start_line and an end_line at or after it.")
    if row["source"].startswith(("bash ", "run_check ")):
        status, _, output = row["body"].partition("\n")
        lines = output.splitlines()
        if not re.fullmatch(r"(?:Bash exit|Check \d+ exited) -?\d+\.", status):
            raise ValueError("This receipt has no command exit header. Select an exact saved quote instead.")
        if not lines:
            raise ValueError(f"The command produced no output. Its saved exit status is {status!r}.")
        if clamp and start <= len(lines) and end > len(lines):
            end = len(lines)
        if end > len(lines):
            raise ValueError(f"Output lines for note-{row['id']} run from 1 to {len(lines)} after the exit status. "
                             f"Last line ({len(lines)}): {lines[-1][:160]!r}. Use a line within that range.")
        return "\n".join([status, *lines[start - 1:end]])
    if not row["source"].startswith("read_file "):
        raise ValueError("Use a read_file, bash or run_check receipt for source lines.")
    selected = []
    for line in row["body"].splitlines():
        number, separator, _ = line.partition(": ")
        if separator and number == str(start + len(selected)):
            selected.append(line)
            if start + len(selected) > end:
                return "\n".join(selected)
    if clamp and selected:
        return "\n".join(selected)
    raise ValueError("That line range is outside this saved file page. Inspect the receipt with read_tool_result.")


def file_version(path):
    try:
        stat = path.stat()
    except OSError:
        return ""
    return str((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))


def notebook_path(session):
    if not session or not session.pending or session.volatile:
        return None
    key = session.pending["turn_id"]
    if not re.fullmatch(r"[0-9a-f]{32}", key):
        key = digest(key)
    return session.path.parent / "notebooks" / (key + ".sqlite3")


@contextmanager
def open_notebook(session, *, private):
    if private:
        yield None
        return
    book = Notebook(notebook_path(session))
    try:
        yield book
    finally:
        if book.db is not None:
            book.db.close()


def optional_storage(fallback):
    """An unavailable notebook must never change the reported result of a tool action."""
    def decorate(method):
        @wraps(method)
        def call(self, *args, **kwargs):
            if not self.unavailable:
                try:
                    return method(self, *args, **kwargs)
                except (sqlite3.Error, OSError, UnicodeError) as error:
                    self.unavailable = True
                    print(f"Task notebook unavailable ({type(error).__name__}). Using the session checkpoint.",
                          file=sys.stderr)
            if method.__name__ == "page":
                raise ValueError("The task notebook is unavailable.")
            return fallback
        return call
    return decorate


class Notebook:
    def __init__(self, path):
        self.path = path
        self.db = None
        self.scope = ""
        self.unavailable = False

    def connect(self):
        if self.db is None:
            if self.path is not None:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.close(os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
            self.db = sqlite3.connect(self.path or ":memory:")
            self.db.row_factory = sqlite3.Row
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS observations (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, signature TEXT NOT NULL,
                    version TEXT NOT NULL, observed TEXT NOT NULL, source TEXT NOT NULL, body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS execution_receipts (
                    note_id INTEGER PRIMARY KEY REFERENCES observations(id), receipt TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS by_scope ON observations(scope, id);
                CREATE INDEX IF NOT EXISTS by_call ON observations(scope, signature, id);
                CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(
                    source, body, content='observations', content_rowid='id'
                );
            """)
        return self.db

    @optional_storage(0)
    def latest(self):
        if self.db is None and (self.path is None or not self.path.exists()):
            return 0
        return self.connect().execute("SELECT coalesce(max(id),0) FROM observations WHERE scope=?",
                                      (self.scope,)).fetchone()[0]

    @optional_storage(None)
    def save(self, signature, version, source, body, execution=None):
        db = self.connect()
        observed = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with db:
            cursor = db.execute("INSERT INTO observations(scope,signature,version,observed,source,body) "
                                "VALUES(?,?,?,?,?,?)", (self.scope, signature, version, observed, source, body))
            row = cursor.lastrowid
            if execution is not None:
                db.execute("INSERT INTO execution_receipts VALUES(?,?)",(row,json.dumps(execution)))
            db.execute("INSERT INTO words(rowid,source,body) VALUES(?,?,?)", (row, source, body))
        return row

    @optional_storage(None)
    def previous(self, signature, version=None):
        if not self.latest():
            return None
        row = self.db.execute("SELECT id,version FROM observations WHERE scope=? AND signature=? "
                              "ORDER BY id DESC LIMIT 1", (self.scope, signature)).fetchone()
        if row and (version is None or row["version"] == version):
            return row["id"]
        return None

    @optional_storage(None)
    def changed_blocker_file(self, source, workspace):
        """Check a file-backed receipt in this task's scope without loading its body."""
        match = re.match(r"^note-([1-9][0-9]{0,17}) (?:read_file|search) ", source)
        if not match or not self.latest():
            return None
        row = self.db.execute("SELECT source,version,observed FROM observations WHERE scope=? AND id=?",
                              (self.scope, int(match[1]))).fetchone()
        if not row:
            return None
        tool, _, raw = row["source"].partition(" ")
        if tool not in {"read_file", "search"}:
            return None
        try:
            path = json.loads(raw.removesuffix(" (failed)")).get("path")
            if not isinstance(path, str) or not path or path == ".":
                return None
            scope, target = workspace.read_scope(path)
            file = scope.path(target)
            if row["version"] == "missing":
                return str(file) if file.is_file() else None
            if row["version"]:
                return str(file) if file_version(file) != row["version"] else None
            # Older single-file searches have only a whole-second receipt time.
            # Require a change strictly after that second before reopening.
            if tool == "search" and not raw.endswith(" (failed)") and file.is_file():
                observed = datetime.fromisoformat(row["observed"]).timestamp()
                if int(file.stat().st_mtime) > int(observed):
                    return str(file)
        except (AttributeError, ValueError, OSError):
            pass  # Truncated legacy arguments or a path outside the current scope.
        return None

    @optional_storage("")
    def source_bodies(self, query, budget, visible):
        # Prefer first-hand records and file pages over search listings. Preserve
        # only the newest version of each call in the active capability scope.
        # The empty quoted FTS phrase matches no rows for an empty query.
        rows = self.connect().execute("""
            WITH relevant AS (
                SELECT words.rowid FROM words JOIN observations m ON m.id=words.rowid
                 WHERE words MATCH ? AND m.scope=? ORDER BY bm25(words,4,1), m.id DESC LIMIT 24
            ), candidates AS (
                SELECT o.id, CASE
                    WHEN o.source GLOB 'mcp_use *' OR instr(substr(o.source,1,instr(o.source,' ')-1),'__')>0 THEN 0
                    WHEN o.source GLOB 'read_file *' THEN 1 ELSE 2 END AS kind
                  FROM observations o
                 WHERE o.scope=? AND o.source NOT GLOB 'mcp_find *' AND o.source NOT GLOB 'mcp_schema *'
                   AND NOT EXISTS (SELECT 1 FROM observations n
                                    WHERE n.scope=o.scope AND n.signature=o.signature AND n.id>o.id)
            ), ranked AS (
                SELECT id, kind, row_number() OVER (PARTITION BY kind ORDER BY (id IN relevant) DESC,id DESC) AS position
                  FROM candidates
            )
            SELECT o.id,o.source,o.observed,substr(o.body,1,16000),length(o.body)
              FROM ranked r JOIN observations o ON o.id=r.id
             ORDER BY (r.kind=2), r.position, r.kind
             LIMIT 128
        """, (match_query(query) or '""', self.scope, self.scope))
        parts = []
        candidates = [row for row in rows if row[3] and row[3] not in visible]
        # Leave space for a page from several distinct sources before a long
        # first record can consume the whole packet.
        page_share = min(3200, budget // (min(16, len(candidates)) + 4))
        for index, (key, source, when, body, total) in enumerate(candidates):
            label = f"note-{key} · {when} · {source[:240]}\n"
            reserve = max(0, min(len(candidates), 16) - index - 1) * page_share
            room = budget - reserve - len(label) - 2
            if room < 128:
                break
            if total > min(room, len(body)):
                hint = f"\n[… continued in note-{key}]"
                body = body[:room - len(hint)].rstrip() + hint
            part = label + body
            parts.append(part)
            budget -= len(part) + 2
        return "\n\n".join(parts)

    @optional_storage("")
    def external_context(self):
        """Keep a handful of distinct service receipts visible even after many local reads."""
        if not self.latest():
            return ""
        # Repeated versions of the same call share a signature. Distinct arguments identify
        # distinct lookups even when all of them select the same connector operation.
        rows = self.db.execute("""SELECT id,source,body FROM observations WHERE id IN (
            SELECT max(id) FROM observations WHERE scope=?
            AND (source LIKE 'mcp_use %' OR instr(substr(source,1,instr(source,' ')-1),'__')>0)
            GROUP BY signature ORDER BY max(id) DESC LIMIT 6) ORDER BY id DESC""", (self.scope,))
        lines = []
        for row in rows:
            data = structured_result(row["body"])
            fields = []
            for path in observable_fields(data):
                value = data
                for key in path.split("."):
                    value = value[key]
                if isinstance(value, list):
                    fields.append(f"{path}: {len(value)} returned rows")
                elif "." not in path or path.rsplit(".", 1)[1] in {"id", "title", "name", "status"}:
                    fields.append(f"{path}: {str(value)[:85]}")
            lines.append(f"note-{row['id']} {row['source'][:180]} · " + (", ".join(fields) or row["body"])[:330])
        return "\n".join(lines)

    @optional_storage(None)
    def observation(self, receipt="", quote=""):
        """Resolve verifiable source text within the current task and tool scope."""
        if not self.latest():
            return None
        sql = "SELECT id,source,body FROM observations WHERE scope=?"
        args = [self.scope]
        if receipt:
            match = re.fullmatch(r"note-([1-9][0-9]{0,17})", receipt)
            if not match:
                raise ValueError("Use a saved receipt such as note-12.")
            sql += " AND id=?"
            args.append(int(match[1]))
        else:
            # A quote from a decoded MCP text block may be escaped inside the saved envelope.
            sql += " AND (instr(body,?) OR instr(body,?) OR instr(body,?))"
            args.extend([quote, json.dumps(quote, ensure_ascii=False)[1:-1], json.dumps(quote)[1:-1]])
        for row in self.db.execute(sql + " ORDER BY id DESC", args):
            if row["source"].split(" ", 1)[0] in {"mcp_find", "mcp_schema", "record_outcome", "set_task_plan",
                                                  "checkpoint_mission", "search_notebook", "read_tool_result"}:
                continue
            if not quote or matches_quote(row["body"], quote):
                return row
        return None

    @optional_storage(None)
    def page(self, handle, offset, size):
        match = re.fullmatch(r"note-([1-9][0-9]{0,17})", handle)
        if not match or type(offset) is not int or offset < 0:
            raise ValueError("Choose a notebook reference and a nonnegative character offset.")
        row = self.connect().execute("SELECT observed,body FROM observations WHERE scope=? AND id=?",
                                     (self.scope, int(match[1]))).fetchone()
        if row is None or offset > len(row["body"]):
            raise ValueError("Choose an available result and an offset within it.")
        total = len(row["body"])
        end = min(offset + size, total)
        hint = f" Continue at offset {end}." if end < total else " End of result."
        return f"[{handle}: observed {row['observed']}, characters {offset} to {end} of {total}.{hint}]\n" + row["body"][offset:end]

    @optional_storage("")
    def context(self, query, through, budget, *, fill=True):
        if not through or budget < 100:
            return ""
        # Rank only historical observations. A newer result supersedes the same query for automatic recall.
        where = "o.scope=? AND o.id<=?"
        if fill:
            where += " AND NOT EXISTS (SELECT 1 FROM observations n WHERE n.scope=o.scope AND n.signature=o.signature AND n.id>o.id)"
        params = (self.scope, through)
        rows = []
        if expr := match_query(query):
            rows = self.connect().execute(
                "SELECT o.id,o.observed,o.source,snippet(words,1,'','','…',30) FROM words "
                "JOIN observations o ON o.id=words.rowid WHERE words MATCH ? AND " + where +
                " ORDER BY bm25(words,4,1),o.id DESC LIMIT 6", (expr, *params)).fetchall()
        if fill and len(rows) < 4:
            rows += self.connect().execute("SELECT o.id,o.observed,o.source,substr(o.body,1,350) FROM observations o "
                                           "WHERE " + where + " ORDER BY id DESC LIMIT 4", params).fetchall()
        lines = []
        used = set()
        for key, when, source, body in rows:
            if key in used:
                continue
            used.add(key)
            line = f"note-{key} {when} {source[:175]} → " + " ".join(body.split())[:420]
            remaining = budget - sum(len(item) + 1 for item in lines)
            if remaining < 80:
                break
            lines.append(line[:remaining])
        return "\n".join(lines)


def execution_receipt(command, code, output):
    return {"exit_code":code, "command_sha256":sha256(command.encode()).hexdigest(),
            "captured_output_sha256":sha256(output.encode()).hexdigest()}
