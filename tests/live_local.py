"""Optional local runner for machines without the native pymssql driver."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytds
from dotenv import load_dotenv


class DictCursor:
    def __init__(self, cursor):
        self.cursor = cursor

    def execute(self, sql):
        self.cursor.execute(sql)

    def fetchall(self):
        names = [column[0] for column in self.cursor.description]
        return [dict(zip(names, row)) for row in self.cursor.fetchall()]

    def close(self):
        self.cursor.close()


class Connection:
    def __init__(self, **options):
        self.conn = pytds.connect(readonly=True, **options)

    def cursor(self, as_dict=False):
        cursor = self.conn.cursor()
        return DictCursor(cursor) if as_dict else cursor

    def close(self):
        self.conn.close()


if __name__ == "__main__":
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", interpolate=False)
    # Substitute only in this standalone test process.
    sys.modules["pymssql"] = SimpleNamespace(connect=Connection, Error=pytds.Error)
    from tests.live_questions import main

    main()
