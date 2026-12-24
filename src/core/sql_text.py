"""Lexical helpers shared by the analyzers.

The checks are regex based, so they must only ever look at real SQL: a keyword
inside a comment, a string literal or a quoted identifier is not a keyword, and
a WHERE inside a subquery does not belong to the outer statement.
"""

import re
from dataclasses import dataclass, field
from typing import Iterator, Optional

_OPAQUE_START = re.compile(r"--|/\*|#|'|\"|`|\[|\$(?:[^\W\d]\w*)?\$")
_BATCH_SEPARATOR = re.compile(r";|^[ \t]*GO[ \t]*$", re.IGNORECASE | re.MULTILINE)
_CLOSERS = {"'": "'", '"': '"', "`": "`", "[": "]"}


def mask_sql(sql: str, db_type: str = "generic", comments_only: bool = False) -> str:
    """Blank out comments, literals and quoted identifiers, keeping every offset.

    Comments become spaces, string literals keep their quotes around spaces, and
    quoted identifiers become a run of underscores, so they still read as one name. With ``comments_only`` literals
    and quoted identifiers are kept.
    """
    out: list[str] = []
    pos = 0
    unterminated: set[str] = set()  # avoids rescanning to the end again and again

    while match := _OPAQUE_START.search(sql, pos):
        start, token = match.start(), match.group()
        previous = sql[start - 1] if start else ""
        out.append(sql[pos:start])
        end = -1

        if token == "--":
            newline = sql.find("\n", start)
            end = len(sql) if newline == -1 else newline
        elif token == "#":
            if db_type == "mysql":  # elsewhere: operator or #temp_table
                newline = sql.find("\n", start)
                end = len(sql) if newline == -1 else newline
        elif token == "/*":
            close = sql.find("*/", start + 2)
            end = len(sql) if close == -1 else close + 2
        elif token.startswith("$"):
            if not (previous.isalnum() or previous in ("_", "$")):
                close = sql.find(token, match.end())
                end = -1 if close == -1 else close + len(token)
        elif token not in unterminated:
            escapes = token == "'" and (
                db_type == "mysql"
                or (previous in ("e", "E") and not sql[max(0, start - 2) : start - 1].isalnum())
            )
            end = _closing_quote(sql, start + 1, _CLOSERS[token], escapes)
            if end == -1:
                unterminated.add(token)

        if end == -1:  # not an opaque region after all
            out.append(token)
            pos = match.end()
            continue

        length = end - start
        if comments_only and (token in _CLOSERS or token.startswith("$")):
            out.append(sql[start:end])
        elif token == "'" or token.startswith("$"):
            out.append("'" + " " * (length - 2) + "'")
        elif token in _CLOSERS:
            out.append("_" * length)
        else:
            out.append(" " * length)
        pos = end

    out.append(sql[pos:])
    return "".join(out)


def _closing_quote(sql: str, pos: int, closer: str, escapes: bool) -> int:
    """Return the offset just past the closing quote, or -1 if there is none."""
    while (close := sql.find(closer, pos)) != -1:
        if escapes:
            backslash = sql.find("\\", pos, close)
            if backslash != -1:
                pos = backslash + 2
                continue
        if sql.startswith(closer, close + 1):  # doubled quote is an escaped quote
            pos = close + 2
            continue
        return close + 1
    return -1


def split_statements(sql: str, db_type: str = "generic") -> list[tuple[str, str]]:
    """Split a script into (original, masked) statement pairs of equal length."""
    masked = mask_sql(sql, db_type)
    statements = []
    start = 0
    for end, following in [
        *((m.start(), m.end()) for m in _BATCH_SEPARATOR.finditer(masked)),
        (len(masked), len(masked)),
    ]:
        if masked[start:end].strip():
            statements.append((sql[start:end], masked[start:end]))
        start = following
    return statements


@dataclass
class Scope:
    """The text directly inside one pair of parentheses (or the whole statement).

    Nested parentheses are kept as an empty ``()`` so clauses of a subquery are
    never mistaken for clauses of the query around it. ``offsets`` maps each
    character of ``text`` back to the statement.
    """

    parent: Optional["Scope"] = None
    opened_at: int = 0  # index of "(" in parent.text
    chars: list[str] = field(default_factory=list)
    offsets: list[int] = field(default_factory=list)
    text: str = ""

    @property
    def opener(self) -> str:
        """The text just before the opening parenthesis."""
        if self.parent is None:
            return ""
        return self.parent.text[max(0, self.opened_at - 60) : self.opened_at].rstrip()

    def source(self, statement: str, start: int, end: int) -> str:
        """Return the original statement text behind ``text[start:end]``."""
        return statement[self.offsets[start] : self.offsets[end - 1] + 1]

    @property
    def is_query(self) -> bool:
        return self.parent is None or bool(
            re.match(r"\s*(?:SELECT|WITH|INSERT|UPDATE|DELETE|MERGE)\b", self.text, re.IGNORECASE)
        )


def scopes(masked: str) -> list[Scope]:
    """Break one masked statement into its parenthesis scopes, outermost first."""
    current = Scope()
    found = [current]
    for offset, char in enumerate(masked):
        if char == ")" and current.parent is not None:
            current = current.parent
        current.chars.append(char)
        current.offsets.append(offset)
        if char == "(":
            current = Scope(parent=current, opened_at=len(current.chars) - 1)
            found.append(current)
    for scope in found:
        scope.text = "".join(scope.chars)
    return found


def matching_parens(masked: str) -> dict[int, int]:
    """Map the offset of every balanced "(" to the offset of its ")"."""
    stack: list[int] = []
    pairs: dict[int, int] = {}
    for match in re.finditer(r"[()]", masked):
        if match.group() == "(":
            stack.append(match.start())
        elif stack:
            pairs[stack.pop()] = match.start()
    return pairs


def split_top_level(sql: str, masked: str) -> Iterator[tuple[str, str]]:
    """Split on commas outside parentheses, yielding (original, masked) pairs."""
    depth = start = 0
    for match in re.finditer(r"[(),]", masked):
        char = match.group()
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0:
            yield sql[start : match.start()], masked[start : match.start()]
            start = match.end()
    yield sql[start:], masked[start:]


def unquote(identifier: str) -> str:
    """Strip the quoting of one identifier: "x", `x` or [x]."""
    name = identifier.strip()
    if len(name) >= 2 and name[0] in _CLOSERS and name[-1] == _CLOSERS[name[0]]:
        closer = _CLOSERS[name[0]]
        return name[1:-1].replace(closer * 2, closer)
    return name
