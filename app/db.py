import pymssql
import os
from contextlib import closing

def get_connection():
    return pymssql.connect(
        server="sql.bsite.net\\MSSQL2016",
        user="sonuray_sonuray_",
        password=os.getenv("DB_PASSWORD"),
        database="sonuray_sonuray_", login_timeout=10, timeout=30
    )

def execute_sql(sql):
    with closing(get_connection()) as conn, closing(conn.cursor(as_dict=True)) as cursor:
        cursor.execute(sql)
        return cursor.fetchall()


def check_database():
    with closing(get_connection()) as conn, closing(conn.cursor()) as cursor:
        cursor.execute("SELECT 1")
        return cursor.fetchone()[0] == 1
