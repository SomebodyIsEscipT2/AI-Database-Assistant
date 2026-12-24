"""The structural diff must follow the SQL, not words that look like it."""

import time

import pytest

from src.core.query_comparator import compute_structural_diff, extract_clauses

NONE = {"added": [], "removed": [], "modified": []}


@pytest.mark.parametrize("before, after, expected", [
    # LEFT JOIN -> INNER JOIN changes the result; it used to be reported as no change
    ("SELECT a FROM t LEFT JOIN u ON t.i = u.i", "SELECT a FROM t JOIN u ON t.i = u.i",
     {"added": ["JOIN clause added"], "removed": ["LEFT JOIN clause removed"], "modified": []}),
    ("SELECT a FROM t JOIN u ON x = 1 JOIN v ON y = 1", "SELECT a FROM t JOIN u ON x = 1",
     {**NONE, "modified": ["JOIN clause modified"]}),
    ("SELECT a FROM t", "SELECT a FROM t -- WHERE x = 1 LIMIT 5", NONE),
    ("SELECT from_date, unlimited FROM t WHERE a = 'LIMIT'", "SELECT from_date, unlimited FROM t WHERE a = 'WITH'",
     {**NONE, "modified": ["WHERE clause modified"]}),
    ("SELECT a FROM t WHERE x = 1", "SELECT a\nFROM t\nWHERE  x = 1", NONE),
    ("SELECT a FROM t WHERE b IN (SELECT b FROM u WHERE c = 1)", "SELECT a FROM t WHERE b IN (SELECT b FROM u)",
     {**NONE, "modified": ["WHERE clause modified"]}),
    ("SELECT a FROM t UNION SELECT a FROM u", "SELECT a FROM t UNION ALL SELECT a FROM u",
     {"added": ["UNION ALL clause added"], "removed": ["UNION clause removed"], "modified": []}),
    ("SELECT a FROM t LEFT OUTER JOIN u ON x = 1", "SELECT a FROM t LEFT JOIN u ON x = 1", NONE),
])
def test_structural_diff(before, after, expected):
    assert compute_structural_diff(before, after) == expected


def test_literal_that_contains_a_comment_marker_is_kept():
    assert extract_clauses("SELECT a FROM t WHERE x = '-- b' /* c */ LIMIT 5")["WHERE"] == "x = '-- b'"


@pytest.mark.parametrize("sql", ["SELECT " * 7000, "JOIN " * 9900, "LEFT " * 9900, "NATURAL " + " " * 49000])
def test_no_pathological_slowdown(sql):
    start = time.perf_counter()
    extract_clauses(sql)
    assert time.perf_counter() - start < 3
