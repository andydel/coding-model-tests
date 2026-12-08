import base64
import binascii
import json
from datetime import datetime
from typing import Annotated, Literal

from fastapi import HTTPException, Path as RoutePath, Query

from app.main import app, connect

Status = Literal["pending", "paid", "cancelled"]


def encode_cursor(customer_id, status, row):
    value = [customer_id, status, row["created_at"], row["id"]]
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


def decode_cursor(cursor, customer_id, status):
    try:
        raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
        owner, filter_value, timestamp, order_id = json.loads(raw)
        if (
            type(owner) is not int or owner != customer_id or filter_value != status
            or type(order_id) is not int or not 1 <= order_id <= 2**63 - 1 or len(timestamp) != 20
        ):
            raise ValueError
        datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ")
        return timestamp, order_id
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        raise HTTPException(400, "Invalid cursor") from None


@app.get("/customers/{customer_id}/orders")
def list_orders(
    customer_id: Annotated[int, RoutePath(gt=0)],
    status: Status | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
):
    if customer_id > 2**63 - 1:
        raise HTTPException(404, "Unknown customer")
    conditions = ["customer_id = ?"]
    parameters = [customer_id]
    if status is not None:
        conditions.append("status = ?")
        parameters.append(status)
    if cursor is not None:
        conditions.append("(created_at, id) < (?, ?)")
        parameters.extend(decode_cursor(cursor, customer_id, status))
    parameters.append(limit + 1)
    where = " AND ".join(conditions)
    with connect() as db:
        if not db.execute("SELECT 1 FROM customers WHERE id = ?", (customer_id,)).fetchone():
            raise HTTPException(404, "Unknown customer")
        rows = db.execute(f"""
            WITH page AS (
                SELECT id, status, created_at FROM orders WHERE {where}
                ORDER BY created_at DESC, id DESC LIMIT ?
            )
            SELECT page.id, page.status, page.created_at,
                   COALESCE(SUM(i.quantity * i.unit_price_pence), 0) AS total_pence
            FROM page LEFT JOIN order_items AS i ON i.order_id = page.id
            GROUP BY page.id, page.status, page.created_at
            ORDER BY page.created_at DESC, page.id DESC
        """, parameters).fetchall()
    items = [dict(row) for row in rows[:limit]]
    return {
        "items": items,
        "next_cursor": encode_cursor(customer_id, status, items[-1]) if len(rows) > limit else None,
    }
