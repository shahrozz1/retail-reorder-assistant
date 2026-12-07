import pytest

from reorder import store
from reorder.store import QueryError, connect, run_select


@pytest.fixture(scope="module")
def con():
    return connect()


def test_select_works(con):
    result = run_select(con, "SELECT category, count(*) AS n FROM products GROUP BY 1 ORDER BY 1")
    assert result["columns"] == ["category", "n"]
    assert len(result["rows"]) == 12
    assert result["truncated"] is False


def test_results_are_capped_at_50_rows(con):
    result = run_select(con, "SELECT sku_id FROM products")
    assert len(result["rows"]) == 50
    assert result["truncated"] is True


@pytest.mark.parametrize("sql", [
    "DROP TABLE products",
    "DELETE FROM daily_sales",
    "UPDATE products SET unit_cost = 0",
    "INSERT INTO products SELECT * FROM products",
    "WITH x AS (SELECT 1) DELETE FROM products",
    "COPY products TO 'products.csv'",
    "ATTACH 'other.db' AS other",
    "SET enable_external_access = true",
    "SELECT 1; DROP TABLE products",
])
def test_anything_but_one_select_is_refused(con, sql):
    with pytest.raises(QueryError):
        run_select(con, sql)


def test_other_files_cant_be_read(con):
    with pytest.raises(QueryError, match="disabled"):
        run_select(con, "SELECT * FROM read_csv('/etc/hosts')")


def test_settings_are_locked_even_outside_run_select(con):
    import duckdb
    with pytest.raises(duckdb.Error, match="locked"):
        con.execute("SET enable_external_access = true")


def test_long_queries_are_stopped(con, monkeypatch):
    monkeypatch.setattr(store, "TIMEOUT_SECONDS", 1)
    with pytest.raises(QueryError, match="longer than 1 seconds"):
        run_select(con, "SELECT count(*) FROM range(100000000000) a, range(100000000000) b")


def test_the_database_is_unchanged_after_all_that(con):
    assert run_select(con, "SELECT count(*) FROM products")["rows"] == [[200]]
