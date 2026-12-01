"""Source anchors and quote checks for audits of named files."""
import re

PATH = r"(?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]+"
SYMBOL = re.compile(r"(?P<symbol>[A-Za-z_$][\w$]*)\s*(?:\(\))?[`']?\s+in\s+[`']?(" + PATH + r")")
CONTROL_FLOW = re.compile(
    r"\b(?:throw|return|break)\b|\bthrowIfAborted\(|\bawait this\.requestResearchDirection\("
    r"|\bif \(guardReason\)|\brejected\w+\s*>=|\berror\.code\s*=|\}\s*catch\s*\("
)
SOURCE_LIMIT = 2 * 1024 * 1024


class SourceAudit:
    def __init__(self, path, text, symbol):
        self.path = path
        self.text = text
        self.lines = text.splitlines()
        self.symbol = symbol

    @classmethod
    def from_task(cls, task, resolve):
        if not re.search(r"\baudit\b", task, re.I):
            return None
        focus = SYMBOL.search(task)
        match = re.search(PATH, task)
        if not match:
            return None
        path = focus[2] if focus else match[0]
        try:
            source = resolve(path)
            if not source.is_file() or source.stat().st_size > SOURCE_LIMIT:
                return None
            return cls(path, source.read_text(encoding="utf-8"), focus["symbol"] if focus else None)
        except (OSError, ValueError):
            return None

    def anchors(self):
        first, last = 0, len(self.lines)
        if self.symbol:
            declaration = re.compile(r"^([ \t]*)(?:async\s+)?(?:function\s+|def\s+)?"
                                     + re.escape(self.symbol) + r"\s*\(")
            for index, line in enumerate(self.lines):
                match = declaration.match(line)
                if match:
                    first = index
                    indent = match[1]
                    # A sibling declaration can bound a method in indented classes.
                    sibling = re.compile(r"^" + re.escape(indent) + r"(?:async\s+)?"
                                         r"(?:function\s+|def\s+)?[A-Za-z_$][\w$]*\s*\(")
                    if indent:
                        last = next((i for i in range(index + 1, last) if sibling.match(self.lines[i])), last)
                    break
        selected = {first} if self.lines else set()
        for index in range(first, last):
            line = self.lines[index]
            if not line.lstrip().startswith(("//", "#", "*")) and CONTROL_FLOW.search(line):
                selected.update(range(max(first, index - 1), min(last, index + 1)))
        snippets = []
        size = 0
        for index in sorted(selected):
            entry = f"{index + 1}: {self.lines[index][:240]}"
            if size + len(entry) > 4700:
                snippets.append("[Additional matches omitted. Search the source for other paths.]")
                break
            snippets.append(entry)
            size += len(entry) + 1
        return f"{self.path}, candidate scope lines {first + 1}–{last}:\n" + "\n".join(snippets)

    def verify(self, answer):
        if re.search(r"\b(?:most common (?:trigger|cause|failure)|most likely in production|"
                     r"(?:more|less) frequent)\b", answer, re.I):
            return "Source alone cannot establish which failure is most frequent. Remove the frequency claim."
        if re.search(r"\b(?:exactly\s+(?:\d+|one|two|three|four|five)|"
                     r"\d+\s+distinct\s+(?:hard[- ]exit|exit|stopping))\b", answer, re.I):
            return "Describe the verified exit paths without claiming an exact total."
        locations = re.findall(re.escape(self.path) + r":(\d+)", answer)
        if not locations:
            return f"Cite the source as {self.path}:LINE for each finding."
        if any(not 1 <= int(line) <= len(self.lines) for line in locations):
            return "One or more cited line numbers do not exist in the file."
        for member in re.findall(r"`(this(?:(?:\?\.|\.)[A-Za-z_$][\w$]*)+)`", answer):
            if member not in self.text:
                return "An inline member expression does not occur in the file. Check the source."
        for function in re.findall(r"`([A-Za-z_$][\w$]*)\(\)`", answer):
            if not re.search(r"\b" + re.escape(function) + r"\s*\(", self.text):
                return "An inline function name does not occur in the file. Check the source."
        source = " ".join(self.text.split())
        for block in re.findall(r"(?ms)^\s*```[^\n]*\n(.*?)^\s*```[ \t]*$", answer):
            cursor = 0
            for segment in re.split(r"(?m)^\s*(?://\s*)?(?:\.\.\.|…)\s*$", block):
                quote = " ".join(segment.split())
                if not quote:
                    continue
                at = source.find(quote, cursor)
                if at < 0:
                    return "A fenced source quote does not occur in the file. Remove it or use the exact source."
                cursor = at + len(quote)
        return None
