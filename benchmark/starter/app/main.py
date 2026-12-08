import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI

app = FastAPI()


@contextmanager
def connect():
    path = Path(os.environ.get("BENCHMARK_DB", "orders.sqlite")).resolve()
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()
