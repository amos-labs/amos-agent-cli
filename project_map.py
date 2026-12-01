"""Build a bounded source map from visible files in the selected checkouts."""
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess

EXTENSIONS = set(".py .ts .tsx .js .jsx .mjs .rs .go .h .hpp .c .cpp .swift .kt .java .rb .qml".split())
DEFINITION = re.compile(
    r"^\s*(?:(?:export|default|public|private|pub|static|async|abstract|final|open|inline|sealed)\s+)*"
    r"(?:class|interface|enum|struct|trait|type|def|function|fn|func|const|let|object|protocol)\s+"
    r"(?:\([^)]*\)\s*)?([A-Za-z_$][\w$]*)")
WORD = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
STOP = {"with", "from", "that", "this", "where", "find", "which", "does", "what", "code",
        "file", "files", "return", "self", "class", "function", "import", "main", "index"}


@dataclass
class Entry:
    path: Path
    definitions: dict
    words: set
    score: int


def terms(value):
    return {word.casefold() for word in WORD.findall(value) if len(word) > 1 and word.casefold() not in STOP}


def collect(scope, query, exclusions):
    if not (scope.root / ".git").exists():
        return [], 0
    command = ["rg", "--files", "--null"]
    for extension in sorted(EXTENSIONS):
        command.extend(["--glob", "*" + extension])
    for excluded in exclusions:
        command.extend(["--glob", "!" + excluded])
    names = subprocess.run(command, cwd=scope.root, capture_output=True, timeout=10, check=False)
    if names.returncode not in (0, 1):
        raise ValueError("Could not enumerate the project files.")
    paths = [Path(name.decode(errors="surrogateescape")) for name in names.stdout.split(b"\0") if name]
    hits = set()
    if query:
        search = ["rg", "--files-with-matches", "--null", "--ignore-case", "--max-filesize", "192K",
                  *command[3:], "--", "|".join(re.escape(t) for t in sorted(query)), "."]
        result = subprocess.run(search, cwd=scope.root, capture_output=True, timeout=15)
        if result.returncode not in (0, 1):
            raise ValueError("Could not search the project for map candidates.")
        hits = {Path(n.decode(errors="surrogateescape")) for n in result.stdout.split(b"\0") if n}
    def priority(path):
        matches = sum(t in str(path).casefold() for t in query)
        return (-matches, path not in hits, str(path))
    entries = []
    budget = 12 * 1024 * 1024
    for path in sorted(paths, key=priority)[:500]:
        try:
            file = scope.path(str(path))
            size = file.stat().st_size
            if size > min(192 * 1024, budget):
                continue
            source = file.read_bytes().decode("utf-8")
        except (ValueError, OSError):
            continue
        budget -= size
        definitions = {}
        for line, content in enumerate(source.splitlines(), 1):
            if match := DEFINITION.match(content):
                definitions.setdefault(match[1], line)
        words = terms(source)
        named = {name.casefold() for name in definitions}
        score = 8 * len(named & query) + 4 * len(words & query) - priority(path)[0] * 6
        entries.append(Entry(file, definitions, words, score))
    return entries, len(paths)


def ranked_map(scopes, query, exclusions):
    if not isinstance(query, str) or len(query) > 350:
        raise ValueError("Use a symbol, module, or short task description of up to 350 characters.")
    keywords = set(sorted(terms(query))[:24])
    entries = []
    examined = []
    for scope in scopes:
        items, total = collect(scope, keywords, exclusions)
        entries.extend(items)
        examined.append(f"{scope.root}: indexed {len(items)}/{total} candidate files")
    owners = defaultdict(set)
    for index, item in enumerate(entries):
        for name in [item.path.stem, *item.definitions]:
            if len(name) >= 3 and name.casefold() not in STOP:
                owners[name.casefold()].add(index)
    neighbors = [set() for _ in entries]
    for index, item in enumerate(entries):
        for word in item.words & owners.keys():
            targets = owners[word]
            if len(targets) <= 3:
                for other in targets - {index}:
                    neighbors[index].add(other)
                    neighbors[other].add(index)
    def rank(i):
        connected = max((entries[j].score for j in neighbors[i]), default=0)
        return (-(entries[i].score + connected / 2 + min(5, len(neighbors[i]))), str(entries[i].path))
    ranks = [rank(i) for i in range(len(entries))]
    ordered = sorted(range(len(entries)), key=ranks.__getitem__)
    result = list(examined)
    for idx in ordered[:18]:
        item = entries[idx]
        names = sorted(item.definitions, key=lambda n: (n.casefold() not in keywords, item.definitions[n]))
        symbols = ", ".join(f"{n}:{item.definitions[n]}" for n in names[:6])
        nearby = sorted(neighbors[idx], key=ranks.__getitem__)[:2]
        links = ", ".join(str(entries[j].path) for j in nearby)
        row = f"{item.path}" + (f" — {symbols}" if symbols else "") + (f" | related: {links}" if links else "")
        if sum(len(line) + 1 for line in result) + len(row) > 6200:
            break
        result.append(row)
    return "\n".join(result)
