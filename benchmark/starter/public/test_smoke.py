import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app


def test_first_order(tmp_path, monkeypatch):
    db = tmp_path / "smoke.sqlite"
    with sqlite3.connect(db) as connection:
        for name in ("schema.sql", "seed.sql"):
            connection.executescript(Path(name).read_text())
    monkeypatch.setenv("BENCHMARK_DB", str(db))
    with TestClient(app) as client:
        response = client.get("/customers/1/orders", params={"limit": 1})
    assert response.status_code == 200
    assert response.json()["items"] == [
        {"id": 12, "status": "paid", "created_at": "2025-01-03T00:00:00Z", "total_pence": 660}
    ]
    assert response.json()["next_cursor"]
