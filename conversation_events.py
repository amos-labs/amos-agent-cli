"""The local, scope-partitioned conversation journal and offline outbox."""

from contextlib import contextmanager, closing
from datetime import date, datetime, timezone
import fcntl
import hashlib
import json
import os
import re
import sqlite3
from time import time
from uuid import UUID, uuid4, uuid5

from state_paths import state_directory


def conversation_id(scope):
    key = "/".join(
        ("amos-continuity-v1", scope["kind"], scope.get("tenant_id", "local"), scope.get("user_id", "local"))
    )
    return str(UUID(bytes=hashlib.sha256(key.encode()).digest()[:16]))


@contextmanager
def database(scope):
    folder = state_directory() / "continuity"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / (conversation_id(scope) + ".sqlite3")
    os.close(os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600))
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, event TEXT, seq INTEGER, pending INTEGER)"
        )
        db.execute("CREATE INDEX IF NOT EXISTS event_amendments ON events(json_extract(event,'$.supersedes'))")
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(id UNINDEXED,body)")
        if not metadata(db, "device"):
            with os.fdopen(
                os.open(folder / "installation", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+"
            ) as device:
                fcntl.flock(device, fcntl.LOCK_EX)
                value = device.read()
                if not value:
                    value = str(uuid4())
                    device.write(value)
                    device.flush()
                    os.fsync(device.fileno())
                set_meta(db, "device", str(UUID(value)))
        yield db


def metadata(db, key, default=None):
    row = db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(value)))


def put(db, event, seq=None, pending=False):
    key = event["event_id"]
    if (
        event["kind"] in {"user", "assistant"}
        and db.execute(
            "SELECT 1 FROM events WHERE json_extract(event,'$.kind')='forget' AND json_extract(event,'$.target')=? LIMIT 1",
            (key,),
        ).fetchone()
    ):
        event = {k: v for k, v in event.items() if k != "text"} | {"kind": "forgotten"}
        pending = False
    old = db.execute("SELECT rowid,event FROM events WHERE id=?", (key,)).fetchone()
    if old and seq is not None:
        db.execute("UPDATE events SET seq=?,pending=0 WHERE id=?", (seq, key))
    if event["kind"] in {"forget", "forgotten"}:
        target = event.get("target") or key
        db.execute("DELETE FROM words WHERE id=?", (target,))
        db.execute(
            "UPDATE events SET event=json_remove(json_set(event,'$.kind','forgotten'),'$.text'),pending=0 WHERE id=?",
            (target,),
        )
    if old:
        return
    db.execute("INSERT INTO events VALUES(?,?,?,?)", (key, json.dumps(event), seq, int(pending)))
    if event["kind"] in {"user", "assistant"}:
        db.execute("INSERT INTO words VALUES(?,?)", (key, event["text"]))


def event_for(db, scope, topic, action, text="", *, target=None, event_id=None, turn=None):
    return {
        "event_id": event_id or str(uuid4()),
        "conversation_id": conversation_id(scope),
        "device_id": metadata(db, "device"),
        "topic_id": topic,
        "kind": action,
        "text": text,
        "target": target,
        "turn_id": turn,
        "created_at": int(time()),
    }


def capture(session, *, topic=None):
    from conversation_history import request_text

    scope = session.continuity
    with database(scope) as db:
        for user, reply in zip(session.history[::2], session.history[1::2]):
            turn = reply.setdefault("turn_id", uuid4().hex)
            for kind, body in (("user", request_text(user)), ("assistant", reply["content"])):
                if not body:
                    continue
                digest = hashlib.sha256(body.encode()).hexdigest() if kind == "assistant" else ""
                key = str(uuid5(UUID(conversation_id(scope)), turn + kind + digest))
                if db.execute("SELECT 1 FROM events WHERE id=?", (key,)).fetchone():
                    continue
                # Keep a bounded UTF-8 message on the wire. Long tool logs remain with their job.
                body = body.encode()[:45000].decode(errors="ignore")
                event = event_for(db, scope, topic or session.path.stem, kind, body, event_id=key, turn=turn)
                event["project"] = os.path.basename(session.repo or "")
                if kind == "user" and user.get("supersedes"):
                    event["supersedes"] = user["supersedes"]
                if kind == "assistant":
                    prior = db.execute(
                        "SELECT id FROM events WHERE json_extract(event,'$.kind')='assistant' AND json_extract(event,'$.turn_id')=? ORDER BY rowid DESC LIMIT 1",
                        (turn,),
                    ).fetchone()
                    if prior:
                        event["supersedes"] = prior[0]
                put(db, event, pending=bool(scope.get("origin")))


