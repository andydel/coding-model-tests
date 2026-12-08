import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "hidden.sqlite"
    with sqlite3.connect(db) as connection:
        connection.executescript(Path("schema.sql").read_text())
        connection.executescript(Path("grading/seed.sql").read_text())
    monkeypatch.setenv("BENCHMARK_DB", str(db))
    with TestClient(app) as session:
        yield session


def page(client, customer=1, **params):
    response = client.get(f"/customers/{customer}/orders", params=params)
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {"items", "next_cursor"}
    return data


def test_full_walk(client):
    data = page(client, limit=1)
    items = []
    for _ in range(6):
        items.extend(data["items"])
        if data["next_cursor"] is None:
            break
        assert isinstance(data["next_cursor"], str) and data["next_cursor"]
        data = page(client, limit=1, cursor=data["next_cursor"])
    assert data["next_cursor"] is None
    expected = [
        (14, "paid", 3, 36), (12, "paid", 3, 660), (11, "paid", 3, 0),
        (13, "pending", 2, 10), (15, "paid", 1, 0),
    ]
    assert items == [
        dict(id=id_, status=status, created_at=f"2025-01-0{day}T00:00:00Z", total_pence=total)
        for id_, status, day, total in expected
    ]


def test_filter_exact_boundary_and_reuse(client):
    cursor = page(client, status="paid", limit=2)["next_cursor"]
    next_page = page(client, status="paid", limit=2, cursor=cursor)
    assert [row["id"] for row in next_page["items"]] == [11, 15]
    assert next_page["next_cursor"] is None
    assert page(client, status="paid", limit=2, cursor=cursor) == next_page
    smaller = page(client, status="paid", limit=1, cursor=cursor)
    assert [row["id"] for row in smaller["items"]] == [11]
    assert smaller["next_cursor"]


@pytest.mark.parametrize("cursor", ["", "!!!", "e30="])
def test_invalid_cursor(client, cursor):
    assert client.get("/customers/1/orders", params={"cursor": cursor}).status_code == 400


def test_cursor_binding(client):
    cursor = page(client, status="paid", limit=1)["next_cursor"]
    for customer, status in [(2, "paid"), (1, "pending"), (1, None)]:
        params = {"cursor": cursor}
        if status:
            params["status"] = status
        assert client.get(f"/customers/{customer}/orders", params=params).status_code == 400


def test_empty_and_unknown(client):
    assert client.get("/customers/99/orders").status_code == 404
    for data in (page(client, 3), page(client, status="cancelled")):
        assert data == {"items": [], "next_cursor": None}


@pytest.mark.parametrize("params,count", [({}, 20), ({"limit": 1}, 1), ({"limit": 100}, 100)])
def test_valid_limits(client, params, count):
    data = page(client, 4, **params)
    assert len(data["items"]) == count and data["next_cursor"]
    assert [row["id"] for row in data["items"]] == list(range(204, 204-count, -1))


@pytest.mark.parametrize("url", [
    "/customers/1/orders?limit=0", "/customers/1/orders?limit=101",
    "/customers/1/orders?limit=1.5", "/customers/1/orders?status=bogus",
    "/customers/0/orders", "/customers/-1/orders", "/customers/foo/orders",
])
def test_validation(client, url):
    assert client.get(url).status_code == 422
