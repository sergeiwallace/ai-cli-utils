"""Which rows ``ai sessions list`` keeps: the ``-t``, ``-c``, ``-H`` and ``-n`` flags and the SQL-style
``-F/--sql-filter`` expression, parsed here into predicates and never evaluated as code.

Grammar and semantics: docs/designs/sessions-list-filters-and-columns.md.

Depends on: session_list_view.py
"""

import fnmatch
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from .session_list_view import ACTIVE, CLIENTS, FIELD_ALIASES, FIELDS, STATUSES, Row

Predicate = Callable[[Row], bool]

STATUS_GROUPS = ("active", "inactive")
CLIENT_KEYS = {
    "claude-code": ("claude", "cc", "c"),
    "codex": ("cx",),
    "antigravity": ("agy", "g"),
    "pi": ("p",),
}
CLIENT_ALIASES = {
    alias: "claude" if key == "claude-code" else key
    for key, aliases in CLIENT_KEYS.items()
    for alias in (key, *aliases)
} | {display.casefold(): family for family, display in CLIENTS.items()}
_CLIENT_CHOICES = "; ".join(f"{key} ({', '.join(aliases)})" for key, aliases in CLIENT_KEYS.items())
KEYWORDS = frozenset({"and", "or", "not", "in", "like", "escape"})
_UNORDERED = frozenset({"status", "client"})


class FilterError(ValueError):
    """A filter value or expression the list cannot use."""


def _status_matcher(value: str, source: str) -> Predicate:
    wanted = value.strip().casefold()
    if wanted == "active":
        return lambda row: row.status in ACTIVE
    if wanted == "inactive":
        return lambda row: row.status not in ACTIVE
    if wanted not in STATUSES:
        raise FilterError(
            f"{source}: unknown status {value.strip()!r}; statuses: {', '.join((*STATUSES, *STATUS_GROUPS))}"
        )
    return lambda row: row.status.casefold() == wanted


def _client_matcher(value: str, source: str) -> Predicate:
    family = CLIENT_ALIASES.get(value.strip().casefold())
    if family is None:
        raise FilterError(
            f"{source}: unknown client {value.strip()!r}; clients: {_CLIENT_CHOICES}, or the CLIENT column text"
        )
    display = CLIENTS[family]
    return lambda row: row.client == display


def _equals(field: str, value: str, source: str) -> Predicate:
    if field == "status":
        return _status_matcher(value, source)
    if field == "client":
        return _client_matcher(value, source)
    wanted = value.casefold()
    return lambda row: str(getattr(row, field)).casefold() == wanted


def _glob(field: str, pattern: str) -> Predicate:
    wanted = pattern.strip().casefold()
    return lambda row: fnmatch.fnmatchcase(str(getattr(row, field)).casefold(), wanted)


def _any(predicates: list[Predicate]) -> Predicate:
    return lambda row: any(predicate(row) for predicate in predicates)


def _all(predicates: list[Predicate]) -> Predicate:
    return lambda row: all(predicate(row) for predicate in predicates)


def _not(predicate: Predicate) -> Predicate:
    return lambda row: not predicate(row)


def flag_filter(field: str, values: Iterable[str], source: str) -> Predicate | None:
    """One flag's predicate: its repeated and comma-separated values ORed, or None when it has none."""
    items = [item.strip() for value in values for item in value.split(",") if item.strip()]
    if not items:
        return None
    if field in ("host", "name", "repo"):
        return _any([_glob(field, item) for item in items])
    return _any([_equals(field, item, source) for item in items])


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str
    position: int


_TOKEN = re.compile(
    r"""(?P<space>\s+)
    |(?P<string>'(?:[^']|'')*'|"(?:[^"]|"")*")
    |(?P<op><=|>=|<>|!=|==|=|<|>)
    |(?P<punct>[(),])
    |(?P<word>[A-Za-z0-9_.:*%@+/\-]+)""",
    re.VERBOSE,
)


def _tokens(text: str, source: str) -> list[_Token]:
    tokens = []
    index = 0
    while index < len(text):
        match = _TOKEN.match(text, index)
        if match is None:
            if text[index] in "'\"":
                raise FilterError(f"{source}: unterminated string starting at position {index + 1}")
            raise FilterError(f"{source}: unexpected character {text[index]!r} at position {index + 1}")
        kind = match.lastgroup or ""
        if kind == "string":
            quote = match.group()[0]
            tokens.append(_Token("string", match.group()[1:-1].replace(quote * 2, quote), index + 1))
        elif kind != "space":
            tokens.append(_Token(kind, match.group(), index + 1))
        index = match.end()
    tokens.append(_Token("end", "", len(text) + 1))
    return tokens


def _names(field: str, row: Row) -> list[str]:
    """Every name ``row`` answers to in ``field``: the shown text, plus the status group or the client aliases."""
    if field == "status":
        return [row.status, "active" if row.status in ACTIVE else "inactive"]
    if field == "client":
        return [name for name, family in CLIENT_ALIASES.items() if CLIENTS[family] == row.client] or [row.client]
    return [str(getattr(row, field))]


