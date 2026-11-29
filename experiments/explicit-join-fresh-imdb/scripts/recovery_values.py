"""Read bounded, deterministic candidate domains for a late JOB sampler."""

import random
import re


_IDENTIFIER = r"[a-z_][a-z0-9_]*"
_COLUMN = re.compile(rf"({_IDENTIFIER})\.({_IDENTIFIER})", re.ASCII | re.I)
_RELATION = re.compile(rf"\s*({_IDENTIFIER})\s+(?:AS\s+)?({_IDENTIFIER})\s*", re.ASCII | re.I)
_FROM = re.compile(r"\s*FROM\s+(.+)", re.ASCII | re.I | re.S)
_WINDOW_COUNT = 12
_WINDOW_SIZE = 128
_MAX_VALUES = 96


def domain_values(cursor, column, from_clause, seed):
    """Return up to 96 distinct observed values, without asserting query membership."""
    selected = _COLUMN.fullmatch(column)
    source = _FROM.fullmatch(from_clause)
    if selected is None or source is None:
        raise ValueError("Expected a qualified JOB column and a flat FROM list")
    alias, field = (value.lower() for value in selected.groups())
    tables = {}
    for part in source[1].split(","):
        relation = _RELATION.fullmatch(part)
        if relation is None:
            raise ValueError(f"Unsupported JOB relation {part!r}")
        table, relation_alias = (value.lower() for value in relation.groups())
        if relation_alias in tables:
            raise ValueError(f"Duplicate JOB relation alias {relation_alias!r}")
        tables[relation_alias] = table
    if alias not in tables:
        raise ValueError(f"Unknown JOB relation alias {alias!r}")

    table = tables[alias]
    # Sampling referenced keywords avoids unreferenced dimension keys and gives
    # common words more chances, without scanning the movie-level joins.
    keyword = (table, field) == ("keyword", "keyword")
    sample_table = "movie_keyword" if keyword else table
    sample_field = "keyword_id" if keyword else field
    cursor.execute(f'SELECT min(id), max(id) FROM "{sample_table}"')
    low, high = cursor.fetchone()
    if low is None:
        return []

    rng = random.Random(seed)
    span = high - low + 1
    if span <= _WINDOW_COUNT * _WINDOW_SIZE:
        anchors = range(low, high + 1, _WINDOW_SIZE)
    else:
        stride = span // _WINDOW_COUNT
        anchors = (low + section * stride + rng.randrange(stride - _WINDOW_SIZE + 1)
                   for section in range(_WINDOW_COUNT))
    windows = [(start, min(start + _WINDOW_SIZE - 1, high)) for start in anchors]

    sources = ", ".join(["(%s, %s)"] * len(windows))
    parameters = [bound for window in windows for bound in window]
    projection = 'keywords."keyword"' if keyword else 'draw.value'
    keyword_join = 'JOIN "keyword" keywords ON keywords.id = draw.value' if keyword else ''
    query = f'''
        SELECT {projection}
        FROM (VALUES {sources}) AS bounds(low_id, high_id)
        CROSS JOIN LATERAL (
            SELECT id, "{sample_field}" AS value
            FROM "{sample_table}"
            WHERE id BETWEEN bounds.low_id AND bounds.high_id
              AND "{sample_field}" IS NOT NULL
            ORDER BY id
        ) AS draw
        {keyword_join}
        ORDER BY bounds.low_id, draw.id
    '''
    cursor.execute(query, parameters)
    values = list(dict.fromkeys(value for (value,) in cursor.fetchall()
                                if isinstance(value, (str, int)) and value != ""))
    rng.shuffle(values)
    return values[:_MAX_VALUES]
