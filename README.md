# CSV Explorer

This single-file edition uses Python's standard library. Tkinter provides the
desktop interface and SQLite runs SQL. Work stays local to your computer.

## Run from source

Use Python 3.10 or newer with Tkinter available. On Windows, run this from the
branch folder.

```powershell
python csv_explorer.py
```

Use `python -m tkinter` to check whether your Python installation has Tkinter.
The app has no runtime packages to install with pip.

## Optional Windows executable

If your organization approves PyInstaller, build on a Windows machine with
that tool installed. You can install the build tool and run the build as follows.

```powershell
python -m pip install -r requirements-build.txt
python csv_explorer.py --build-exe
```

The output is `dist/windows/CSV Explorer.exe`. The executable bundles Python,
Tk, and SQLite for compatible Windows machines.

## Browse and query CSVs

- **Open CSV** detects the separator and encoding. **File > Open with options**
  lets you choose a separator, including **Double pipe (||)**, override
  encoding detection, or open a headerless file. If both pipe formats fit the
  sample, the app asks you which separator to use.
  Enable **Last record is a trailer** when the exporter adds a footer such
  as a record count. This excludes the final logical record from browsing,
  row counts, SQL, and data-quality checks. An abbreviated final row labeled
  `TRAILER` or `FOOTER` is detected automatically. Source edits preserve
  the trailer as written. Supported encodings include UTF-8, UTF-16 with a byte
  order mark, and Windows-1252.
- Select a file in **Open files** to show its data tab. The sidebar lists
  each file next to its SQL table name. The data tab reads pages directly
  from the source. **Count rows** scans the
  file in the background. The text in each grid cell is a preview, and CSV
  exports include the full values.
- A new file gets a short name such as `t1` and opens with
  `SELECT * FROM t1 LIMIT 100` ready to run. Use **Run query** or **Ctrl+Enter**.
  The editor supports selected SQL, line numbers, syntax highlighting, and
  suggestions. Use **Ctrl+Space** to open suggestions and **Enter** or **Tab**
  to accept one. The SQL tab shows the current step and elapsed seconds while
  a query runs.
- Use **Export query CSV** to write the full output of one selected or entered
  `SELECT` statement to a separate file. The grid displays up to 1,000 query
  results and may show fewer for wide rows.
- In the data grid or query results, click to select one cell. Move the
  selection with the arrow keys and press **Ctrl+C** to copy the cell's
  full text. Use Ctrl-click or Shift-click to select rows and **Ctrl+C** to
  copy them as tab-separated text. Right-click for **Copy cell**, **Copy
  selected rows**, or **Copy rows with headers**.

## SQLite examples

Open two files with a common `roll_number` column. In this example `t1`
contains student enrollments and `t2` contains advisors. The app keeps CSV
columns as text, so IDs retain their leading zeros.

```sql
SELECT e.roll_number, e.student, a.advisor
FROM t1 AS e
LEFT JOIN t2 AS a ON e.roll_number = a.roll_number
ORDER BY e.roll_number;
```

Use `EXISTS` or `NOT EXISTS` to see which enrollments have an advisor or lack
one. The `NOT EXISTS` example includes unmatched enrollments.

```sql
SELECT e.roll_number, e.student
FROM t1 AS e
WHERE NOT EXISTS (
    SELECT 1 FROM t2 AS a WHERE a.roll_number = e.roll_number
);
```

Find repeated keys across the file.

```sql
SELECT roll_number, COUNT(*) AS occurrences
FROM t1
WHERE roll_number IS NOT NULL
GROUP BY roll_number
HAVING COUNT(*) > 1;
```

Use `PRAGMA table_info(t1)` to inspect columns and `EXPLAIN QUERY PLAN SELECT *
FROM t1` to inspect a query. SQLite supports `INNER`, `LEFT`, `CROSS`, and
self-joins, CTEs, window functions, and set operations. `RIGHT` and
`FULL OUTER` joins require SQLite 3.39 or newer. Use
`SELECT sqlite_version()` to check the version.
[SQLite SELECT reference](https://www.sqlite.org/lang_select.html) Â·
[SQLite 3.39 release notes](https://www.sqlite.org/releaselog/3_39_0.html)

For SQL copied from the main branch, use SQLite equivalents.

| DuckDB syntax | Single-file edition |
| --- | --- |
| `SEMI JOIN`, `ANTI JOIN` | `EXISTS`, `NOT EXISTS` |
| `TRY_CAST(score AS REAL)` | `CASE WHEN score REGEXP '^[0-9]+$' THEN CAST(score AS REAL) END` for integer-form scores |
| `DESCRIBE t1` | `PRAGMA table_info(t1)` |
| `COPY (SELECT ...) TO ...` | **Export query CSV** |
| `QUALIFY` | Put the window calculation in a CTE and filter it with `WHERE` |

For bulk edits, create a writable session copy, then export your result.

```sql
CREATE TEMP TABLE enrollment_work AS SELECT * FROM t1;
UPDATE enrollment_work SET status = 'Reviewed' WHERE status = 'Pending';
SELECT * FROM enrollment_work;
```

To export this example, select only the last `SELECT` and click
**Export query CSV**.

## Check data quality and save changes

- In a data tab, open **NULL and duplicates** and pick a check. For **Missing
  values**, select one or more columns and choose SQL NULL, empty text, or
  whitespace. For **Duplicate values**, select one column to find repeated
  non-NULL values. The dialog shows elapsed time and can export all matches.
  Use a SQL `WHERE` clause to filter for an exact value.
- If a missing-value scan finds records with a different field count, it
  skips those records and reports the total skipped and the first affected
  record, including the expected and actual field counts. The preview and
  export include matches from correctly shaped records. Record numbers count
  the header and treat quoted multiline records as one record. SQL queries
  and saves require a consistent field count.
- Select a cell in the Data Viewer and click **Update field** to change the
  selected record, even if other records have the same employee ID. The
  dialog starts with the selected column and current value. With no cell or
  row selected, **Update field** can find a record by an exact key.
- In SQL you can update multiple fields in the same record using quoted values or `NULL`.
  An exact key must match one record. Confirm the save to replace the source.

```sql
UPDATE t1
SET status = 'Complete', score = '95'
WHERE roll_number = '001';
```

The app writes a temporary sibling file and preserves the original bytes
outside the edited fields, including the file encoding, separators, and line
endings. The source remains in place if a key is missing or duplicated.

## Storage and large files

The grid and the default SQL preview read records directly from the CSV.
Use **Prepare SQL** in the file's SQL tab to build a temporary SQLite copy
when you're ready for larger queries. A query that needs the full source
also prepares it automatically. Preparation adds an index on one detected
ID column, prioritizing `Employee_ID`, roll numbers, worker IDs, and
`ID`. Exact lookups and joins on that column can use the index.

The app reuses the prepared copy for the rest of the session, including data
pages, row counts, and missing-value checks. Closing the app discards that
copy. The first preparation and large sorts or joins can require significant
temporary disk space. In-place CSV edits need enough free space on the source
drive for a rewritten copy.

## License

MIT. See [LICENSE](LICENSE).
