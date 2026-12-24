"""SQL parsing and static analysis — no AI needed for structural checks."""

import re

import sqlparse
from sqlparse.exceptions import SQLParseError

from src.core.sql_text import Scope, matching_parens, scopes, split_statements, unquote

_NAME = r"(?:\w+\s*\.\s*)*\w+"
# One entry of a FROM list: a table, a function call or a subquery, plus its alias
_FROM_ITEM = re.compile(
    rf"\s*(?:(?:ONLY|LATERAL)\s+)?(?:(?P<name>{_NAME})(?P<call>\s*\(\))?|\(\))"
    r"(?:\s+(?:AS\s+)?(?P<alias>\w+))?(?:\s*\(\))?\s*(?P<more>,)?",
    re.IGNORECASE,
)
_FROM_OR_JOIN = re.compile(r"\b(?:(?P<comparison>DISTINCT\s+)?FROM|JOIN)\b", re.IGNORECASE)
_UPDATE_TARGET = re.compile(rf"\bUPDATE\s+(?:ONLY\s+)?(?P<name>{_NAME})", re.IGNORECASE)
_CTE = re.compile(
    r"\b(?P<name>\w+)\s*(?:\(\)\s*)?\bAS\s*(?:(?:NOT\s+)?MATERIALIZED\s*)?\(\)", re.IGNORECASE
)
_CTE_OPENER = re.compile(r"\bAS(?:\s+(?:NOT\s+)?MATERIALIZED)?$", re.IGNORECASE)
_SET_OPERAND_OPENER = re.compile(r"(?:^|\b(?:UNION|ALL|EXCEPT|INTERSECT|MINUS))$", re.IGNORECASE)
_SELECT_STAR = re.compile(
    r"(?:\bSELECT\s+(?:(?:ALL|DISTINCT)\s+)?(?:ON\s*\(\)\s*)?(?:TOP\s*(?:\d+|\(\))\s*)?|,\s*)"
    r"(?:[^\W\d]\w*\.)*\*",
    re.IGNORECASE,
)
_WRITE_VERB = re.compile(r"\b(UPDATE|DELETE)\s+(?!(?:ON|OR|OF)\b)\w", re.IGNORECASE)
# "FOR UPDATE", "ON DELETE", "DO UPDATE", "AFTER INSERT OR UPDATE"... write nothing themselves
_NOT_A_WRITE = re.compile(r"\b(?:ON|FOR|KEY|DO|OR|OF|BEFORE|AFTER|GRANT|REVOKE)\s*$|,\s*$", re.IGNORECASE)
_WHERE_REGION = re.compile(
    r"\bWHERE\b.*?(?=\b(?:GROUP\s+BY|ORDER\s+BY|HAVING|LIMIT|OFFSET|FETCH|WINDOW|UNION"
    r"|EXCEPT|INTERSECT|RETURNING)\b|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_WRAPPING_FUNCTION = re.compile(
    r"\b(UPPER|LOWER|TRIM|CAST|CONVERT|YEAR|MONTH|DATEPART)\s*\(", re.IGNORECASE
)
# Words that can appear in a function's arguments without naming a column
_NOT_COLUMNS = re.compile(
    r"%\(\w+\)s|[:@%]\w+|\$\d+|\b\w+(?=\s*[('])|\bAS\s+\w+"
    r"|\b(?:NULL|TRUE|FALSE|CURRENT_DATE|CURRENT_TIME|CURRENT_TIMESTAMP|LOCALTIMESTAMP|SYSDATE"
    r"|SYSTIMESTAMP|INTERVAL|AT|WITH|WITHOUT|TIME|ZONE|PRECISION|VARYING|BOTH|LEADING|TRAILING|FROM)\b",
    re.IGNORECASE,
)
_CONVERT_TYPES = re.compile(
    r"\b(?:N?(?:VAR)?CHAR|TEXT|DATE|DATETIME2?|DATETIMEOFFSET|SMALLDATETIME|TIME|(?:BIG|SMALL|TINY)?INT"
    r"|SIGNED|UNSIGNED|INTEGER|DECIMAL|NUMERIC|FLOAT|REAL|MONEY|BIT|(?:VAR)?BINARY|JSON"
    r"|UNIQUEIDENTIFIER|USING|MAX)\b",
    re.IGNORECASE,
)


def format_sql(sql: str) -> str:
    """Pretty-print SQL for readability.

    sqlparse refuses very large statements (for example a huge IN list). Formatting
    is cosmetic, so those come back unchanged instead of failing the request.
    """
    try:
        return sqlparse.format(
            sql,
            reindent=True,
            keyword_case="upper",
            indent_width=2,
        )
    except SQLParseError:
        return sql


def _has(pattern: str, text: str) -> bool:
    """Whole-word, case-insensitive keyword test."""
    return re.search(rf"\b(?:{pattern})\b", text, re.IGNORECASE) is not None