def _like(field: str, pattern: str, escape: str | None, source: str) -> Predicate:
    """SQL ``LIKE``: a pattern without wildcards matches as ``=`` does; one with them matches any of the row's names."""
    parts: list[str] = []
    literal: list[str] = []
    wild = False
    chars = iter(pattern)
    for char in chars:
        if escape is not None and char == escape:
            following = next(chars, None)
            if following is None:
                raise FilterError(f"{source}: LIKE pattern {pattern!r} ends with its ESCAPE character")
            parts.append(re.escape(following))
            literal.append(following)
        elif char in "%_":
            wild = True
            parts.append(".*" if char == "%" else ".")
        else:
            parts.append(re.escape(char))
            literal.append(char)
    if not wild:
        return _equals(field, "".join(literal), source)
    regex = re.compile("".join(parts), re.IGNORECASE | re.DOTALL)
    return lambda row: any(regex.fullmatch(name) is not None for name in _names(field, row))


def _ordering(field: str, op: str, value: str) -> Predicate:
    wanted = value.casefold()
    compare: Mapping[str, Callable[[str, str], bool]] = {
        "<": lambda a, b: a < b,
        "<=": lambda a, b: a <= b,
        ">": lambda a, b: a > b,
        ">=": lambda a, b: a >= b,
    }
    return lambda row: compare[op](str(getattr(row, field)).casefold(), wanted)


class _Parser:
    def __init__(self, text: str, source: str):
        self.source = source
        self.tokens = _tokens(text, source)
        self.index = 0

    def _peek(self) -> _Token:
        return self.tokens[self.index]

    def _next(self) -> _Token:
        token = self.tokens[self.index]
        self.index += 1
        return token

    def _keyword(self, word: str) -> bool:
        token = self._peek()
        if token.kind == "word" and token.text.casefold() == word:
            self.index += 1
            return True
        return False

    def _fail(self, expected: str) -> FilterError:
        token = self._peek()
        found = "the end" if token.kind == "end" else repr(token.text)
        return FilterError(f"{self.source}: expected {expected} at position {token.position}, found {found}")

    def _expect(self, text: str) -> None:
        if self._peek().text != text or self._peek().kind == "string":
            raise self._fail(repr(text))
        self.index += 1

    def parse(self) -> Predicate:
        predicate = self._or()
        token = self._peek()
        if token.kind != "end":
            raise FilterError(f"{self.source}: unexpected {token.text!r} at position {token.position}")
        return predicate

    def _or(self) -> Predicate:
        terms = [self._and()]
        while self._keyword("or"):
            terms.append(self._and())
        return terms[0] if len(terms) == 1 else _any(terms)

    def _and(self) -> Predicate:
        factors = [self._factor()]
        while self._keyword("and"):
            factors.append(self._factor())
        return factors[0] if len(factors) == 1 else _all(factors)

    def _factor(self) -> Predicate:
        if self._keyword("not"):
            return _not(self._factor())
        if self._peek().kind == "punct" and self._peek().text == "(":
            self.index += 1
            predicate = self._or()
            self._expect(")")
            return predicate
        return self._comparison()

    def _field(self) -> str:
        token = self._peek()
        if token.kind != "word" or token.text.casefold() in KEYWORDS:
            raise self._fail("a field name")
        name = token.text.casefold()
        field = FIELD_ALIASES.get(name, name)
        if field not in FIELDS:
            raise FilterError(
                f"{self.source}: unknown field {token.text!r} at position {token.position}; "
                f"fields: {', '.join((*FIELDS, *FIELD_ALIASES))}"
            )
        self.index += 1
        return field

    def _value(self) -> str:
        token = self._peek()
        if token.kind == "string" or (token.kind == "word" and token.text.casefold() not in KEYWORDS):
            self.index += 1
            return token.text
        raise self._fail("a value")

    def _comparison(self) -> Predicate:
        field = self._field()
        negate = self._keyword("not")
        if self._keyword("in"):
            self._expect("(")
            values = [self._value()]
            while self._peek().kind == "punct" and self._peek().text == ",":
                self.index += 1
                values.append(self._value())
            self._expect(")")
            predicate = _any([_equals(field, value, self.source) for value in values])
        elif self._keyword("like"):
            pattern = self._value()
            escape = None
            if self._keyword("escape"):
                token = self._peek()
                escape = self._value()
                if len(escape) != 1:
                    raise FilterError(
                        f"{self.source}: ESCAPE takes one character at position {token.position}, got {escape!r}"
                    )
            predicate = _like(field, pattern, escape, self.source)
        elif negate:
            raise self._fail("IN or LIKE after NOT")
        else:
            token = self._next()
            if token.kind != "op":
                self.index -= 1
                raise self._fail("a comparison operator")
            value = self._value()
            if token.text in ("=", "=="):
                predicate = _equals(field, value, self.source)
            elif token.text in ("!=", "<>"):
                predicate = _not(_equals(field, value, self.source))
            elif field in _UNORDERED:
                raise FilterError(
                    f"{self.source}: {field} supports =, !=, IN and LIKE, not {token.text} (position {token.position})"
                )
            else:
                predicate = _ordering(field, token.text, value)
        return _not(predicate) if negate else predicate


def parse_expression(text: str, source: str) -> Predicate | None:
    """The predicate of an SQL-style ``WHERE`` body, or None for an empty one."""
    if not text.strip():
        return None
    return _Parser(text, source).parse()


def build(flags: Mapping[str, tuple[str, Iterable[str]]], expression: str, source: str) -> Predicate | None:
    """Every filter in effect ANDed: each flag ``{field: (label, values)}`` and the expression."""
    predicates = [
        predicate
        for field, (label, values) in flags.items()
        if (predicate := flag_filter(field, values, label)) is not None
    ]
    parsed = parse_expression(expression, source)
    if parsed is not None:
        predicates.append(parsed)
    if not predicates:
        return None
    return predicates[0] if len(predicates) == 1 else _all(predicates)
