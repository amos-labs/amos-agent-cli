"""Discover locally installed AMOS skill packages."""
import os
from pathlib import Path
import re

import yaml


BUNDLED = Path(__file__).resolve().parent / "skills"
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def keywords(value):
    common = {"the", "and", "for", "with", "this", "that", "from", "are", "can", "how", "use", "its", "into"}
    words = {word for word in re.findall(r"\w+", value.casefold()) if len(word) >= 3 and word not in common}
    return words | {word[:-1] for word in words if len(word) > 3 and word.endswith("s")}


class SkillCatalog:
    def __init__(self, roots=None):
        if roots is None:
            data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            roots = [Path.home() / ".codex/skills", BUNDLED, data_home / "coding-harness/skills"]
        self.entries = {}
        self.errors = []
        for root in roots:
            for path in sorted(root.glob("*/SKILL.md")):
                try:
                    with path.open(encoding="utf-8") as stream:
                        if stream.readline().strip() != "---":
                            raise ValueError("missing YAML frontmatter")
                        header = []
                        for line in stream:
                            if line.strip() == "---":
                                break
                            header.append(line)
                        else:
                            raise ValueError("unclosed frontmatter")
                    meta = yaml.safe_load("".join(header))
                    if not isinstance(meta, dict) or meta.get("name") != path.parent.name or not NAME.fullmatch(path.parent.name):
                        raise ValueError("name must match the lowercase hyphenated folder name")
                    description = meta.get("description")
                    if not isinstance(description, str) or not description.strip():
                        raise ValueError("missing description")
                    self.entries[path.parent.name] = (description.strip(), path.parent)
                except (OSError, UnicodeError, ValueError, yaml.YAMLError) as exc:
                    self.errors.append(f"{path}: {exc}")

    def matches(self, query):
        terms = keywords(query)
        scores = []
        for name, (description, _) in self.entries.items():
            words = keywords(description)
            score = 3 * len(terms.intersection(name.split("-"))) + len(terms & words)
            if not query.strip() or score:
                scores.append((-score, name))
        return [name for _, name in sorted(scores)]

    def describe(self, names):
        return "\n".join(f"{name} — {self.entries[name][0]}" for name in names if name in self.entries)

    def skill_search(self, query):
        if not isinstance(query, str):
            raise ValueError("Provide a text search query.")
        return self.describe(self.matches(query)) or "No matching installed skills."

    def skill_read(self, name, resource="SKILL.md", start_line=1):
        if name not in self.entries:
            raise ValueError("Unknown skill. Use skill_search to find installed packages.")
        root = self.entries[name][1].resolve()
        path = (root / resource).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Choose a file within the named skill package.")
        if type(start_line) is not int or start_line < 1:
            raise ValueError("Use a positive line number.")
        lines = path.read_text(encoding="utf-8").splitlines()
        page = []
        size = 0
        for line in lines[start_line - 1:]:
            if len(line) > 4800:
                raise ValueError("Skill resources must use lines of at most 4800 characters.")
            if size + len(line) > 5200:
                break
            page.append(line)
            size += len(line) + 1
        end = start_line + len(page)
        more = f"\n[Next start_line: {end}]" if end <= len(lines) else ""
        return f"Package directory: {root}\n" + "\n".join(page) + more
