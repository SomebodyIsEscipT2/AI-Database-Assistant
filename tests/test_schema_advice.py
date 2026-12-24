"""Schema advice must be correct for the dialect it is given for."""

import pytest
from fastapi.testclient import TestClient

from main import app
from src.core.schema_analyzer import analyze_schema, parse_create_tables

DIALECTS = ["postgresql", "mysql", "sqlserver", "oracle", "generic"]


def advise(sql: str, db_type: str = "generic"):
    return analyze_schema(parse_create_tables(sql, db_type), db_type)


class TestIndexAdvice:
    FK = "CREATE TABLE o (id INT PRIMARY KEY, buyer INT, FOREIGN KEY (buyer) REFERENCES u (id))"

    def test_mysql_already_indexes_foreign_keys(self):
        assert advise(self.FK, "mysql") == []

    @pytest.mark.parametrize("db_type", ["postgresql", "sqlserver", "oracle", "generic"])
    def test_other_databases_do_not(self, db_type):
        assert [i.suggestion for i in advise(self.FK, db_type)] == ["CREATE INDEX idx_o_buyer ON o(buyer);"]

    def test_only_leading_key_columns_count_as_indexed(self):
        issues = advise(
            "CREATE TABLE m (a INT, b INT, PRIMARY KEY (a, b),"
            " FOREIGN KEY (a) REFERENCES x (id), FOREIGN KEY (b) REFERENCES y (id))"
        )
        assert [i.message for i in issues] == ["Foreign key column `b` has no index."]

    def test_column_names_match_regardless_of_case(self):
        assert advise(
            "CREATE TABLE t (id INT PRIMARY KEY, User_ID INT, FOREIGN KEY (user_id) REFERENCES u (id), INDEX ix (USER_ID))"
        ) == []

    def test_composite_foreign_key(self):
        table = "CREATE TABLE t (id INT PRIMARY KEY, a INT, b INT, FOREIGN KEY (a, b) REFERENCES u (a, b){})"
        assert [i.suggestion for i in advise(table.format(""))] == ["CREATE INDEX idx_t_a_b ON t(a, b);"]
        assert advise(table.format(", INDEX ix (b, a)")) == []

    def test_suggested_statement_is_valid_for_quoted_names(self):
        issues = advise('CREATE TABLE "Sales"."Order Items" (id INT PRIMARY KEY, "Buyer Id" INT REFERENCES u (id))')
        assert issues[0].suggestion == 'CREATE INDEX idx_Order_Items_Buyer_Id ON "Sales"."Order Items"("Buyer Id");'


class TestTypeAdvice:
    def test_primary_key_example_uses_the_dialect(self):
        examples = {d: advise("CREATE TABLE t (a INT)", d)[0].suggestion for d in DIALECTS}
        assert "AUTO_INCREMENT" in examples["mysql"]
        assert "IDENTITY(1,1)" in examples["sqlserver"]
        assert "SERIAL" not in examples["oracle"] + examples["mysql"] + examples["sqlserver"]

    def test_postgresql_text_is_not_called_wasteful(self):
        issue = advise("CREATE TABLE t (id INT PRIMARY KEY, status TEXT)", "postgresql")[0]
        assert "wasteful" not in issue.suggestion and "CHECK" in issue.suggestion

    def test_enum_type_is_not_suggested_where_it_does_not_exist(self):
        for db_type in ("sqlserver", "oracle"):
            assert "ENUM" not in advise("CREATE TABLE t (id INT PRIMARY KEY, status CLOB)", db_type)[0].suggestion

    @pytest.mark.parametrize("column", ["real_estate TEXT", "statement TEXT", "prototype TEXT",
                                        "total_weight FLOAT", "costume FLOAT"])
    def test_names_that_only_contain_a_keyword(self, column):
        assert advise(f"CREATE TABLE t (id INT PRIMARY KEY, {column})") == []

    @pytest.mark.parametrize("column", ["amount DOUBLE PRECISION", "unitprice FLOAT(8)", "orderTotal REAL",
                                        "TOTAL_COST BINARY_DOUBLE", "subtotal FLOAT8"])
    def test_money_in_any_floating_type(self, column):
        assert "monetary" in advise(f"CREATE TABLE t (id INT PRIMARY KEY, {column})")[0].message

    def test_sql_server_bit_is_a_boolean(self):
        sql = "CREATE TABLE t (id INT PRIMARY KEY, active BIT)"
        assert advise(sql, "sqlserver")[0].suggestion == "Add NOT NULL DEFAULT 0 to `active`."
        assert advise(sql, "mysql") == []


def test_endpoint_passes_the_dialect_on():
    response = TestClient(app).post(
        "/api/v1/schema/analyze", json={"schema_sql": TestIndexAdvice.FK, "database_type": "mysql"}
    )
    assert response.json()["issues"] == []
