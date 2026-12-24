"""Database schema analyzer — parses CREATE TABLE statements and flags issues.

Detects indexing opportunities, normalization problems, and common
anti-patterns in database schema definitions without requiring a live
database connection or AI calls.
"""

import re
from dataclasses import dataclass, field
from typing import Optional

from src.core.sql_text import (
    mask_sql,
    matching_parens,
    scopes,
    split_statements,
    split_top_level,
    unquote,
)


@dataclass
class TableColumn:
    """Parsed column from a CREATE TABLE statement."""

    name: str
    data_type: str
    nullable: bool
    is_primary_key: bool
    is_unique: bool
    has_default: bool
    raw_definition: str


@dataclass
class TableDefinition:
    """Parsed CREATE TABLE with columns, constraints, and indexes."""

    name: str
    columns: list[TableColumn]
    primary_key: list[str]
    foreign_keys: list[dict]
    unique_constraints: list[list[str]]
    indexes: list[list[str]]
    raw_sql: str
    qualified_name: str = ""  # as written, including schema and quotes
    written_names: dict[str, str] = field(default_factory=dict)  # lowercase column -> as written


@dataclass
class SchemaIssue:
    """A single issue found during schema analysis."""

    table: str
    severity: str  # "warning" | "info" | "error"
    category: str  # "indexing" | "normalization" | "anti-pattern"
    message: str
    suggestion: str


_MAX_KEY_LENGTH = 5000  # keeps malformed scripts from being rescanned to the end
_NAME = r"(?:\w+\s*\.\s*)*#{0,2}\w+"
_CREATE_TABLE = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:GLOBAL|LOCAL|PRIVATE|TEMP|TEMPORARY|UNLOGGED)\s+){0,2}"
    rf"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>{_NAME})\s*\(",
    re.IGNORECASE,
)
_ALTER_TABLE = re.compile(
    rf"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?P<name>{_NAME})\s+(?=(?:WITH|ADD)\b)",
    re.IGNORECASE,
)
_ALTER_ADD = re.compile(r"\s*(?:WITH\s+(?:NO)?CHECK\s+)?ADD\s+", re.IGNORECASE)
_CREATE_INDEX = re.compile(
    r"\bCREATE\s+(?:UNIQUE\s+)?(?:(?:CLUSTERED|NONCLUSTERED)\s+)?INDEX\s+[^(;]{0,300}?"
    rf"\bON\s+(?:ONLY\s+)?(?P<name>{_NAME})\s*(?:USING\s+\w+\s*)?\(",
    re.IGNORECASE,
)
_CONSTRAINT_NAME = re.compile(
    r"\s*CONSTRAINT\s+(?:(?!(?:PRIMARY|FOREIGN|UNIQUE|CHECK)\b)\w+\s+)?", re.IGNORECASE
)
_KEY_CONSTRAINT = re.compile(
    r"\s*(?:(?P<kind>PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE)\b[^(]*"
    r"|(?P<index>INDEX|KEY)\b\s*\w*\s*(?:(?:UNIQUE|CLUSTERED|NONCLUSTERED)\s+|USING\s+\w+\s*)*)\(",
    re.IGNORECASE,
)
_OTHER_CONSTRAINT = re.compile(
    r"\s*(?:CHECK\s*\(|EXCLUDE\s*(?:\(|USING\b)|PERIOD\s+FOR\b|(?:FULLTEXT|SPATIAL)\s+(?:INDEX|KEY)\b)",
    re.IGNORECASE,
)
_REFERENCES = re.compile(rf"\bREFERENCES\s+(?P<table>{_NAME})\s*(?P<columns>\()?", re.IGNORECASE)
_COLUMN = re.compile(
    r"\s*(?P<name>\w+)\s+(?P<type>(?:\w+\s*\.\s*)*\w+(?:\s+(?:PRECISION|VARYING))?(?:\s*\([^)]*\))?)",
    re.IGNORECASE,
)
_KEY_PART = re.compile(r"\s*(\w+)\s*(?:\(\s*\d+\s*\))?\s*(?:\b(?:ASC|DESC)\b.*)?$", re.IGNORECASE | re.DOTALL)


