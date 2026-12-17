# Query checks

Install requirements-test.txt and run `python -m pytest -q`. The 50 cases in
questions.txt contain a question, the simulated SQL completion without SELECT,
and the expected SQLite rows. The application never reads this file. Tests
exercise /ask, prompt assembly, SQL validation, execution on sample data,
and response handling. They do not measure Groq's SQL accuracy.

The opt-in live_questions module uses API quota, sends questions and schema
metadata to Groq, and runs model and reference SELECTs on the configured SQL Server.
Only use with authorization for this data sharing and a read-only database login.
No history is saved. Review mismatches for column order, tied rankings or valid
alternative interpretations. A match on empty results is not proof of correctness.

For a local machine without a working native pymssql driver, install the test
dependencies and run `python -m tests.live_local` from the repository root.
This runs the same live checks with python-tds, loading GROQ_API_KEY and
DB_PASSWORD from the environment or the ignored .env file. Never commit keys.
The read-only connection flag is a routing hint. Use a read-only SQL login.