def permitted(db):
    if metadata(db, "unavailable"):
        raise ValueError(
            "Company history is unavailable until the linked membership and deletion feed resynchronize."
        )


def excerpts(
    scope,
    *,
    query=None,
    context=False,
    budget=6000,
    window="home",
    topic="",
    project="",
    after="",
    before="",
    job_id="",
    sources=None,
):
    from continuity_sync import open_scope

    open_scope(scope)
    with database(scope) as db:
        permitted(db)
        if job_id:
            work = json.loads(metadata(db, "work", "{}"))
            selected = {
                "worker_reports": [r for r in work.get("worker_reports", []) if r["job_id"] == job_id],
                "decisions": [r for r in work.get("decisions", []) if r["spec"]["job_id"] == job_id],
            }
            return json.dumps(selected, ensure_ascii=False)[:budget]
        start = int(metadata(db, "clear:" + window, 0)) if context else 0
        if query or topic or project or after or before:
            filters = []
            values = []
            for field, value in (("topic_id", topic), ("project", project)):
                if value:
                    filters.append(f"json_extract(event,'$.{field}')=?")
                    values.append(value)
            for bound, value in ((">=", after), ("<", before)):
                if value:
                    when = date.fromisoformat(value)
                    filters.append(f"json_extract(event,'$.created_at'){bound}?")
                    values.append(int(datetime(when.year, when.month, when.day, tzinfo=timezone.utc).timestamp()))
            terms = re.findall(r"\w+", query or "", re.UNICODE)[:16]
            if terms:
                filters.append("words MATCH ?")
                values.append(" OR ".join('"' + t + '"' for t in terms))
            if not filters:
                return ""
            if context:
                filters.append("events.rowid>?")
                values.append(start)
            order = "rank,events.rowid DESC" if terms else "events.rowid DESC"
            rows = db.execute(
                "SELECT event FROM words JOIN events ON words.id=events.id WHERE "
                + " AND ".join(filters)
                + " ORDER BY "
                + order
                + " LIMIT 12",
                values,
            )
        else:
            rows = db.execute(
                """SELECT event FROM events WHERE rowid>? AND json_extract(event,'$.kind') IN ('user','assistant')
                ORDER BY (seq IS NULL) DESC,seq DESC,rowid DESC LIMIT 80""",
                (start,),
            )
        lines = []
        included = set()
        superseded = set()
        for (raw,) in rows:
            e = json.loads(raw)
            if context and e["event_id"] in superseded:
                continue
            superseded.add(e.get("supersedes"))
            included.add(e["event_id"])
            observed = datetime.fromtimestamp(e.get("created_at") or 0, timezone.utc).date().isoformat()
            line = f"{observed} {e['kind']} [{e['event_id']}] {e.get('text', '')}"
            if sources is not None:
                sources.add(e["event_id"])
            if query:
                # Searching for old wording should also find explicit amendments, even if they use different words.
                amendments = db.execute(
                    """WITH RECURSIVE links(id) AS (
                      SELECT ? UNION SELECT events.id FROM events JOIN links
                      ON json_extract(events.event,'$.supersedes')=links.id
                      WHERE json_extract(events.event,'$.kind') IN ('user','assistant')
                    ) SELECT event FROM events JOIN links ON events.id=links.id
                    WHERE events.id<>? ORDER BY events.rowid DESC LIMIT 3""",
                    (e["event_id"], e["event_id"]),
                )
                for (raw_amendment,) in amendments:
                    amendment = json.loads(raw_amendment)
                    if sources is not None:
                        sources.add(amendment["event_id"])
                    line = (f"Later amendment [{amendment['event_id']}] {amendment['text'][:550]}\n" + line)
            remaining = budget - sum(map(len, lines))
            if remaining < 80:
                break
            lines.append(line[: min(2400, remaining)])
        text = "\n".join(lines if query else reversed(lines))
        if context and lines:
            # Extractive summaries are derived on read so a deletion cannot leave
            # a stale summary. Source IDs remain usable after model switches.
            older = db.execute(
                "SELECT event FROM events WHERE rowid>? AND json_extract(event,'$.kind') IN ('user','assistant') ORDER BY rowid DESC LIMIT 100",
                (start,),
            )
            samples = []
            for (raw,) in older:
                item = json.loads(raw)
                if item["event_id"] not in included | superseded:
                    samples.append((item["event_id"], item.get("text", "")[:110]))
                    if len(samples) == 3:
                        break
            if samples:
                prefix = (
                    "Earlier excerpts through "
                    + samples[0][0]
                    + ": "
                    + json.dumps(list(reversed(samples)), ensure_ascii=False)
                    + "\n"
                )
                text = prefix + text[-max(1, budget - len(prefix)) :]
        if context and (work := metadata(db, "work")):
            cap = min(2500, budget // 2)
            text = (
                "Last synchronized job reports and decision receipts: "
                + work[:cap]
                + "\n"
                + text[-(budget - cap) :]
            )
        return text[:budget]


def clear(scope, window="home"):
    with database(scope) as db:
        set_meta(db, "clear:" + window, db.execute("SELECT coalesce(max(rowid),0) FROM events").fetchone()[0])


def forget(scope, selector):
    from continuity_sync import open_scope

    open_scope(scope)
    with database(scope) as db:
        permitted(db)
        if selector == "all":
            rows = db.execute(
                "SELECT id FROM events WHERE json_extract(event,'$.kind') IN ('user','assistant')"
            ).fetchall()
        elif selector.startswith("topic "):
            rows = db.execute(
                "SELECT id FROM events WHERE json_extract(event,'$.topic_id')=? AND json_extract(event,'$.kind') IN ('user','assistant')",
                (selector[6:].strip(),),
            ).fetchall()
        elif selector.startswith("range "):
            names = selector.split()[1:]
            if len(names) != 2:
                raise ValueError("Use /forget range FIRST_EVENT_ID LAST_EVENT_ID.")
            rows = db.execute(
                "SELECT id FROM events WHERE rowid BETWEEN (SELECT rowid FROM events WHERE id=?) AND (SELECT rowid FROM events WHERE id=?) AND json_extract(event,'$.kind') IN ('user','assistant')",
                names,
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT id FROM events WHERE id=? AND json_extract(event,'$.kind') IN ('user','assistant')",
                (selector,),
            ).fetchall()
        if not rows:
            raise ValueError("Choose an event ID from /history or all for this scope.")
        for (key,) in rows:
            put(db, event_for(db, scope, "", "forget", target=key), pending=bool(scope.get("origin")))
        return len(rows)


def import_chat(destination, name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", name):
        raise ValueError("Choose one existing named conversation.")
    from session import Session

    root = state_directory() / "sessions"
    for folder in (root, root / "archive"):
        path = folder / (name + ".json")
        if path.is_file() and not path.is_symlink() and not folder.is_symlink():
            legacy = Session(path)
            if legacy.continuity:
                raise ValueError("This conversation already has an owning scope.")
            legacy.continuity = destination
            for number, reply in enumerate(legacy.history[1::2], 1):
                reply["turn_id"] = str(uuid5(UUID(conversation_id(destination)), f"legacy/{name}/{number}"))
            capture(legacy, topic="legacy:" + name)
            return len(legacy.history) // 2
    raise ValueError("No active or archived conversation with that name.")


def source(scope, event_id, offset=0):
    from continuity_sync import open_scope

    open_scope(scope)
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("Use a nonnegative character offset.")
    with database(scope) as db:
        permitted(db)
        row = db.execute(
            "SELECT event FROM events WHERE id=? AND json_extract(event,'$.kind') IN ('user','assistant')",
            (str(UUID(event_id)),),
        ).fetchone()
        if not row:
            raise ValueError("No visible source with that ID in this scope.")
        event = json.loads(row[0])
        return f"{event['kind']} · {event_id} · {event['topic_id']}\n" + event["text"][offset : offset + 3000]