def parse_create_tables(schema_sql: str, db_type: str = "generic") -> list[TableDefinition]:
    """Extract and parse all CREATE TABLE statements from raw SQL.

    Keys and indexes added later in the script by ALTER TABLE or CREATE INDEX
    (the way pg_dump and SSMS write them) are attached to their table.

    Args:
        schema_sql: Raw SQL containing one or more CREATE TABLE statements.
        db_type: Dialect, which decides how quotes and comments are read.

    Returns:
        List of parsed table definitions.
    """
    tables: list[TableDefinition] = []
    statements = split_statements(schema_sql, db_type)

    for sql, masked in statements:
        parens = matching_parens(masked)
        parsed_up_to = 0
        for match in _CREATE_TABLE.finditer(masked):
            opening = match.end() - 1
            closing = parens.get(opening)
            if closing is None or match.start() < parsed_up_to:
                continue
            parsed_up_to = closing

            body = masked[opening + 1 : closing]
            if re.match(r"\s*LIKE\s+\w", body, re.IGNORECASE):
                continue  # copies another table: nothing here to judge

            table = TableDefinition(
                name=_split_name(sql, masked, match.span("name"))[-1],
                columns=[],
                primary_key=[],
                foreign_keys=[],
                unique_constraints=[],
                indexes=[],
                raw_sql=sql[match.start() : closing + 1],
                qualified_name=sql[slice(*match.span("name"))],
            )
            for part, masked_part in split_top_level(sql[opening + 1 : closing], body):
                if not _parse_constraint(table, part, masked_part):
                    _parse_column(table, part, masked_part)
            tables.append(table)

    by_name: dict[str, list[tuple[list[str], TableDefinition]]] = {}
    for table in tables:
        written = table.qualified_name
        parts = [p.lower() for p in _split_name(written, mask_sql(written), (0, len(written)))]
        by_name.setdefault(parts[-1], []).append((parts, table))

    for sql, masked in statements:
        alters = list(_ALTER_TABLE.finditer(masked))
        ends = [m.start() for m in alters[1:]] + [len(masked)]
        for match, end in zip(alters, ends):
            table = _find_table(by_name, _split_name(sql, masked, match.span("name")))
            if table is None:
                continue
            for part, masked_part in split_top_level(sql[match.end() : end], masked[match.end() : end]):
                add = _ALTER_ADD.match(masked_part)
                start = add.end() if add else 0
                _parse_constraint(table, part[start:], masked_part[start:])

        for match in _CREATE_INDEX.finditer(masked):
            table = _find_table(by_name, _split_name(sql, masked, match.span("name")))
            if table is not None:
                table.indexes.append(_key_columns(table, sql, masked, match.end() - 1))

    for table in tables:
        key = {name.lower() for name in table.primary_key}
        for col in table.columns:
            if col.name.lower() in key:
                col.nullable = False
    return tables


def _split_name(sql: str, masked: str, span: tuple[int, int]) -> list[str]:
    """Split a possibly quoted schema.table name into its unquoted parts."""
    start, end = span
    dots = [start - 1, *(start + m.start() for m in re.finditer(r"\.", masked[start:end])), end]
    return [unquote(sql[a + 1 : b]) for a, b in zip(dots, dots[1:])]


def _find_table(
    by_name: dict[str, list[tuple[list[str], TableDefinition]]], name: list[str]
) -> Optional[TableDefinition]:
    """Find a table by name; a missing schema on either side matches any schema."""
    wanted = [part.lower() for part in name]
    for known, table in by_name.get(wanted[-1], []):
        shared = min(len(known), len(wanted))
        if known[-shared:] == wanted[-shared:]:
            return table
    return None


def _key_columns(table: TableDefinition, sql: str, masked: str, opening: int) -> list[str]:
    """Read the column list that starts at the "(" at offset ``opening``."""
    limit = opening + _MAX_KEY_LENGTH
    closing = matching_parens(masked[opening:limit]).get(0)
    end = min(limit, len(masked)) if closing is None else opening + closing
    columns = []
    for part, masked_part in split_top_level(sql[opening + 1 : end], masked[opening + 1 : end]):
        match = _KEY_PART.match(masked_part)
        if match:
            written = part[slice(*match.span(1))]
            columns.append(unquote(written))
            table.written_names.setdefault(columns[-1].lower(), written)
        else:  # an expression such as lower(email)
            columns.append(part.strip())
    return columns


