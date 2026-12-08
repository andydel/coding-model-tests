INSERT INTO customers VALUES (1), (2), (3);
INSERT INTO orders VALUES
 (11, 1, 'paid', '2025-01-03T00:00:00Z'),
 (12, 1, 'paid', '2025-01-03T00:00:00Z'),
 (13, 1, 'pending', '2025-01-02T00:00:00Z'),
 (21, 2, 'cancelled', '2025-01-04T00:00:00Z');
INSERT INTO order_items VALUES (1, 12, 2, 300), (2, 12, 3, 20), (3, 13, 1, 10);