def extract_tables(sql: str, db_type: str = "generic") -> list[str]:
    """Pull real table names from a query, in order of appearance.

    Names defined by a CTE are left out: they cannot be indexed.
    """
    tables: dict[str, None] = {}
    for original, masked in split_statements(sql, db_type):
        found = scopes(masked)
        ctes = _cte_names(original, found)
        for scope in found:
            tables.update(dict.fromkeys(_scope_tables(original, scope, ctes)))
    return list(tables)


def _cte_names(original: str, found: list[Scope]) -> set[str]:
    return {
        unquote(scope.source(original, *match.span("name"))).lower()
        for scope in found
        if scope.is_query and _has("WITH", scope.text)
        for match in _CTE.finditer(scope.text)
    }


def _scope_tables(original: str, scope: Scope, ctes: set[str]) -> list[str]:
    """Tables read or updated directly by one scope, not by its subqueries."""
    if not scope.is_query:  # e.g. EXTRACT(YEAR FROM created_at)
        return []

    tables: list[str] = []
    aliases: set[str] = set()

    def add(start: int, end: int) -> None:
        parts = [unquote(p) for p in _split_name(scope.source(original, start, end), scope.text[start:end])]
        if len(parts) > 1 or parts[0].lower() not in ctes:
            tables.append(parts[-1])

    for keyword in _FROM_OR_JOIN.finditer(scope.text):
        if keyword["comparison"]:  # a IS NOT DISTINCT FROM b
            continue
        pos = keyword.end()
        while item := _FROM_ITEM.match(scope.text, pos):
            if item["alias"]:
                aliases.add(item["alias"].lower())
            if item["name"] and not item["call"]:
                add(*item.span("name"))
            if not item["more"]:
                break
            pos = item.end()

    target = _UPDATE_TARGET.search(scope.text)
    if target and not _follows_non_write(scope.text, target.start()) and _has("SET", scope.text):
        if target["name"].lower() not in aliases:  # UPDATE u SET ... FROM users u
            add(*target.span("name"))
    return tables


def _split_name(name: str, masked: str) -> list[str]:
    """Split schema.table on the dots that are outside quotes."""
    dots = [-1, *(m.start() for m in re.finditer(r"\.", masked)), len(name)]
    return [name[a + 1 : b] for a, b in zip(dots, dots[1:])]


def detect_issues(sql: str, db_type: str = "generic") -> list[str]:
    """Flag common SQL anti-patterns without needing AI."""
    issues: dict[str, None] = {}  # ordered, and one entry per kind for a whole script
    for original, masked in split_statements(sql, db_type):
        issues.update(dict.fromkeys(_statement_issues(original, masked, db_type)))
    return list(issues)


def _statement_issues(original: str, masked: str, db_type: str) -> list[str]:
    issues = []
    found = scopes(masked)
    queries = [s for s in found if s.is_query]

    # SELECT * is almost always a bad idea in production; EXISTS (SELECT * ...) reads no columns
    if any(_SELECT_STAR.search(s.text) and not _has("EXISTS$", s.opener) for s in queries):
        issues.append("SELECT * pulls all columns — specify only what you need for better performance.")

    # Missing WHERE on UPDATE/DELETE is dangerous
    if any(_writes_every_row(s.text) for s in queries):
        issues.append("⚠️ UPDATE/DELETE without WHERE clause — this affects ALL rows.")

    # Nested subqueries can often be CTEs
    nested = [
        s for s in found
        if s.parent
        and re.match(r"\s*SELECT\b", s.text, re.IGNORECASE)
        and not _CTE_OPENER.search(s.opener)
        and not _SET_OPERAND_OPENER.search(s.opener)
    ]
    if len(nested) >= 2:
        issues.append("Multiple nested subqueries detected — consider using CTEs (WITH clause) for readability.")

    # LIKE with leading wildcard kills index usage
    if any(
        original.startswith("%", match.end())
        for match in re.finditer(r"\bI?LIKE\s*N?'", masked, re.IGNORECASE)
    ):
        issues.append("Leading wildcard in LIKE ('%...') prevents index usage — consider full-text search.")

    # ORDER BY without LIMIT on large result sets. ORDER BY in OVER (...) is not a result sort,
    # and Oracle limits a sorted subquery from the outside with ROWNUM.
    if not _has("ROWNUM", masked) and any(
        _sorts_result(s) and not _has("LIMIT|TOP|FETCH", s.text) for s in queries
    ):
        issues.append("ORDER BY without LIMIT/TOP — sorting large result sets is expensive without pagination.")

    # DISTINCT can mask join issues
    if any(_has(r"SELECT\s+DISTINCT", s.text) and _has("JOIN", s.text) for s in queries):
        issues.append("DISTINCT with JOIN often indicates a join producing duplicates — check join conditions.")

    # Functions around a column in WHERE prevent index usage
    func = _function_on_filtered_column(masked, found, db_type)
    if func:
        issues.append(f"Function in WHERE clause ({func}) prevents index usage — use computed columns or adjust filter logic.")

    return issues