def _parse_constraint(table: TableDefinition, sql: str, masked: str) -> bool:
    """Record a table-level key. Returns False if this is a column definition."""
    named = _CONSTRAINT_NAME.match(masked)
    if named:
        sql, masked = sql[named.end() :], masked[named.end() :]

    match = _KEY_CONSTRAINT.match(masked)
    if not match:
        return bool(named or _OTHER_CONSTRAINT.match(masked))

    kind = " ".join((match["kind"] or "INDEX").upper().split())
    if match["index"] and re.match(r"\s*(?:\d|\))", masked[match.end() :]):
        return False  # a column called "key" or "index", as in: key VARCHAR(50)

    columns = _key_columns(table, sql, masked, match.end() - 1)
    if kind == "PRIMARY KEY":
        table.primary_key = columns
    elif kind == "UNIQUE":
        table.unique_constraints.append(columns)
    elif kind == "FOREIGN KEY":
        _add_foreign_key(table, columns, sql, masked)
    else:
        table.indexes.append(columns)
    return True


def _add_foreign_key(table: TableDefinition, columns: list[str], sql: str, masked: str) -> None:
    match = _REFERENCES.search(masked)
    if not match:
        return
    ref_columns: list[str] = []
    if match["columns"]:
        listed = sql[match.end("columns") :].partition(")")[0]
        ref_columns = [unquote(c) for c in listed.split(",")]
    table.foreign_keys.append({
        "columns": columns,
        "ref_table": _split_name(sql, masked, match.span("table"))[-1],
        "ref_columns": ref_columns,
    })


def _parse_column(table: TableDefinition, sql: str, masked: str) -> None:
    """Parse one column definition, with its inline constraints, into the table."""
    match = _COLUMN.match(masked)
    if not match:
        return

    written = sql[slice(*match.span("name"))]
    name = unquote(written)
    table.written_names[name.lower()] = written
    data_type = re.sub(r"[\[\"`](\w+)[\]\"`]", r"\1", sql[slice(*match.span("type"))])

    # Only the column's own clauses: CHECK (x IS NOT NULL) does not make it NOT NULL
    constraints = scopes(masked[match.end() :])[0].text.upper()
    is_pk = re.search(r"\bPRIMARY\s+KEY\b", constraints) is not None
    if is_pk and name not in table.primary_key:
        table.primary_key.append(name)

    table.columns.append(
        TableColumn(
            name=name,
            data_type=" ".join(data_type.upper().split()),
            nullable=re.search(r"\bNOT\s+NULL\b", constraints) is None and not is_pk,
            is_primary_key=is_pk,
            is_unique=re.search(r"\bUNIQUE\b", constraints) is not None,
            has_default=re.search(r"\bDEFAULT\b", constraints) is not None,
            raw_definition=sql.strip(),
        )
    )
    if table.columns[-1].is_unique:
        table.unique_constraints.append([name])
    _add_foreign_key(table, [name], sql, masked)


_PRIMARY_KEY_EXAMPLES = {
    "postgresql": "`id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY`",
    "mysql": "`id BIGINT AUTO_INCREMENT PRIMARY KEY`",
    "sqlserver": "`id BIGINT IDENTITY(1,1) PRIMARY KEY`",
    "oracle": "`id NUMBER GENERATED ALWAYS AS IDENTITY PRIMARY KEY`",
}
_FLOAT_TYPES = {"FLOAT", "FLOAT4", "FLOAT8", "DOUBLE", "REAL", "BINARY_FLOAT", "BINARY_DOUBLE"}


def analyze_schema(tables: list[TableDefinition], db_type: str = "generic") -> list[SchemaIssue]:
    """Run all analysis checks across parsed tables.

    Args:
        tables: Parsed table definitions from parse_create_tables().
        db_type: Dialect the advice is for.

    Returns:
        List of issues found, sorted by severity.
    """
    issues: list[SchemaIssue] = []

    for table in tables:
        issues.extend(_check_missing_primary_key(table, db_type))
        issues.extend(_check_indexing_opportunities(table, db_type))
        issues.extend(_check_normalization(table))
        issues.extend(_check_anti_patterns(table, db_type))
        issues.extend(_check_foreign_key_indexes(table, db_type))
        issues.extend(_check_nullable_booleans(table, db_type))

    # Sort: error > warning > info
    severity_order = {"error": 0, "warning": 1, "info": 2}
    issues.sort(key=lambda i: severity_order.get(i.severity, 99))

    return issues


def _check_missing_primary_key(table: TableDefinition, db_type: str) -> list[SchemaIssue]:
    """Tables should have a primary key."""
    if not table.primary_key and not any(c.is_primary_key for c in table.columns):
        return [
            SchemaIssue(
                table=table.name,
                severity="error",
                category="anti-pattern",
                message="Table has no primary key defined.",
                suggestion="Add a primary key column (e.g., "
                + _PRIMARY_KEY_EXAMPLES.get(db_type, "`id SERIAL PRIMARY KEY` for PostgreSQL")
                + ").",
            )
        ]
    return []


