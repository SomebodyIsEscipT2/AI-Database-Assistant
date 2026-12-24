"""DDL as real tools write it: pg_dump, mysqldump, SSMS scripts and hand-written files."""

import time

import pytest

from src.core.schema_analyzer import analyze_schema, parse_create_tables


def parse_one(sql: str, db_type: str = "generic"):
    tables = parse_create_tables(sql, db_type)
    assert len(tables) == 1
    return tables[0]


def messages(sql: str, db_type: str = "generic") -> list[str]:
    return [i.message for i in analyze_schema(parse_create_tables(sql, db_type))]


class TestNames:
    @pytest.mark.parametrize("sql, name", [
        ('CREATE TABLE "public"."Order Items" ("id" INT PRIMARY KEY)', "Order Items"),
        ("CREATE TABLE [dbo].[Orders] ([Id] INT PRIMARY KEY)", "Orders"),
        ("create table `shop`.`orders` (`id` int primary key)", "orders"),
        ("CREATE TEMP TABLE t (id INT PRIMARY KEY)", "t"),
        ("CREATE GLOBAL TEMPORARY TABLE t (id INT PRIMARY KEY)", "t"),
        ("CREATE TABLE #work (id INT PRIMARY KEY)", "#work"),
    ])
    def test_quoted_qualified_and_temporary_tables(self, sql, name):
        table = parse_one(sql)
        assert table.name == name
        assert [c.name.lower() for c in table.columns] == ["id"]
        assert not messages(sql)


class TestColumns:
    def test_comments_literals_and_expressions_are_not_structure(self):
        table = parse_one("""
            -- CREATE TABLE ghost (a INT);
            CREATE TABLE t (
              id INT PRIMARY KEY, -- the id, primary
              -- old_col INT,
              price NUMERIC(10,2) CHECK (price > 0 AND note IS NOT NULL), /* x, y */
              note TEXT DEFAULT 'PRIMARY KEY, NOT NULL UNIQUE (',
              st ENUM('a', 'b,c', ')'),
              CHECK (price < 10),
              EXCLUDE USING gist (price WITH =),
              active BOOLEAN DEFAULT TRUE NOT NULL
            );""")
        assert [c.name for c in table.columns] == ["id", "price", "note", "st", "active"]
        assert table.primary_key == ["id"]
        columns = {c.name: c for c in table.columns}
        assert columns["price"].nullable and columns["note"].nullable
        assert not columns["note"].is_unique
        assert columns["active"].has_default and not columns["active"].nullable

    def test_columns_named_like_constraints(self):
        table = parse_one(
            "CREATE TABLE t (id INT PRIMARY KEY, key VARCHAR(50), index INT, key_name TEXT CHECK (key_name <> ''),"
            " unique_code TEXT, constraint_id INT, primary_email TEXT, check_date DATE)"
        )
        assert len(table.columns) == 8
        assert table.indexes == [] and table.unique_constraints == []

    def test_multi_word_and_quoted_types(self):
        table = parse_one(
            "CREATE TABLE t (id INT PRIMARY KEY, a DOUBLE PRECISION, b CHARACTER VARYING(255), [c] [nvarchar](50) NULL, d text[])"
        )
        assert [c.data_type for c in table.columns][1:4] == [
            "DOUBLE PRECISION", "CHARACTER VARYING(255)", "NVARCHAR(50)",
        ]


class TestKeys:
    def test_inline_foreign_key(self):
        sql = "create table orders (id int primary key, buyer int not null references app.users (id) on delete cascade)"
        assert parse_one(sql).foreign_keys == [
            {"columns": ["buyer"], "ref_table": "users", "ref_columns": ["id"]}
        ]
        assert "Foreign key column `buyer` has no index." in messages(sql)

    def test_foreign_key_to_qualified_table_and_without_columns(self):
        table = parse_one(
            "CREATE TABLE t (id INT PRIMARY KEY, a INT, b INT,"
            " FOREIGN KEY (a) REFERENCES public.users (id), CONSTRAINT f FOREIGN KEY (b) REFERENCES [x])"
        )
        assert [fk["ref_table"] for fk in table.foreign_keys] == ["users", "x"]

    def test_mysqldump(self):
        table = parse_one("""CREATE TABLE `orders` (
              `id` int(11) NOT NULL AUTO_INCREMENT,
              `email` text,
              `user_id` int,
              PRIMARY KEY (`id`),
              UNIQUE KEY `uk` (`email`(20)),
              KEY `ix_user` (`user_id`) USING BTREE,
              CONSTRAINT `fk` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`)
            ) ENGINE=InnoDB;""", "mysql")
        assert table.primary_key == ["id"]
        assert table.unique_constraints == [["email"]]
        assert table.indexes == [["user_id"]]
        assert table.foreign_keys[0]["ref_table"] == "users"

    def test_pg_dump_adds_keys_and_indexes_afterwards(self):
        assert messages("""
            CREATE TABLE public.o (id integer NOT NULL, user_id integer);
            ALTER TABLE ONLY public.o ADD CONSTRAINT o_pkey PRIMARY KEY (id);
            CREATE INDEX x ON public.o USING btree (user_id);
            ALTER TABLE ONLY public.o ADD CONSTRAINT f FOREIGN KEY (user_id) REFERENCES public.u(id);
        """) == []

    def test_ssms_script(self):
        assert messages("""
            CREATE TABLE [dbo].[Orders](
                [Id] [int] IDENTITY(1,1) NOT NULL,
                [Buyer] [int] NULL,
             CONSTRAINT [PK_Orders] PRIMARY KEY CLUSTERED
            (
                [Id] ASC
            )WITH (PAD_INDEX = OFF) ON [PRIMARY]
            ) ON [PRIMARY]
            GO
            CREATE NONCLUSTERED INDEX [IX] ON [dbo].[Orders]([Buyer] ASC)
            GO
            ALTER TABLE [dbo].[Orders]  WITH CHECK ADD  CONSTRAINT [FK] FOREIGN KEY([Buyer])
            REFERENCES [dbo].[Users] ([Id])
            GO
        """, "sqlserver") == []

    def test_same_table_name_in_two_schemas(self):
        tables = parse_create_tables(
            "CREATE TABLE a.t (id INT); CREATE TABLE b.t (id INT); ALTER TABLE b.t ADD PRIMARY KEY (id);"
        )
        assert [t.primary_key for t in tables] == [[], ["id"]]


@pytest.mark.parametrize("sql", [
    "CREATE TABLE a(" * 6600,
    "CREATE TABLE a(" * 6000 + ")" * 6000,
    "CREATE TABLE a(b int);" * 2000 + "ALTER TABLE a ADD PRIMARY KEY (b);" * 1500,
    "CREATE TABLE a(b int) " + "ALTER TABLE a ADD KEY ( " * 4000,
    "CREATE TABLE a(b int) " + "CREATE INDEX x " * 6500,
    "CREATE TABLE a(b int) " + "CREATE INDEX x ON a(" * 4900,
    "CREATE TABLE a(b" + " " * 90000 + ")",
    "CREATE TABLE a(" + "b int," * 16000 + "c int)",
    "CREATE TABLE " + "a." * 49000,
    "CREATE TABLE a(" + ",".join(f"c{i}_id int unique references t" for i in range(3000)) + ")",
], ids=range(10))
def test_no_pathological_slowdown(sql):
    start = time.perf_counter()
    analyze_schema(parse_create_tables(sql))
    assert time.perf_counter() - start < 3
