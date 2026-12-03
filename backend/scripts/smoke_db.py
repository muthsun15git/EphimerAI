"""Live check of the database connector against REAL servers in throwaway Docker containers.

Starts its own Postgres (and MySQL if the image is present) on spare localhost ports with random
passwords, runs the connector's engine layer against them, then removes the containers. It never
touches other containers. Needs Docker and the images (postgres:16, mysql:8.4); a server whose image
is missing is skipped and reported as skipped.

Run from backend/:  python scripts/smoke_db.py
"""

import secrets
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.dbs import engine as eng  # noqa: E402
from app.dbs.validate import SqlRejected, check_read, check_write  # noqa: E402

PASS = FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    PASS += ok
    FAIL += not ok
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{('  -> ' + detail) if detail and not ok else ''}", flush=True)


def raises(fn, *exc_types, contains: str = "") -> tuple[bool, str]:
    try:
        fn()
    except exc_types as e:
        return (contains.lower() in str(e).lower()), str(e)[:160]
    return False, "no error raised"


def docker(*args: str, check_rc: bool = True) -> str:
    r = subprocess.run(["docker", *args], capture_output=True, text=True)
    if check_rc and r.returncode:
        raise RuntimeError(r.stderr.strip())
    return r.stdout.strip()


def image_present(image: str) -> bool:
    return bool(docker("images", "-q", image, check_rc=False))


def wait_for(fn, seconds: int = 90) -> None:
    end = time.time() + seconds
    while time.time() < end:
        try:
            fn()
            return
        except Exception:
            time.sleep(1.5)
    raise TimeoutError("server did not become ready")


SETUP = [
    "CREATE TABLE customers (id INT PRIMARY KEY, name VARCHAR(50) NOT NULL, country VARCHAR(2))",
    "CREATE TABLE orders (id INT PRIMARY KEY, customer_id INT, total DECIMAL(10,2), placed DATE, "
    "FOREIGN KEY (customer_id) REFERENCES customers(id))",
    "INSERT INTO customers VALUES (1,'Acme','DE'),(2,'Globex','US'),(3,'Initech','US')",
]


def seed(e) -> None:
    with e.begin() as conn:
        for stmt in SETUP:
            conn.exec_driver_sql(stmt)
        for i in range(1, 301):
            conn.exec_driver_sql(f"INSERT INTO orders VALUES ({i}, {1 + i % 3}, {i * 2.5}, '2026-01-{i % 28 + 1:02d}')")