def _has_index_for(table: TableDefinition, columns: list[str]) -> bool:
    """True if a key or index starts with these columns, in any order.

    An index only helps a lookup through its leading columns: PRIMARY KEY (a, b)
    does not serve a search on b alone.
    """
    wanted = {c.lower() for c in columns}
    keys = [table.primary_key, *table.unique_constraints, *table.indexes]
    return any({c.lower() for c in key[: len(wanted)]} == wanted for key in keys)


def _create_index(table: TableDefinition, columns: list[str]) -> str:
    """Build a CREATE INDEX statement that keeps the schema and quoting of the DDL."""
    name = re.sub(r"\W+", "_", "_".join(["idx", table.name, *columns]))
    written = ", ".join(table.written_names.get(c.lower(), c) for c in columns)
    return f"CREATE INDEX {name} ON {table.qualified_name or table.name}({written});"


def _check_indexing_opportunities(table: TableDefinition, db_type: str) -> list[SchemaIssue]:
    """Suggest indexes on foreign key columns and commonly filtered columns."""
    issues: list[SchemaIssue] = []

    fk_columns = {c.lower() for fk in table.foreign_keys for c in fk["columns"]}
    single_fks = dict.fromkeys(fk["columns"][0] for fk in table.foreign_keys if len(fk["columns"]) == 1)

    leading = {
        key[0].lower() for key in [table.primary_key, *table.unique_constraints, *table.indexes] if key
    }

    # InnoDB creates the index for a foreign key by itself; the others do not
    for fk_col in [] if db_type == "mysql" else single_fks:
        if fk_col.lower() not in leading:
            issues.append(
                SchemaIssue(
                    table=table.name,
                    severity="warning",
                    category="indexing",
                    message=f"Foreign key column `{fk_col}` has no index.",
                    suggestion=_create_index(table, [fk_col]),
                )
            )

    # Columns ending in _id, _at, _date are commonly queried — suggest indexes
    for col in table.columns:
        if col.name.lower() in fk_columns or col.name.lower() in leading:
            continue
        if col.name.lower().endswith(("_id", "_at", "_date")):
            issues.append(
                SchemaIssue(
                    table=table.name,
                    severity="info",
                    category="indexing",
                    message=f"Column `{col.name}` looks like a commonly queried field but has no index.",
                    suggestion=_create_index(table, [col.name]),
                )
            )

    return issues


def _check_normalization(table: TableDefinition) -> list[SchemaIssue]:
    """Flag potential normalization issues."""
    issues: list[SchemaIssue] = []

    # Too many columns might indicate a need to split the table
    if len(table.columns) > 20:
        issues.append(
            SchemaIssue(
                table=table.name,
                severity="warning",
                category="normalization",
                message=f"Table has {len(table.columns)} columns — consider splitting into related tables.",
                suggestion="Group related columns into separate tables linked by foreign keys.",
            )
        )

    # Repeated column name patterns (e.g., phone1, phone2, phone3)
    base_names: dict[str, int] = {}
    for col in table.columns:
        # Strip trailing digits
        base = re.sub(r"\d+$", "", col.name)
        base_names[base] = base_names.get(base, 0) + 1

    for base, count in base_names.items():
        if count >= 3 and base:
            issues.append(
                SchemaIssue(
                    table=table.name,
                    severity="warning",
                    category="normalization",
                    message=f"Repeated column pattern detected: `{base}*` ({count} occurrences).",
                    suggestion=f"Consider normalizing into a separate `{base}s` table with a foreign key back to `{table.name}`.",
                )
            )

    return issues


