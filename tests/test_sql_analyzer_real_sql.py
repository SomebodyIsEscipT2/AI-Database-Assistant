"""Realistic SQL that the static checks must neither miss nor wrongly flag."""

import time

import pytest

from src.core.sql_analyzer import detect_issues, extract_tables, format_sql, suggest_indexes


def flagged(sql: str, text: str, db_type: str = "generic") -> bool:
    return any(text in issue for issue in detect_issues(sql, db_type))


class TestWritesWithoutWhere:
    @pytest.mark.parametrize("sql", [
        "DELETE\nFROM\tusers",
        "DELETE FROM users; SELECT id FROM t WHERE id = 1",
        "DELETE FROM users -- WHERE id = 1",
        "UPDATE users SET note = 'WHERE is it'",
        "UPDATE users SET n = (SELECT max(x) FROM t WHERE t.id = 1)",
        "WITH old AS (SELECT id FROM t WHERE x = 1) DELETE FROM users",
        "WITH gone AS (DELETE FROM users RETURNING id) SELECT id FROM gone WHERE id = 1",
        "update a set x = 1\nGO\nselect id from b where id = 1",
        "CREATE PROCEDURE p AS BEGIN DELETE FROM users; END",
    ])
    def test_dangerous_write_is_reported(self, sql):
        assert flagged(sql, "affects ALL rows")

    @pytest.mark.parametrize("sql", [
        "SELECT id FROM jobs WHERE id = 1 FOR UPDATE SKIP LOCKED",
        "SELECT id FROM jobs FOR UPDATE",
        "SELECT last_update FROM jobs",
        "SELECT id FROM logs WHERE msg = 'delete from users'",
        "INSERT INTO t (id, n) VALUES (1, 2) ON CONFLICT (id) DO UPDATE SET n = EXCLUDED.n",
        "INSERT INTO t (id, n) VALUES (1, 2) ON DUPLICATE KEY UPDATE n = 2",
        "MERGE INTO t USING s ON (t.id = s.id) WHEN MATCHED THEN UPDATE SET n = 1",
        "CREATE TABLE a (id INT, b INT REFERENCES b (id) ON DELETE CASCADE ON UPDATE SET NULL)",
        "GRANT SELECT, UPDATE, DELETE ON t TO app",
        "CREATE TRIGGER x AFTER INSERT OR UPDATE OR DELETE ON t FOR EACH ROW EXECUTE FUNCTION f()",
        "UPDATE t SET a = 1 WHERE id = 2",
        "DELETE FROM t WHERE id IN (SELECT id FROM old)",
    ])
    def test_harmless_statement_is_not_reported(self, sql):
        assert not flagged(sql, "affects ALL rows")


class TestSelectStar:
    @pytest.mark.parametrize("sql", [
        "select\n  *\nfrom users", "SELECT u.* FROM users u", "SELECT id, o.* FROM o",
        "SELECT TOP (10) * FROM t", "SELECT DISTINCT * FROM t",
    ])
    def test_reported(self, sql):
        assert flagged(sql, "SELECT *")

    @pytest.mark.parametrize("sql", [
        "SELECT id FROM users -- was SELECT * before",
        "SELECT /* SELECT * */ id FROM users",
        "SELECT COUNT(*) FROM users",
        "SELECT price * quantity FROM lines",
        "SELECT id FROM u WHERE EXISTS (SELECT * FROM o WHERE o.uid = u.id)",
    ])
    def test_not_reported(self, sql):
        assert not flagged(sql, "SELECT *")


class TestOrderBy:
    @pytest.mark.parametrize("sql", [
        "SELECT id, ROW_NUMBER() OVER (PARTITION BY a ORDER BY b) FROM t",
        "SELECT STRING_AGG(name, ',' ORDER BY name) FROM t",
        "SELECT id FROM (SELECT id FROM t ORDER BY a) WHERE ROWNUM <= 10",
        "SELECT TOP 5 id FROM t ORDER BY id",
        "SELECT id FROM t ORDER BY id OFFSET 0 ROWS FETCH NEXT 5 ROWS ONLY",
    ])
    def test_window_aggregate_and_limited_sorts_are_fine(self, sql):
        assert not flagged(sql, "ORDER BY without LIMIT")

    def test_limit_of_a_subquery_does_not_limit_the_outer_sort(self):
        sql = "SELECT id FROM (SELECT id FROM t LIMIT 5) x ORDER BY stop_time"
        assert flagged(sql, "ORDER BY without LIMIT")


class TestSubqueries:
    @pytest.mark.parametrize("sql", [
        "WITH a AS (SELECT id FROM t), b AS (SELECT id FROM a) SELECT id FROM b",
        "SELECT a FROM x UNION ALL SELECT a FROM y UNION ALL SELECT a FROM z",
        "SELECT 1; SELECT 2; SELECT 3;",
    ])
    def test_ctes_unions_and_scripts_are_not_nested(self, sql):
        assert not flagged(sql, "nested subqueries")

    def test_real_nesting_is_reported(self):
        sql = "SELECT a FROM (SELECT a FROM (SELECT a FROM t) x) y"
        assert flagged(sql, "nested subqueries")


