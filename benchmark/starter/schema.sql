CREATE TABLE customers (id INTEGER PRIMARY KEY);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
    status TEXT NOT NULL CHECK (status IN ('pending', 'paid', 'cancelled')),
    created_at TEXT NOT NULL
);
CREATE TABLE order_items (
    id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id),
    quantity INTEGER NOT NULL, unit_price_pence INTEGER NOT NULL
);
CREATE INDEX orders_page ON orders(customer_id, created_at DESC, id DESC);
CREATE INDEX orders_status_page ON orders(customer_id, status, created_at DESC, id DESC);
CREATE INDEX items_order ON order_items(order_id);
