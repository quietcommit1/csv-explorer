# CSV Explorer

CSV Explorer is an offline desktop app for browsing large CSV and delimited
files, joining files with DuckDB SQL, checking data quality, exporting query
results, and saving targeted edits. Values such as `0000123` and `001.00`
are read as text.

- [Install or build](#run-from-source)
- [Open and inspect files](#open-and-inspect)
- [SQL reference and examples](#sql-reference)
- [Check for missing values and duplicates](#data-quality)
- [Save edits to the original CSV](#save-edits-to-the-original-csv)
- [Work with large files](#files-up-to-50-gb)

## Run from source

Use Python 3.10 or newer. The two direct runtime dependencies are
`PySide6-Essentials` for the desktop UI and `duckdb` for CSV and SQL queries.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
cd src
..\.venv\Scripts\python.exe -m csv_explorer.app
```

On macOS and Linux, run the following from the repo folder.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cd src
../.venv/bin/python -m csv_explorer.app
```

## Build the Windows executable

Run the following from the repo folder on a Windows laptop with Python installed.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-build.txt
.\.venv\Scripts\python.exe build_exe.py
```

The build writes `dist/windows/CSV Explorer.exe`. Copy the executable to another
compatible Windows laptop to run it.

## Open and inspect

- **Open CSV** opens CSV, TSV, TXT, PSV, and other delimited text files. It
  detects the encoding and separator and shows progress while loading in the
  background. **File → Open with options** lets you choose the separator,
  override the encoding, or open a headerless file. Automatic encoding
  detection covers UTF-8, UTF-16 with a byte order mark, and Windows-1252.
- The file gets a data tab and a SQL tab. The SQL tab opens with a 100-row
  preview query ready to run. Short SQL names such as `t1` and `t2` appear
  in the tabs and beside the source name.
- The data grid supports paging in batches of 100, 1,000, or 10,000 rows.
  **Count rows** scans the source on demand. Later pages can take longer
  because a CSV has no row index.
- The SQL editor has line numbers, syntax highlighting, and a resizable
  results pane. Press **Run query** or **Ctrl+Enter** to run the editor or
  only the highlighted SQL. Table and column suggestions appear as you type.
  Use **Ctrl+Space** to show suggestions and **Enter** or **Tab** to accept one.
- Use SQL `WHERE` to filter rows. The grid filter controls are currently
  hidden. For a source build, set `ENABLE_COLUMN_FILTERS = True` in
  [data_view.py](src/csv_explorer/ui/data_view.py) to restore them.

## SQL reference

Opened CSVs are DuckDB views with text columns. You can join any files open in
the same app session, query a file twice using aliases, and use the DuckDB
functions available in your installed version. The editor and record checks
display up to 1,000 result rows, with fewer rows for very wide results. Use
`COPY` or **Export all matches** when you need the complete result.

| Task | SQL |
| --- | --- |
| Browse, filter, and sort | `SELECT`, `DISTINCT`, `WHERE`, `IN`, `BETWEEN`, `LIKE`, `ORDER BY`, `LIMIT`, `OFFSET` |
| Summarize or reshape data | `COUNT`, `SUM`, `AVG`, `MIN`, `MAX`, `GROUP BY`, `HAVING`, `SUMMARIZE`, `PIVOT`, `UNPIVOT` |
| Clean or calculate values for a result | `TRIM`, `LOWER`, `REPLACE`, `COALESCE`, `NULLIF`, `CASE`, `CAST`, `TRY_CAST`, regular expressions, date functions |
| Combine or compare files | Joins, `UNION`, `UNION ALL`, `INTERSECT`, `EXCEPT` |
| Break down a complex query | `WITH` common table expressions, subqueries, `EXISTS`, `NOT EXISTS` |
| Rank or calculate across rows | `ROW_NUMBER`, `RANK`, `LAG`, `LEAD`, aggregates with `OVER`, and `QUALIFY` |
| Inspect the schema or execution plan | `DESCRIBE`, `EXPLAIN`, `EXPLAIN ANALYZE` |
| Work on a session copy | `CREATE TEMP TABLE … AS SELECT`, then `INSERT`, `UPDATE`, `DELETE`, or `ALTER TABLE` on the temporary table |
| Export a query | `COPY (SELECT …) TO 'new-file.csv' (FORMAT CSV, HEADER true)` |
| Save a change to a source CSV | A single `UPDATE` statement with literal values and one exact key equality matching a single record |

See the [DuckDB SQL reference](https://duckdb.org/docs/current/sql/introduction),
[join syntax](https://duckdb.org/docs/stable/sql/query_syntax/from), and
[window functions](https://duckdb.org/docs/stable/sql/functions/window_functions)
for more syntax. Automatic extension installation and loading are disabled
in the app. Functions that require extensions depend on what is available in
your DuckDB environment.

### Sample files

Save these examples to two files and open them in order in a fresh session.
Copy each SQL block into the editor and run it. The last example in
[Save edits](#save-edits-to-the-original-csv) updates the sample source file
after you confirm the save.

**enrollments.csv** becomes `t1`.

```csv
roll_number,student,section,score,enrolled_on,status
001,Ada,A,92,2026-07-01,Pending
002,Dev,B,88,2026-07-02,Complete
002,Dev,B,91,2026-07-03,Complete
003,Mira,A,,2026-07-03,Pending
```

**advisors.csv** becomes `t2`.

```csv
roll_number,advisor
001,Rao
002,Shah
004,Patel
```

### Filter, sort, and calculate

Use single quotes for values and double quotes for column names with spaces,
such as `"Roll Number"`. Keep ID comparisons as text to preserve leading
zeros. Use `TRY_CAST` for numeric or date calculations. It returns SQL NULL
for values that cannot be converted.

```sql
SELECT roll_number, student, TRY_CAST(score AS DECIMAL(10, 2)) AS score_value
FROM t1
WHERE status = 'Complete'
  AND TRY_CAST(enrolled_on AS DATE) >= DATE '2026-07-01'
ORDER BY score_value DESC
LIMIT 100;
```

### Join and compare files

| Join | What it returns |
| --- | --- |
| `INNER JOIN` or `JOIN` | Records that match on both sides |
| `LEFT JOIN` / `RIGHT JOIN` | Every record from the left or right file, respectively, with available matches |
| `FULL OUTER JOIN` | Matched records and unmatched records from both files |
| `SEMI JOIN` | Left-side records with at least one match |
| `ANTI JOIN` | Left-side records without a match |
| `CROSS JOIN` | Every possible pair |
| `ASOF JOIN` | At most one nearest qualifying match per left-side record, commonly used for time series |
| `POSITIONAL JOIN` | Pairs by physical row position, filling missing values at the end with NULL |
| `NATURAL JOIN` | Uses all column names shared by both inputs as the join keys |
| `LATERAL` | Lets a subquery use columns from an input listed before it |

Add the advisor to each enrollment and keep enrollments without an advisor.
Duplicate keys can produce multiple matched rows.

```sql
SELECT e.roll_number, e.student, a.advisor
FROM t1 AS e
LEFT JOIN t2 AS a ON e.roll_number = a.roll_number
ORDER BY e.roll_number, e.enrolled_on;
```

Compare which roll numbers exist in only one of the two files.

```sql
SELECT DISTINCT e.roll_number, 'enrollments only' AS side
FROM t1 AS e ANTI JOIN t2 AS a USING (roll_number)
UNION ALL
SELECT DISTINCT a.roll_number, 'advisors only' AS side
FROM t2 AS a ANTI JOIN t1 AS e USING (roll_number)
ORDER BY roll_number;
```

### Summarize data and select the latest record per key

```sql
SELECT section, COUNT(*) AS rows_in_section,
       COUNT(*) FILTER (WHERE score IS NULL) AS missing_scores,
       AVG(TRY_CAST(score AS DECIMAL(10, 2))) AS average_score
FROM t1
GROUP BY section
HAVING COUNT(*) >= 2
ORDER BY section;
```

```sql
WITH ranked AS (
    SELECT *,
           ROW_NUMBER() OVER (
               PARTITION BY roll_number
               ORDER BY TRY_CAST(enrolled_on AS DATE) DESC,
                        TRY_CAST(score AS DECIMAL(10, 2)) DESC
           ) AS row_rank
    FROM t1
)
SELECT roll_number, student, score, enrolled_on
FROM ranked
WHERE row_rank = 1
ORDER BY roll_number;
```

This returns one row per key for analysis or export. For real files with ties,
add an ordering column that decides which row to keep.

### Inspect a table or experiment on a temporary copy

```sql
DESCRIBE t1;
```

```sql
CREATE TEMP TABLE enrollment_work AS SELECT * FROM t1;
UPDATE enrollment_work SET status = 'Reviewed' WHERE status = 'Pending';
SELECT * FROM enrollment_work;
```

The temporary table lives in the current app session and can use ordinary
DuckDB table edits. SQL `INSERT`, `DELETE`, schema changes, and bulk
`UPDATE` apply to writable tables such as this copy. Use a separate export
path to keep the results.

### Export a full query result

Choose a new output file. Replace the destination with a full path to an
existing folder to control where the file lands.

```sql
COPY (
    SELECT e.roll_number, e.student, a.advisor
    FROM t1 AS e LEFT JOIN t2 AS a USING (roll_number)
) TO 'enrollment_report.csv' (FORMAT CSV, HEADER true);
```

## Data quality

1. Open the data tab and select **NULL and duplicates**.
2. For **Missing values**, choose columns and the values to check for. **ANY**
   matches a row if one selected column qualifies. **ALL** requires every
   selected column to qualify. An unquoted empty field is SQL NULL, a quoted
   empty field is empty text, and literal `NULL` is text. Whitespace-only
   fields have their own option.
3. For **Duplicate keys**, choose a key column such as an ID or roll number.
   A duplicate key is a non-NULL value that occurs more than once.
4. Use **Exact key value** to scope either check to one text value. Enter
   leading zeros as they appear in the file.
5. Choose **Export all matches** to save the complete result to a separate CSV.

The SQL equivalent for counting repeated keys is useful when you want a
count per key.

```sql
SELECT roll_number, COUNT(*) AS occurrences
FROM t1
WHERE roll_number IS NOT NULL
GROUP BY roll_number
HAVING COUNT(*) > 1
ORDER BY occurrences DESC, roll_number;
```

## Save edits to the original CSV

### Update one field from the data tab

1. Open the source file. In its data tab, choose **Update field**.
2. Choose the ID or roll-number column and enter the exact key. Select the
   field to change and enter its new text.
3. Choose **Save to original**. The app streams the CSV to a temporary file
   beside the source, checks that exactly one record matches, and atomically
   replaces the original after the copy is complete. Keep other writers out
   of the file during the save.

All bytes outside the edited fields are preserved, including the original
encoding, byte order mark, separators, line endings, and other fields’
quoting. The edited field retains its existing quotes, with quoting added
as needed for separators, quotes, line breaks, or an empty string. Missing
keys, duplicate keys, invalid records, and failed replacements leave the
original in place. In-place updates support single-character separators and
UTF-8, UTF-16 with a BOM, or Windows-1252.

### Update multiple fields from SQL

Run one `UPDATE` statement with quoted text values or SQL `NULL` in
`SET` and one equality with a nonempty text key in `WHERE`. The key must match
exactly one record. Confirm **Save** after reviewing the filename and key.
A blank text value is written as `''` in SQL. Use `NULL` to clear a field
to an unquoted empty value where the CSV format can represent it.

```sql
UPDATE t1
SET status = 'Complete', score = '95'
WHERE roll_number = '001';
```

## Files up to 50 GB

For UTF-8 files, the app queries the CSV in place. DuckDB can use temporary
disk for large operations and has a 4 GB engine memory setting. Query memory,
temporary disk use, and runtime depend on the query and data distribution.
Legacy encodings that need conversion use a UTF-8 working copy in the system
temporary directory.

Source edits use a full read and rewrite. For a 50 GB CSV, reserve roughly
another 50 GB on the source drive for the temporary save, plus room for a UTF-8
working copy when applicable. A preview limits the results shown. Operations
such as a full count, sort, or join can still scan the full source.

## License

MIT. See [LICENSE](LICENSE).
