"""Parse the UPDATE form supported by format-preserving CSV saves."""

import re

_IGNORED = re.compile(r"(?:\s|--[^\r\n]*|/\*.*?\*/)*", re.DOTALL)
_IDENTIFIER = r'(?:"(?:[^"]|"")*"|[^\W\d]\w*)'
_VALUE = r"(?:'(?:[^']|'')*'|NULL\b)"
_TARGET = re.compile(rf"UPDATE\b{_IGNORED.pattern}({_IDENTIFIER})", re.IGNORECASE | re.DOTALL)
_ASSIGNMENT = re.compile(
    rf"({_IDENTIFIER}){_IGNORED.pattern}={_IGNORED.pattern}({_VALUE})", re.IGNORECASE | re.DOTALL
)
_WHERE = re.compile(r"WHERE\b", re.IGNORECASE)
_SET = re.compile(r"SET\b", re.IGNORECASE)


def _identifier(token):
    return token[1:-1].replace('""', '"') if token.startswith('"') else token


def target(sql: str) -> tuple[str, int] | None:
    match = _TARGET.match(sql, _IGNORED.match(sql).end())
    if match:
        return _identifier(match[1]), match.end()
    return None


def parse_update(sql, position, columns):
    """Return an exact key and the replacement values, resolved to column indexes."""
    example = "Use UPDATE t1 SET field = 'value', other = NULL WHERE id = '001';"

    def skip(position):
        return _IGNORED.match(sql, position).end()

    def assignment(position):
        match = _ASSIGNMENT.match(sql, skip(position))
        if not match:
            raise ValueError(example)
        name = _identifier(match[1])
        index = next(
            (i for i, column in enumerate(columns)
             if re.fullmatch(re.escape(name), column.name, re.IGNORECASE | re.ASCII)),
            None,
        )
        if index is None:
            raise ValueError(f"Unknown column {name!r}.")
        token = match[2]
        value = token[1:-1].replace("''", "'") if token.startswith("'") else None
        return index, value, skip(match.end())

    start = _SET.match(sql, skip(position))
    if not start:
        raise ValueError(example)
    position = start.end()
    changes = {}
    while True:
        index, value, position = assignment(position)
        if index in changes:
            raise ValueError(f"Column {columns[index].name!r} appears more than once in SET.")
        changes[index] = value
        if sql[position:position + 1] != ",":
            break
        position += 1

    where = _WHERE.match(sql, position)
    if not where:
        raise ValueError(example)
    key_column, key, position = assignment(where.end())
    if sql[position:position + 1] == ";":
        position = skip(position + 1)
    if position != len(sql) or not key:
        raise ValueError("Use one WHERE equality with a nonempty quoted key. " + example)
    return key_column, key, changes