def exercise(label: str, type_id: str, values: dict, secret: dict, *, ro_user: dict | None, sleep_sql: str, slow_sql: str | None = None) -> None:
    print(f"\n== {label} ==", flush=True)
    rw = eng.make_engine(type_id, {**values, "read_only": False}, secret, read_only=False)
    seed(rw)

    # --- connection test and friendly errors
    ro = eng.make_engine(type_id, {**values, "read_only": True}, secret, read_only=True)
    check("connects and reports the server version", bool(eng.server_version(ro)))
    bad_pw = eng.make_engine(type_id, values, {**secret, "password": "wrong-password-xyz"}, read_only=True)
    ok, msg = raises(lambda: eng.server_version(bad_pw), Exception)
    shown = str(eng.friendly(Exception(msg), {"password": "wrong-password-xyz"}))
    check("wrong password gives a friendly message with no secret", "wrong-password-xyz" not in shown, shown)
    bad_db = eng.make_engine(type_id, {**values, "database": "no_such_db"}, secret, read_only=True)
    ok, msg = raises(lambda: eng.server_version(bad_db), Exception)
    check("unknown database fails cleanly", ok or "no_such_db" in msg or "Unknown database" in msg or "does not exist" in msg, msg)

    # --- reads, types, caps
    res = eng.run_read(ro, "SELECT c.name, SUM(o.total) AS revenue, MIN(o.placed) AS first_order FROM orders o JOIN customers c ON c.id = o.customer_id GROUP BY c.name ORDER BY c.name")
    check("aggregate read returns typed rows (decimal, date)", res.rows[0][0] == "Acme" and isinstance(res.rows[0][1], (int, float)) and isinstance(res.rows[0][2], str), str(res.rows[:1]))
    like = eng.run_read(ro, "SELECT name FROM customers WHERE name LIKE 'A%' OR name LIKE '%x' ORDER BY name")
    check("a literal % (LIKE 'A%') in SQL works", like.rows == [["Acme"], ["Globex"]], str(like.rows))
    capped = eng.run_read(ro, "SELECT * FROM orders ORDER BY id", max_rows=50)
    check("row cap reports truncation", len(capped.rows) == 50 and capped.truncated)

    # --- the database refuses writes in a read-only session, even with a WRITABLE login and the validator bypassed
    for sql in ("DELETE FROM orders WHERE id = 1", "UPDATE customers SET country = 'XX' WHERE id = 1", "DROP TABLE orders", "CREATE TABLE sneaky (a int)", "INSERT INTO customers VALUES (9,'x','y')"):
        ok, msg = raises(lambda s=sql: eng.run_read(ro, s), eng.DbError)
        check(f"session refuses: {sql[:44]}", ok or "read-only" in msg.lower() or "read only" in msg.lower(), msg)
    check("...and nothing changed", eng.run_read(rw, "SELECT count(*) FROM orders").rows == [[300]] and eng.run_read(rw, "SELECT count(*) FROM customers").rows == [[3]])

    # --- the validator is the other layer
    for sql in ("SET default_transaction_read_only = off", "SET SESSION TRANSACTION READ WRITE", "WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d", "SELECT 1; DROP TABLE orders", sleep_sql):
        ok, msg = raises(lambda s=sql: check_read(s, "postgres" if type_id == "postgres" else "mysql"), SqlRejected)
        check(f"validator refuses: {sql[:44]}", ok, msg)

    # --- a read-only database login is the hard guarantee
    if ro_user:
        hard = eng.make_engine(type_id, {**values, **ro_user["values"]}, ro_user["secret"], read_only=True)
        check("read-only login can read", eng.run_read(hard, "SELECT count(*) FROM orders").rows == [[300]])
        ok, msg = raises(lambda: eng.run_read(hard, "DELETE FROM orders WHERE id = 2"), eng.DbError)
        check("read-only login is denied by the server", ok and ("permission" in msg.lower() or "denied" in msg.lower() or "read-only" in msg.lower()), msg)

    # --- statement timeout (validator bypassed on purpose to prove the server-side limit)
    old = eng.QUERY_TIMEOUT_S
    eng.QUERY_TIMEOUT_S = 2
    quick = eng.make_engine(type_id, {**values, "read_only": True}, secret, read_only=True)
    eng.QUERY_TIMEOUT_S = old
    t = time.time()
    ok, msg = raises(lambda: eng.run_read(quick, slow_sql or sleep_sql), eng.DbError)
    took = time.time() - t
    check(f"slow query is cut off by the server ({took:.1f}s, limit 2s)", ok and took < 8, msg)

    # --- describe
    overview = eng.describe_schema(ro, None, None)
    check("describe lists tables and columns", "customers: id, name, country" in overview or "customers: id, name, country".lower() in overview.lower(), overview[:200])
    detail = eng.describe_schema(ro, None, "orders")
    check("describe shows keys, types and sample rows", "-> customers.id" in detail and "PK" in detail and "Sample rows:" in detail, detail[:300])

    # --- write path: commits, and refuses to touch too many rows
    done = eng.run_write(rw, "UPDATE customers SET country = 'AT' WHERE id = 1")
    check("approved write commits and reports the row count", done.rowcount == 1 and eng.run_read(rw, "SELECT country FROM customers WHERE id = 1").rows == [["AT"]])
    ok, msg = raises(lambda: eng.run_write(rw, "DELETE FROM orders WHERE id > 0", max_rows=100), eng.DbError, contains="over the limit")
    check("oversized change is rolled back", ok and eng.run_read(rw, "SELECT count(*) FROM orders").rows == [[300]], msg)
    ok, msg = raises(lambda: check_write("DELETE FROM orders", "postgres"), SqlRejected)
    check("write validator demands a WHERE clause", ok, msg)
    for e in (rw, ro, bad_pw, bad_db, quick):
        e.dispose()


