---
title: Your databases
summary: Ask questions about your business data in plain language and see the results as a table.
requires: database
order: 57
keywords: database, sql, query, postgres, mysql, oracle, sql server, mssql, sqlite, table, report, numbers, data, rows, count, total, sales
suggest: How many orders did we get last month?
examples:
  - How many orders did we get last month?
  - Show the top 10 customers by revenue
  - Which products are low on stock?
---
- Add a database on the Connections page (PostgreSQL, MySQL/MariaDB, SQL Server, Oracle, SQLite, or any other with a connection URL). It's tested when you save it.
- Ask in your own words. I look at the table structure first, then write a query, so I use your real table and column names.
- The result appears as a table under my answer, with the SQL I ran so you can check it. I let the database do the counting and adding.
- Connections are read-only by default: only SELECT queries can run, and the database session is put in read-only mode where the database supports it. For a hard guarantee, connect with a database login that only has read access.
- If you turn off read-only for a connection, I can also insert, update or delete rows. Each change is shown for your approval first; it must have a WHERE clause, large changes are refused, and schema changes are always blocked.
- Results are capped at 200 rows; ask for totals or a top-N for big tables.
