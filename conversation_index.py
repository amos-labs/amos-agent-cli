"""Rebuildable full-text index of named interactive conversations."""
from contextlib import closing, contextmanager
import json
import os
import re
import sqlite3
import sys

class ConversationIndex:
    def __init__(self, state):
        self.sessions = state / "sessions"
        self.path = state / "conversations.sqlite3"

    @contextmanager
    def database(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS chats(name TEXT PRIMARY KEY, archived INTEGER, stamp TEXT)")
                db.execute("""CREATE TABLE IF NOT EXISTS turns(
                    id INTEGER PRIMARY KEY, chat TEXT REFERENCES chats(name) ON DELETE CASCADE,
                    number INTEGER, body TEXT NOT NULL, UNIQUE(chat,number))""")
                db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(
                    body, content='turns', content_rowid='id')""")
                db.execute("""CREATE TRIGGER IF NOT EXISTS turn_added AFTER INSERT ON turns BEGIN
                    INSERT INTO words(rowid,body) VALUES(new.id,new.body); END""")
                db.execute("""CREATE TRIGGER IF NOT EXISTS turn_removed AFTER DELETE ON turns BEGIN
                    INSERT INTO words(words,rowid,body) VALUES('delete',old.id,old.body); END""")
                db.execute("""CREATE TRIGGER IF NOT EXISTS turn_changed AFTER UPDATE OF body ON turns BEGIN
                    INSERT INTO words(words,rowid,body) VALUES('delete',old.id,old.body);
                    INSERT INTO words(rowid,body) VALUES(new.id,new.body); END""")
                yield db
        except sqlite3.Error as error:
            raise ValueError(f"Conversation search database unavailable: {error}") from error

    def sync_chat(self, db, name):
        from conversation_history import load_history

        for archived in (False, True):
            folder = self.sessions / "archive" if archived else self.sessions
            path = folder / (name + ".json")
            if path.is_symlink() or folder.is_symlink():
                continue
            try:
                source = path.open(encoding="utf-8")
            except FileNotFoundError:
                continue
            with source:
                stat = os.fstat(source.fileno())
                stamp = f"{stat.st_ino}/{stat.st_mtime_ns}/{stat.st_ctime_ns}/{stat.st_size}"
                if db.execute("SELECT archived,stamp FROM chats WHERE name=?", (name,)).fetchone() == (archived, stamp):
                    return
                data = json.load(source)
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError(f"Unsupported conversation format for {name}.")
            if data.get("continuity"):
                db.execute("DELETE FROM chats WHERE name=?", (name,))
                return
            history = load_history(data["history"])
            db.execute("""INSERT INTO chats VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET
                       archived=excluded.archived, stamp=excluded.stamp""", (name, archived, stamp))
            for number, (user, reply) in enumerate(zip(history[::2], history[1::2]), 1):
                sections = ["User\n" + user["content"]]
                for attempt, text in enumerate(reply.get("attempts", []), 1):
                    sections.append(f"Assistant · earlier attempt {attempt}\n{text}")
                label = "Assistant · unfinished" if reply.get("unfinished") else "Assistant"
                sections.append(label + "\n" + reply["content"])
                db.execute("""INSERT INTO turns(chat,number,body) VALUES(?,?,?)
                           ON CONFLICT(chat,number) DO UPDATE SET body=excluded.body
                           WHERE turns.body<>excluded.body""", (name, number, "\n\n".join(sections)))
            db.execute("DELETE FROM turns WHERE chat=? AND number>?", (name, len(history) // 2))
            return
        db.execute("DELETE FROM chats WHERE name=?", (name,))

    def refresh(self, db):
        names = {row[0] for row in db.execute("SELECT name FROM chats")}
        for folder in (self.sessions, self.sessions / "archive"):
            names.update(path.stem for path in folder.glob("*.json") if path.is_file())
        for name in sorted(names):
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
                try:
                    self.sync_chat(db, name)
                except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                    # A damaged source must neither hide other chats nor return obsolete matches.
                    db.execute("DELETE FROM chats WHERE name=?", (name,))
                    print(f"Conversation search skipped unreadable session {name}.", file=sys.stderr)

    def saved(self, name):
        # JSON was committed first. A later search retries after any indexing failure.
        try:
            with self.database() as db:
                self.sync_chat(db, name)
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            print(f"Conversation saved. Search index update deferred ({type(error).__name__}).", file=sys.stderr)

    def candidates_in_chat(self, name, history, query):
        from conversation_history import request_text

        terms = list(dict.fromkeys(re.findall(r"[^\W_]+", query.casefold())))[:48]
        with self.database() as db:
            self.sync_chat(db, name)
            rows = db.execute("""SELECT number FROM words JOIN turns ON turns.id=words.rowid
                WHERE chat=? AND words MATCH ? ORDER BY rank,number DESC LIMIT 8""",
                (name, " OR ".join('"' + term + '"' for term in terms))).fetchall() if terms else []
        numbers = [number for (number,) in rows]
        previous = None
        for user in reversed(history[::2]):
            source = user.get("subject_source", "")
            number, _, role = source.partition("/")
            if number.isdecimal() and role in {"user", "assistant"} and 0 < int(number) <= len(history) // 2:
                previous = {"source": source, "operator_message": request_text(user)[:400]}
                if int(number) not in numbers:
                    numbers.append(int(number))
                break
        records = []
        for number in numbers:
            i = (number - 1) * 2
            if i + 1 >= len(history):
                continue
            for role, body in (("user", request_text(history[i])), ("assistant", history[i + 1]["content"])):
                records.append({"id": f"{number}/{role}", "topic": str(number), "author": role, "text": body[:550]})
        return {"scope": name, "query": query[:500], "matches": records, "last_user_selection": previous}

    def search_conversations(self, query):
        if not isinstance(query, str) or len(query) > 1000:
            raise ValueError("Supply up to 1000 characters of search terms.")
        tokens = list(dict.fromkeys(re.findall(r"[^\W_]+", query.casefold())))[:24]
        if not tokens:
            raise ValueError("Supply words or identifiers from the earlier discussion.")
        words = ['"' + token + '"' for token in tokens]
        with self.database() as db:
            self.refresh(db)
            sql = """SELECT chat,number,archived,snippet(words,0,'','','…',30)
                     FROM words JOIN turns ON turns.id=words.rowid JOIN chats ON chats.name=turns.chat
                     WHERE words MATCH ? ORDER BY rank,chat,number DESC LIMIT 8"""
            rows = db.execute(sql, (" AND ".join(words),)).fetchall()
            if not rows and len(words) > 1:
                rows = db.execute(sql, (" OR ".join(words),)).fetchall()
        return "\n".join(f"{chat} · turn {number}{' (archived)' if archived else ''} · "
                         + " ".join(snippet.split())[:400] for chat, number, archived, snippet in rows) or "No matching turns."

    def read_conversation_turn(self, conversation, turn, offset=0):
        if not isinstance(conversation, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", conversation):
            raise ValueError("Use a saved conversation name.")
        if type(turn) is not int or not 1 <= turn < 2**63 or type(offset) is not int or offset < 0:
            raise ValueError("Use a positive turn number and a nonnegative character offset.")
        with self.database() as db:
            self.sync_chat(db, conversation)
            row = db.execute("SELECT body FROM turns WHERE chat=? AND number=?", (conversation, turn)).fetchone()
        if row is None:
            raise ValueError("No saved turn with that conversation name and number.")
        body = row[0]
        if offset > len(body):
            raise ValueError("Choose an offset within the turn.")
        end = min(len(body), offset + 3000)
        hint = f"\n[Next offset: {end}]" if end < len(body) else ""
        return f"{conversation} · turn {turn}\n" + body[offset:end] + hint