def run_postgres() -> None:
    if not image_present("postgres:16"):
        print("\n== PostgreSQL == skipped (image postgres:16 not present)")
        return
    name, pw, port = f"ephimerai-smoke-pg-{secrets.token_hex(3)}", secrets.token_urlsafe(12), 55432
    docker("run", "-d", "--rm", "--name", name, "-e", f"POSTGRES_PASSWORD={pw}", "-e", "POSTGRES_DB=shop",
           "-p", f"127.0.0.1:{port}:5432", "postgres:16")
    try:
        values = {"host": "127.0.0.1", "port": str(port), "database": "shop", "username": "postgres", "ssl": False}
        secret = {"password": pw}
        probe = lambda: eng.server_version(eng.make_engine("postgres", values, secret, read_only=True))  # noqa: E731
        wait_for(probe)
        time.sleep(2)  # the image restarts once after init; wait for the final server
        wait_for(probe)
        rpw = secrets.token_urlsafe(10)
        admin = eng.make_engine("postgres", {**values, "read_only": False}, secret, read_only=False)
        with admin.begin() as c:
            c.exec_driver_sql(f"CREATE ROLE reader LOGIN PASSWORD '{rpw}'")
            # tables created later by this admin role will be readable by the reader role, and only readable
            c.exec_driver_sql("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO reader")
        admin.dispose()
        exercise("PostgreSQL 16", "postgres", values, secret,
                 ro_user={"values": {"username": "reader"}, "secret": {"password": rpw}}, sleep_sql="SELECT pg_sleep(30)")
    finally:
        docker("rm", "-f", name, check_rc=False)


def run_mysql() -> None:
    if not image_present("mysql:8.4"):
        print("\n== MySQL == skipped (image mysql:8.4 not present)")
        return
    name, pw, port = f"ephimerai-smoke-my-{secrets.token_hex(3)}", secrets.token_urlsafe(12), 53306
    docker("run", "-d", "--rm", "--name", name, "-e", f"MYSQL_ROOT_PASSWORD={pw}", "-e", "MYSQL_DATABASE=shop",
           "-p", f"127.0.0.1:{port}:3306", "mysql:8.4")
    try:
        values = {"host": "127.0.0.1", "port": str(port), "database": "shop", "username": "root", "ssl": False}
        secret = {"password": pw}
        probe = lambda: eng.server_version(eng.make_engine("mysql", values, secret, read_only=True))  # noqa: E731
        wait_for(probe, 120)
        time.sleep(3)
        wait_for(probe)
        rpw = secrets.token_urlsafe(10)
        admin = eng.make_engine("mysql", {**values, "read_only": False}, secret, read_only=False)
        with admin.begin() as c:
            c.exec_driver_sql(f"CREATE USER 'reader'@'%%' IDENTIFIED BY '{rpw}'")
            c.exec_driver_sql("GRANT SELECT ON shop.* TO 'reader'@'%%'")
        exercise("MySQL 8.4", "mysql", values, secret,
                 ro_user={"values": {"username": "reader"}, "secret": {"password": rpw}}, sleep_sql="SELECT SLEEP(30)",
                 # SLEEP() is ended early by MySQL without an error, so time a genuinely heavy query instead (300^4 rows, which the optimizer cannot shortcut)
                 slow_sql="SELECT SUM(a.id * b.id * c.id * d.id) FROM orders a, orders b, orders c, orders d")
    finally:
        docker("rm", "-f", name, check_rc=False)


if __name__ == "__main__":
    for runner in (run_postgres, run_mysql):
        try:
            runner()
        except Exception as exc:
            print(f"  FAIL  {runner.__name__} crashed: {exc}")
            FAIL += 1
    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)