def _name_words(name: str) -> list[str]:
    """Split order_status, orderStatus or ORDER_STATUS into lowercase words."""
    return [w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", name)]


def _looks_like_enum(name: str) -> bool:
    return any(w in ("status", "type", "category", "role", "state") for w in _name_words(name))


def _looks_like_money(name: str) -> bool:
    words = _name_words(name)
    if any(w.endswith(("price", "amount", "cost", "balance", "salary")) for w in words):
        return True
    return bool(words) and words[-1].endswith("total")  # total_weight is not money


def _check_anti_patterns(table: TableDefinition, db_type: str) -> list[SchemaIssue]:
    """Detect common schema anti-patterns."""
    issues: list[SchemaIssue] = []

    for col in table.columns:
        dtype = col.data_type.upper()

        # TEXT/BLOB for status fields — should be ENUM or small VARCHAR
        if dtype in ("TEXT", "LONGTEXT", "CLOB") and _looks_like_enum(col.name):
            if db_type == "postgresql":  # TEXT and VARCHAR are stored the same way there
                advice = f"Constrain the values of `{col.name}` with a CHECK constraint, an ENUM type or a lookup table."
            elif db_type in ("sqlserver", "oracle"):  # no ENUM column type to suggest
                advice = f"Use a short VARCHAR with a CHECK constraint, or a lookup table, for `{col.name}`."
            else:
                advice = f"Use VARCHAR(50) or an ENUM type for `{col.name}` — TEXT is wasteful for constrained values."
            issues.append(
                SchemaIssue(
                    table=table.name,
                    severity="warning",
                    category="anti-pattern",
                    message=f"Column `{col.name}` uses {dtype} for what looks like an enum field.",
                    suggestion=advice,
                )
            )

        # VARCHAR(255) as default — often a sign of no thought given to limits
        if "VARCHAR(255)" in dtype and col.name.lower() not in ("email", "url", "path"):
            issues.append(
                SchemaIssue(
                    table=table.name,
                    severity="info",
                    category="anti-pattern",
                    message=f"Column `{col.name}` uses VARCHAR(255) — the 'I didn't think about it' default.",
                    suggestion=f"Set an appropriate max length for `{col.name}` based on actual data requirements.",
                )
            )

        # FLOAT/DOUBLE for monetary values
        if re.split(r"\W", dtype)[0] in _FLOAT_TYPES and _looks_like_money(col.name):
            issues.append(
                SchemaIssue(
                    table=table.name,
                    severity="error",
                    category="anti-pattern",
                    message=f"Column `{col.name}` uses {dtype} for monetary values — floating point causes rounding errors.",
                    suggestion=f"Use DECIMAL(10,2) or NUMERIC(10,2) for `{col.name}` to avoid precision loss.",
                )
            )

    return issues


def _check_foreign_key_indexes(table: TableDefinition, db_type: str) -> list[SchemaIssue]:
    """Suggest a matching index for composite foreign keys that have none."""
    issues: list[SchemaIssue] = []

    for fk in table.foreign_keys:
        if len(fk["columns"]) > 1 and db_type != "mysql" and not _has_index_for(table, fk["columns"]):
            issues.append(
                SchemaIssue(
                    table=table.name,
                    severity="info",
                    category="indexing",
                    message=f"Composite foreign key ({', '.join(fk['columns'])}) → {fk['ref_table']} — ensure a matching composite index exists.",
                    suggestion=_create_index(table, fk["columns"]),
                )
            )

    return issues


def _check_nullable_booleans(table: TableDefinition, db_type: str) -> list[SchemaIssue]:
    """Boolean columns should typically not be nullable (three-valued logic is confusing)."""
    issues: list[SchemaIssue] = []

    for col in table.columns:
        dtype = col.data_type.upper()
        is_boolean = dtype in ("BOOLEAN", "BOOL", "TINYINT(1)") or (dtype == "BIT" and db_type == "sqlserver")
        if is_boolean and col.nullable:
            issues.append(
                SchemaIssue(
                    table=table.name,
                    severity="warning",
                    category="anti-pattern",
                    message=f"Boolean column `{col.name}` is nullable — NULL introduces three-valued logic.",
                    suggestion=(
                        f"Add NOT NULL DEFAULT 0 to `{col.name}`."
                        if db_type == "sqlserver"
                        else f"Add NOT NULL DEFAULT false (or DEFAULT 0) to `{col.name}`."
                    ),
                )
            )

    return issues


def generate_summary(tables: list[TableDefinition], issues: list[SchemaIssue]) -> str:
    """Generate a human-readable summary of the schema analysis.

    Args:
        tables: Parsed table definitions.
        issues: Issues found during analysis.

    Returns:
        Markdown-formatted summary string.
    """
    error_count = sum(1 for i in issues if i.severity == "error")
    warning_count = sum(1 for i in issues if i.severity == "warning")
    info_count = sum(1 for i in issues if i.severity == "info")

    total_cols = sum(len(t.columns) for t in tables)
    total_fks = sum(len(t.foreign_keys) for t in tables)

    summary_parts = [
        f"Analyzed {len(tables)} table(s) with {total_cols} total columns and {total_fks} foreign key(s).",
    ]

    if not issues:
        summary_parts.append("No issues detected — schema looks clean!")
    else:
        summary_parts.append(
            f"Found {len(issues)} issue(s): {error_count} error(s), "
            f"{warning_count} warning(s), {info_count} informational."
        )

    return " ".join(summary_parts)
