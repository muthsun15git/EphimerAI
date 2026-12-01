import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.dbs import engine as eng
from app.dbs.validate import SqlRejected, check_read, check_write
from app.main import create_app


@pytest.fixture
def sqlite_db(tmp_path):
    path = tmp_path / "shop.db"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, country TEXT);
        CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), total NUMERIC, placed TEXT, note BLOB);
        CREATE VIEW big_orders AS SELECT * FROM orders WHERE total > 500;
        """
    )
    con.executemany("INSERT INTO customers VALUES (?,?,?)", [(1, "Acme", "DE"), (2, "Globex", "US"), (3, "Initech", "US")])
    con.executemany("INSERT INTO orders VALUES (?,?,?,?,?)", [(i, 1 + i % 3, i * 2.5, f"2026-01-{i % 28 + 1:02d}", b"\x00\x01") for i in range(1, 501)])
    con.commit()
    con.close()
    return path


# ---------------------------------------------------------------- validator


@pytest.mark.parametrize("sql", [
    "SELECT * FROM t", "select count(*) from t where a > 1 group by b", "WITH a AS (SELECT 1) SELECT * FROM a",
    "SELECT a FROM t UNION ALL SELECT b FROM u", "(SELECT 1)",
])
def test_reads_that_must_be_allowed(sql):
    assert check_read(sql, "postgres")


@pytest.mark.parametrize("sql", [
    "DELETE FROM t WHERE 1=1", "UPDATE t SET a=1 WHERE id=2", "INSERT INTO t VALUES (1)", "DROP TABLE t", "TRUNCATE t",
    "SELECT 1; DROP TABLE t", "SELECT * INTO backup FROM t", "SELECT * FROM t FOR UPDATE",
    "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x", "WITH x AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM x",
    "SELECT pg_sleep(30)", "SELECT nextval('seq')", "SELECT dblink('host=x', 'select 1')", "SELECT pg_read_file('/etc/passwd')",
    "SELECT lo_import('/etc/passwd')", "SELECT set_config('a','b',false)", "COPY t TO '/tmp/x'", "GRANT ALL ON t TO public",
    "CREATE TABLE x (a int)", "ALTER TABLE t ADD COLUMN c int", "SET ROLE admin", "CALL do_things()", "", "   ;  ",
])
def test_everything_else_is_refused(sql):
    with pytest.raises(SqlRejected):
        check_read(sql, "postgres")


def test_dialect_specific_dangers():
    for sql, d in [("SELECT load_file('/etc/passwd')", "mysql"), ("SELECT SLEEP(10)", "mysql"), ("SELECT * FROM OPENROWSET('x','y','z')", "tsql"),
                   ("EXEC xp_cmdshell 'dir'", "tsql"), ("SELECT UTL_HTTP.REQUEST('http://x') FROM dual", "oracle"), ("SELECT DBMS_LOCK.SLEEP(10) FROM dual", "oracle"),
                   ("SELECT sys.xp_cmdshell('dir')", "tsql"), ("SELECT pg_catalog.pg_sleep(5)", "postgres"),
                   ("SELECT * FROM t INTO OUTFILE '/tmp/x'", "mysql")]:
        with pytest.raises(SqlRejected):
            check_read(sql, d)


def test_write_validator_requires_where_and_blocks_schema_changes():
    assert check_write("INSERT INTO t (a) VALUES (1)", None)[1] == "INSERT"
    assert check_write("UPDATE t SET a = 1 WHERE id = 3", None)[1] == "UPDATE"
    assert check_write("DELETE FROM t WHERE id = 3;", None)[0] == "DELETE FROM t WHERE id = 3"
    for sql in ("UPDATE t SET a = 1", "DELETE FROM t", "DROP TABLE t", "TRUNCATE t", "SELECT 1", "DELETE FROM t WHERE 1=1; DROP TABLE x",
                "UPDATE t SET a = nextval('s') WHERE id = 1"):
        with pytest.raises(SqlRejected):
            check_write(sql, "postgres")


# ---------------------------------------------------------------- engine (real SQLite)


def make(type_id, path, *, read_only=True):
    return eng.make_engine(type_id, {"path": str(path), "read_only": read_only}, {}, read_only=read_only)


def test_read_returns_typed_rows_and_caps_them(sqlite_db):
    e = make("sqlite", sqlite_db)
    res = eng.run_read(e, "SELECT id, total, note FROM orders ORDER BY id", max_rows=50)
    assert res.columns == ["id", "total", "note"] and len(res.rows) == 50 and res.truncated
    assert res.rows[0] == [1, 2.5, "<binary 2 bytes>"]
    small = eng.run_read(e, "SELECT count(*) AS n FROM orders")
    assert small.rows == [[500]] and not small.truncated
    with pytest.raises(eng.DbError, match="no such table"):
        eng.run_read(e, "SELECT * FROM nope")
    # ':', '?' and '%' in SQL are plain text, not bind parameters or format characters
    assert eng.run_read(e, "SELECT 'a:b' AS x").rows == [["a:b"]]
    assert eng.run_read(e, "SELECT name FROM customers WHERE name LIKE 'A%' OR name LIKE '%x' OR name = 'what?' ORDER BY name").rows == [["Acme"], ["Globex"]]


def test_session_is_read_only_even_if_the_validator_were_bypassed(sqlite_db):
    """Defence in depth: skip check_read entirely and the database itself still refuses to write."""
    e = make("sqlite", sqlite_db)
    for sql in ("DELETE FROM customers", "INSERT INTO customers VALUES (9, 'x', 'y')", "DROP TABLE orders", "CREATE TABLE z (a int)"):
        with pytest.raises(eng.DbError):
            eng.run_read(e, sql)
    assert eng.run_read(e, "SELECT count(*) FROM customers").rows == [[3]]
    assert eng.run_read(e, "SELECT count(*) FROM orders").rows == [[500]]


def test_write_path_commits_and_enforces_row_limit_with_rollback(sqlite_db):
    e = make("sqlite", sqlite_db, read_only=False)
    ok = eng.run_write(e, "UPDATE customers SET country = 'FR' WHERE id = 1")
    assert ok.rowcount == 1 and eng.run_read(e, "SELECT country FROM customers WHERE id = 1").rows == [["FR"]]
    with pytest.raises(eng.DbError, match="over the limit"):
        eng.run_write(e, "DELETE FROM orders WHERE id > 0", max_rows=100)
    assert eng.run_read(e, "SELECT count(*) FROM orders").rows == [[500]]  # rolled back
    with pytest.raises(eng.DbError):
        eng.run_write(e, "INSERT INTO customers VALUES (1, 'dup', 'x')")  # primary-key clash: error, no half-change
    assert eng.run_read(e, "SELECT count(*) FROM customers").rows == [[3]]


def test_describe_lists_tables_and_details_one_with_samples(sqlite_db):
    e = make("sqlite", sqlite_db)
    overview = eng.describe_schema(e, None, None)
    assert "Dialect: SQLite" in overview and "customers: id, name, country" in overview and "big_orders (view)" in overview
    detail = eng.describe_schema(e, None, "ORDERS")  # case-insensitive
    assert "customer_id INTEGER -> customers.id" in detail and "id INTEGER PK" in detail and "Sample rows:" in detail
    assert "No table 'ordrs'" in eng.describe_schema(e, None, "ordrs") and "orders" in eng.describe_schema(e, None, "ordrs")


def test_errors_never_leak_credentials():
    e = eng.friendly(Exception("could not connect: password=hunter2 refused"), {"password": "hunter2"})
    assert "hunter2" not in str(e)
    assert "rejected" in str(eng.friendly(Exception("FATAL: password authentication failed for user x"), {}))
    assert "isn't installed" in str(eng.friendly(ModuleNotFoundError("No module named 'ibm_db'", name="ibm_db"), {}))
    with pytest.raises(eng.DbError, match="isn't valid"):
        eng.build_url("other_db", {}, {"url": "not a url"})


def test_url_building_quotes_odd_passwords():
    url, _ = eng.build_url("postgres", {"host": "h", "port": "5432", "database": "d", "username": "u@x", "ssl": True}, {"password": "p@ss:/w#rd"})
    assert url.password == "p@ss:/w#rd" and url.host == "h" and url.drivername == "postgresql+psycopg"
    assert "p@ss" not in url.render_as_string(hide_password=True)
    oracle, _ = eng.build_url("oracle", {"host": "h", "port": "1521", "database": "ORCLPDB1", "username": "u"}, {"password": "x"})
    assert oracle.query["service_name"] == "ORCLPDB1" and oracle.database is None


# ---------------------------------------------------------------- API + service


@pytest.fixture
def client(settings, monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    with TestClient(create_app()) as c:
        c.post("/api/auth/login", json={"code": "letmein"})
        yield c


def test_dashboard_test_is_a_real_sign_in_and_reports_the_guard(client, sqlite_db, tmp_path):
    good = client.put("/api/connections/sqlite", json={"values": {"label": "Shop", "path": str(sqlite_db)}}).json()
    res = client.post(f"/api/connections/sqlite/{good['id']}/test").json()
    assert res["ok"] and res["level"] == "verified" and "enforced by the database session" in res["text"]

    rw = client.put("/api/connections/sqlite", json={"values": {"label": "Shop RW", "path": str(sqlite_db), "read_only": False}}).json()
    assert "Changes are allowed" in client.post(f"/api/connections/sqlite/{rw['id']}/test").json()["text"]

    bad = client.put("/api/connections/sqlite", json={"values": {"label": "Missing", "path": str(tmp_path / "nope.db")}}).json()
    res = client.post(f"/api/connections/sqlite/{bad['id']}/test").json()
    assert not res["ok"] and res["level"] == "unreachable"

    # a server that isn't there (closed port): friendly message, no password in it
    pg = client.put("/api/connections/postgres", json={"values": {"label": "Down", "host": "127.0.0.1", "port": "1", "database": "d", "username": "u", "password": "hunter2xyz"}}).json()
    res = client.post(f"/api/connections/postgres/{pg['id']}/test").json()
    assert not res["ok"] and "hunter2xyz" not in str(res) and "reach" in res["text"].lower()
    assert "hunter2xyz" not in str(client.get("/api/connections").json())


def test_service_picks_connections_and_enforces_modes(client, sqlite_db):
    svc = client.app.state.dbs
    uid = client.get("/api/auth/me").json()["user_id"]
    run = client.portal.call
    with pytest.raises(eng.DbError, match="No database is connected"):
        run(svc.read, uid, None, "SELECT 1")
    ro = client.put("/api/connections/sqlite", json={"values": {"label": "Shop", "path": str(sqlite_db)}}).json()
    assert run(svc.scopes, uid) == {"database"}
    with pytest.raises(eng.DbError, match="allows changes"):
        run(svc.write, uid, None, "DELETE FROM customers WHERE id = 1")
    with pytest.raises(eng.DbError, match="Only SELECT"):
        run(svc.read, uid, None, "DELETE FROM customers WHERE id = 1")  # refused by the validator, never reaches the database
    conn, res, sql = run(svc.read, uid, None, "SELECT name FROM customers ORDER BY id;")
    assert res.rows == [["Acme"], ["Globex"], ["Initech"]] and sql == "SELECT name FROM customers ORDER BY id"

    client.put("/api/connections/sqlite", json={"values": {"label": "Shop RW", "path": str(sqlite_db), "read_only": False}})
    assert run(svc.scopes, uid) == {"database", "database_write"}
    with pytest.raises(eng.DbError, match="Which database"):
        run(svc.read, uid, None, "SELECT 1")
    _, w, _ = run(svc.write, uid, "rw", "UPDATE customers SET country = 'AT' WHERE id = 2")
    assert w.rowcount == 1
    assert run(svc.read, uid, "Shop RW", "SELECT country FROM customers WHERE id = 2")[1].rows == [["AT"]]
    # the read-only connection to the SAME file can still not write
    with pytest.raises(eng.DbError):
        run(svc.read, uid, "Shop", "UPDATE customers SET country='X' WHERE id=1")

    # editing a connection takes effect immediately (new engine), deleting disposes it
    client.put("/api/connections/sqlite", json={"id": ro["id"], "values": {"label": "Shop", "path": str(sqlite_db), "read_only": True}})
    client.delete(f"/api/connections/sqlite/{ro['id']}")
    assert all(k[1] != f"sqlite:{ro['id']}" for k in svc._engines)