def _sorts_result(scope: Scope) -> bool:
    return _has("SELECT", scope.text) and _has(r"ORDER\s+BY", scope.text)


def _writes_every_row(text: str) -> bool:
    """True if this scope has an UPDATE or DELETE that nothing restricts."""
    if _has("MERGE", text):  # rows are chosen by the ON condition
        return False
    last_set = _last("SET", text)
    last_filter = _last("WHERE|LIMIT|TOP", text)
    inner_join = _has("JOIN", text) and not _has("LEFT|RIGHT|FULL|CROSS", text)
    return not inner_join and any(
        match.start() > last_filter
        and (match[1].upper() == "DELETE" or match.start() < last_set)
        and not _follows_non_write(text, match.start())
        for match in _WRITE_VERB.finditer(text)
    )


def _last(pattern: str, text: str) -> int:
    """Offset of the last whole-word match, or -1."""
    return max((m.start() for m in re.finditer(rf"\b(?:{pattern})\b", text, re.IGNORECASE)), default=-1)


def _follows_non_write(text: str, pos: int) -> bool:
    return _NOT_A_WRITE.search(text[max(0, pos - 20) : pos]) is not None


def _function_on_filtered_column(masked: str, found: list[Scope], db_type: str) -> str | None:
    """Name the first function that wraps a column inside a WHERE clause."""
    parens = matching_parens(masked)
    regions: dict[int, list[tuple[int, int]]] = {}
    for scope in found:
        parent_regions = regions.get(id(scope.parent), [])
        if scope.parent and not scope.is_query and any(
            start <= scope.opened_at < end for start, end in parent_regions
        ):
            regions[id(scope)] = [(0, len(scope.text))]  # WHERE (a OR b)
        elif _has("FILTER$", scope.opener):  # COUNT(*) FILTER (WHERE ...) filters no rows
            regions[id(scope)] = []
        else:
            regions[id(scope)] = [m.span() for m in _WHERE_REGION.finditer(scope.text)]

        for call in _WRAPPING_FUNCTION.finditer(scope.text):
            if not any(start <= call.start() < end for start, end in regions[id(scope)]):
                continue
            opening = scope.offsets[call.end() - 1]
            args = masked[opening + 1 : parens.get(opening, len(masked))]
            if _wraps_column(call[1].upper(), args, db_type):
                return call[1].upper()
    return None


def _wraps_column(func: str, args: str, db_type: str) -> bool:
    """False for constants such as CAST('2024-01-01' AS date) or LOWER(:email)."""
    if db_type == "sqlserver" and (
        (func == "CAST" and _has(r"AS\s+DATE$", args.rstrip()))
        or (func == "CONVERT" and re.match(r"\s*DATE\s*,", args, re.IGNORECASE))
    ):
        return False  # SQL Server can still seek when a datetime is cast to date
    if func == "DATEPART":
        args = args.partition(",")[2]
    if func == "CONVERT":
        args = _CONVERT_TYPES.sub(" ", args)
    return re.search(r"\b[^\W\d]\w*", _NOT_COLUMNS.sub(" ", args)) is not None


def suggest_indexes(sql: str, db_type: str = "generic") -> list[str]:
    """Suggest indexes based on query structure."""
    filtered_tables: dict[str, None] = {}
    has_where = has_join = has_order = has_group = False

    for original, masked in split_statements(sql, db_type):
        found = scopes(masked)
        ctes = _cte_names(original, found)
        for scope in found:
            if not scope.is_query:
                continue
            has_join |= _has("JOIN", scope.text)
            has_order |= _sorts_result(scope)
            has_group |= _has(r"GROUP\s+BY", scope.text)
            if _has("WHERE", scope.text):
                has_where = True
                filtered_tables.update(dict.fromkeys(_scope_tables(original, scope, ctes)))

    suggestions = []

    # WHERE clause columns are prime index candidates
    if has_where:
        suggestions.append(f"Add indexes on columns used in WHERE clause for tables: {', '.join(filtered_tables) or 'detected tables'}")

    # JOIN columns need indexes
    if has_join:
        suggestions.append("Ensure indexes exist on all JOIN key columns — missing join indexes are the #1 cause of slow queries.")

    # ORDER BY columns benefit from indexes
    if has_order:
        suggestions.append("Consider composite indexes covering both WHERE and ORDER BY columns to avoid file sorts.")

    # GROUP BY columns
    if has_group:
        suggestions.append("GROUP BY columns benefit from indexes — consider covering indexes that include the grouped and aggregated columns.")

    return suggestions