class TestFunctionInWhere:
    @pytest.mark.parametrize("sql", [
        "SELECT id FROM t WHERE (a = 1 OR LOWER(email) = 'x')",
        "SELECT id FROM t WHERE CAST(created_at AS date) = '2024-01-01'",
        "SELECT id FROM t WHERE DATEPART(year, created_at) = 2024",
        "SELECT id FROM t WHERE upper (name) = 'X'",
    ])
    def test_wrapped_column_is_reported(self, sql):
        assert flagged(sql, "Function in WHERE")

    @pytest.mark.parametrize("sql", [
        "SELECT id FROM t WHERE created_at >= CAST('2024-01-01' AS date)",
        "SELECT id FROM t WHERE email = LOWER(:email)",
        "SELECT id FROM t WHERE email = LOWER($1) AND x = UPPER(%(x)s)",
        "SELECT id FROM t WHERE created_at >= CONVERT(datetime, '2024-01-01')",
        "SELECT id FROM t WHERE id = 1 ORDER BY LOWER(name) LIMIT 1",
        "SELECT id FROM t WHERE id IN (SELECT CAST(x AS int) FROM y)",
        "SELECT COUNT(*) FILTER (WHERE LOWER(a) = 'x') FROM t",
    ])
    def test_constants_and_other_clauses_are_fine(self, sql):
        assert not flagged(sql, "Function in WHERE")

    def test_sql_server_can_seek_through_cast_to_date(self):
        sql = "SELECT id FROM t WHERE CAST(created_at AS date) = '2024-01-01'"
        assert not flagged(sql, "Function in WHERE", "sqlserver")
        assert flagged(sql, "Function in WHERE", "postgresql")


class TestQuoting:
    def test_mysql_backslash_escape_and_hash_comment(self):
        sql = r"DELETE FROM t WHERE a = 'it\'s'; # DELETE FROM t"
        assert detect_issues(sql, "mysql") == []

    def test_doubled_quotes_and_dollar_quotes(self):
        assert detect_issues("SELECT id FROM t WHERE a = 'it''s; DELETE FROM t'") == []
        assert detect_issues("SELECT id FROM t WHERE a = $x$DELETE FROM t$x$") == []

    def test_like_prefix_variants(self):
        assert flagged("SELECT id FROM t WHERE a like  N'%x'", "Leading wildcard")
        assert not flagged("SELECT id FROM t WHERE a LIKE 'x%'", "Leading wildcard")


class TestTables:
    @pytest.mark.parametrize("sql, expected", [
        ('SELECT 1 FROM "Sales"."Order Items" oi LEFT OUTER JOIN [dbo].[x] y ON y.id = oi.id', ["Order Items", "x"]),
        ("SELECT 1 FROM `shop`.`orders` o, users AS u, a.b.c", ["orders", "users", "c"]),
        ("WITH r AS (SELECT id FROM t) SELECT id FROM r JOIN z ON r.id = z.id", ["z", "t"]),
        ("SELECT EXTRACT(YEAR FROM created_at) FROM t", ["t"]),
        ("SELECT a.id FROM a JOIN b ON a.x IS NOT DISTINCT FROM b.x", ["a", "b"]),
        ("SELECT n FROM generate_series(1, 3) n, t", ["t"]),
        ("UPDATE users SET a = 1 WHERE id = 2", ["users"]),
        ("UPDATE u SET a = 1 FROM users u WHERE u.id = 2", ["users"]),
    ])
    def test_extract_tables(self, sql, expected):
        assert extract_tables(sql) == expected

    def test_index_advice_names_only_the_filtered_tables(self):
        sql = "WITH r AS (SELECT id FROM t WHERE x = 1) SELECT id FROM r"
        assert suggest_indexes(sql) == ["Add indexes on columns used in WHERE clause for tables: t"]

    def test_no_index_advice_from_literals_and_windows(self):
        assert suggest_indexes("SELECT 'where join', RANK() OVER (ORDER BY a) FROM t") == []


class TestLargeInput:
    def test_statement_too_big_for_sqlparse_is_returned_unformatted(self):
        sql = "SELECT a FROM t WHERE a IN (" + "1," * 12000 + "1)"
        assert format_sql(sql) == sql

    @pytest.mark.parametrize("sql", [
        "(" * 50000, "/*" * 25000, "'\"" * 25000, "[" * 50000, "a" * 50000, "$a$b" * 12000,
        " " * 50000, "a." * 25000, "UPDATE a " * 5500, "SELECT ," * 6000, "WHERE LOWER(1) UNION " * 2300,
        "WITH a AS" + " " * 49000, "FROM a," * 7000, "SELECT DISTINCT" + " " * 49000,
        "(SELECT " * 6000, "DISTINCT " * 5500,
    ], ids=lambda s: s[:12].strip() or "spaces")
    def test_no_pathological_slowdown(self, sql):
        start = time.perf_counter()
        detect_issues(sql)
        suggest_indexes(sql)
        assert time.perf_counter() - start < 3
