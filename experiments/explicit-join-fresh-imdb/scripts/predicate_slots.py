"""Split flat JOB predicates and replace the literals of simple scalar slots."""

from __future__ import annotations

from dataclasses import dataclass
import re


_TOKEN = re.compile(
    r"(?P<string>'(?:''|[^'])*')"
    r'|(?P<quoted_identifier>"(?:""|[^"])*")'
    r"|(?P<comment>--[^\n]*|/\*.*?\*/)"
    r"|(?P<identifier>[a-z_][a-z0-9_$]*)"
    r"|(?P<integer>[+-]?\d+)"
    r"|<=|>=|<>|!=|\S",
    re.IGNORECASE | re.DOTALL | re.ASCII,
)
_SINGLE = {"=", "!=", "<>", "<", "<=", ">", ">=", "LIKE", "NOT LIKE"}


def _tokens(sql):
    return (match for match in _TOKEN.finditer(sql) if match.lastgroup != "comment")


def split_where(sql):
    """Return the original prefix through WHERE and its top-level conjuncts."""
    depth = 0
    tokens = _tokens(sql)
    for token in tokens:
        word = token[0].upper()
        if word == "WHERE" and depth == 0:
            break
        depth += (word == "(") - (word == ")")
    else:
        raise ValueError("Expected a top-level WHERE clause")

    start = token.end()
    while start < len(sql) and sql[start].isspace():
        start += 1
    prefix = sql[:start]
    clauses = []
    between = False
    for token in tokens:
        word = token[0].upper()
        if depth == 0 and word == "BETWEEN":
            between = True
        elif depth == 0 and word == "AND":
            if between:
                between = False
            else:
                clauses.append(sql[start:token.start()].strip())
                start = token.end()
        depth += (word == "(") - (word == ")")
        if depth < 0:
            raise ValueError("Unbalanced WHERE parentheses")
    clauses.append(sql[start:].strip())
    if depth or between or not all(clauses):
        raise ValueError("Incomplete WHERE clause")
    return prefix, clauses


@dataclass(frozen=True)
class Slot:
    column: str
    op: str
    values: tuple[str | int, ...]
    clause: str
    spans: tuple[tuple[int, int], ...]

    def render(self, values, quote):
        """Replace only the matched literal tokens in the original clause."""
        values = tuple(values)
        if len(values) != len(self.spans):
            raise ValueError(f"{self.column} {self.op} expects {len(self.spans)} values")
        rendering = []
        offset = 0
        for (start, end), value in zip(self.spans, values):
            rendering.append(self.clause[offset:start])
            rendering.append(quote(value))
            offset = end
        rendering.append(self.clause[offset:])
        return "".join(rendering)


def parse_slot(clause):
    """Recognize a scalar comparison, BETWEEN, or an IN list on one column."""
    tokens = list(_tokens(clause))
    if tokens and tokens[-1][0] == ";":
        tokens.pop()
    while tokens and tokens[0][0] == "(" and tokens[-1][0] == ")":
        tokens = tokens[1:-1]
    if len(tokens) < 5 or tokens[1][0] != ".":
        return None
    if any(token.lastgroup != "identifier" for token in (tokens[0], tokens[2])):
        return None
    column = f"{tokens[0][0].lower()}.{tokens[2][0].lower()}"
    op = tokens[3][0].upper()
    args = tokens[4:]
    if op == "NOT" and args[0][0].upper() == "LIKE":
        op = "NOT LIKE"
        args = args[1:]

    if op in _SINGLE and len(args) == 1:
        literals = args
    elif op == "BETWEEN" and len(args) == 3 and args[1][0].upper() == "AND":
        literals = [args[0], args[2]]
    elif op == "IN" and len(args) >= 3 and args[0][0] == "(" and args[-1][0] == ")":
        members = args[1:-1]
        if len(members) % 2 == 0 or any(member[0] != "," for member in members[1::2]):
            return None
        literals = members[::2]
    else:
        return None

    values = []
    for literal in literals:
        if literal.lastgroup == "integer":
            values.append(int(literal[0]))
        elif literal.lastgroup == "string":
            values.append(literal[0][1:-1].replace("''", "'"))
        else:
            return None
    if op == "<>":
        op = "!="
    return Slot(column, op, tuple(values), clause, tuple(literal.span() for literal in literals))
