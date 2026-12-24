"""Query comparison engine — diff two SQL queries structurally.

Compares an original and optimized query to show token counts,
structural differences, resolved issues, and estimated improvements.
"""

import re
from typing import Optional

from src.core.sql_analyzer import format_sql, detect_issues
from src.core.sql_text import mask_sql, scopes, split_statements


def count_tokens(sql: str) -> int:
    """Count meaningful tokens in a SQL query.

    Splits on whitespace and punctuation boundaries to approximate
    the number of logical tokens (keywords, identifiers, literals, operators).

    Args:
        sql: Raw SQL string.

    Returns:
        Token count.
    """
    # Normalize whitespace, then split on word boundaries and operators
    normalized = " ".join(sql.split())
    tokens = re.findall(r"[\w.]+|[^\s\w]", normalized)
    return len(tokens)


_CLAUSE = re.compile(
    r"\b(SELECT|FROM|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|OFFSET|FETCH|UNION(?:\s+ALL)?|EXCEPT|INTERSECT"
    r"|WITH|RETURNING|SET|VALUES|UPDATE|DELETE|INSERT\s+INTO"
    r"|(?:NATURAL\s+)?(?:(?:INNER|CROSS|(?:LEFT|RIGHT|FULL)(?:\s+OUTER)?)\s+)?JOIN)\b",
    re.IGNORECASE,
)


def extract_clauses(sql: str, db_type: str = "generic") -> dict[str, Optional[str]]:
    """Extract the clauses of the outer query.

    Subqueries stay part of the clause they are in. A clause that occurs more
    than once, such as JOIN, has its contents joined with "; ".

    Args:
        sql: Raw SQL string.
        db_type: Dialect, which decides how quotes and comments are read.

    Returns:
        Dict mapping clause names to their content, or None if empty.
    """
    clauses: dict[str, Optional[str]] = {}
    for original, masked in split_statements(sql, db_type):
        outer = scopes(masked)[0]
        code = mask_sql(original, db_type, comments_only=True)
        found = list(_CLAUSE.finditer(outer.text))
        ends = [outer.offsets[m.start()] for m in found[1:]] + [len(code)]
        for match, end in zip(found, ends):
            name = " ".join(match[1].upper().split()).replace(" OUTER", "")
            start = outer.offsets[match.end() - 1] + 1
            content = " ".join(code[start:end].split()).rstrip(",;")
            clauses[name] = "; ".join(filter(None, [clauses.get(name), content])) or None
    return clauses


def compute_structural_diff(
    original: str, optimized: str, db_type: str = "generic"
) -> dict[str, list[str]]:
    """Compare the structural clauses of two queries.

    Args:
        original: The original SQL query.
        optimized: The optimized SQL query.

    Returns:
        Dict with 'added', 'removed', and 'modified' clause lists.
    """
    orig_clauses = extract_clauses(original, db_type)
    opt_clauses = extract_clauses(optimized, db_type)

    all_keys = set(orig_clauses.keys()) | set(opt_clauses.keys())

    added: list[str] = []
    removed: list[str] = []
    modified: list[str] = []

    for key in sorted(all_keys):
        if key not in orig_clauses:
            added.append(f"{key} clause added")
        elif key not in opt_clauses:
            removed.append(f"{key} clause removed")
        elif orig_clauses[key] != opt_clauses[key]:
            modified.append(f"{key} clause modified")

    return {"added": added, "removed": removed, "modified": modified}


def estimate_improvement(
    original_issues: list[str],
    optimized_issues: list[str],
    token_reduction_pct: float,
) -> str:
    """Generate a human-readable improvement estimate.

    Args:
        original_issues: Issues in the original query.
        optimized_issues: Issues in the optimized query.
        token_reduction_pct: Percentage reduction in tokens.

    Returns:
        Human-readable improvement description.
    """
    resolved_count = len(original_issues) - len(
        [i for i in original_issues if i in optimized_issues]
    )

    parts: list[str] = []

    if resolved_count > 0:
        parts.append(f"{resolved_count} issue(s) resolved")

    if token_reduction_pct > 20:
        parts.append("significant query simplification")
    elif token_reduction_pct > 5:
        parts.append("moderate query simplification")
    elif token_reduction_pct < -10:
        parts.append("query expanded (may add clarity or features)")

    new_issues = [i for i in optimized_issues if i not in original_issues]
    if new_issues:
        parts.append(f"{len(new_issues)} new issue(s) introduced")

    if not parts:
        return "Minimal structural changes — review the optimized query for semantic improvements."

    return "; ".join(parts) + "."


def compare_queries(original: str, optimized: str, db_type: str = "generic") -> dict:
    """Full comparison of original vs optimized query.

    Args:
        original: The original SQL query.
        optimized: The optimized SQL query.
        db_type: Dialect of both queries.

    Returns:
        Complete comparison result dict matching QueryComparisonResponse.
    """
    original_formatted = format_sql(original)
    optimized_formatted = format_sql(optimized)

    orig_tokens = count_tokens(original)
    opt_tokens = count_tokens(optimized)

    if orig_tokens > 0:
        token_reduction_pct = round(
            ((orig_tokens - opt_tokens) / orig_tokens) * 100, 2
        )
    else:
        token_reduction_pct = 0.0

    original_issues = detect_issues(original, db_type)
    optimized_issues = detect_issues(optimized, db_type)

    issues_resolved = [i for i in original_issues if i not in optimized_issues]
    issues_remaining = [i for i in original_issues if i in optimized_issues]
    new_issues = [i for i in optimized_issues if i not in original_issues]

    structural = compute_structural_diff(original, optimized, db_type)
    improvement = estimate_improvement(
        original_issues, optimized_issues, token_reduction_pct
    )

    return {
        "original_formatted": original_formatted,
        "optimized_formatted": optimized_formatted,
        "original_token_count": orig_tokens,
        "optimized_token_count": opt_tokens,
        "token_reduction_pct": token_reduction_pct,
        "original_issues": original_issues,
        "optimized_issues": optimized_issues,
        "issues_resolved": issues_resolved,
        "issues_remaining": issues_remaining,
        "new_issues": new_issues,
        "structural_changes": structural,
        "estimated_improvement": improvement,
    }
