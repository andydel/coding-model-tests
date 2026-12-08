INSERT INTO customers VALUES (1), (2), (3), (4);
INSERT INTO orders VALUES
 (11, 1, 'paid', '2025-01-03T00:00:00Z'),
 (12, 1, 'paid', '2025-01-03T00:00:00Z'),
 (13, 1, 'pending', '2025-01-02T00:00:00Z'),
 (14, 1, 'paid', '2025-01-03T00:00:00Z'),
 (15, 1, 'paid', '2025-01-01T00:00:00Z'),
 (21, 2, 'cancelled', '2025-01-04T00:00:00Z');
INSERT INTO order_items VALUES
 (1, 12, 2, 300), (2, 12, 3, 20), (3, 13, 1, 10), (4, 14, 4, 5), (5, 14, 2, 8);
WITH RECURSIVE ids(id) AS (VALUES (100) UNION ALL SELECT id+1 FROM ids WHERE id<204)
INSERT INTO orders SELECT id, 4, 'paid', '2025-01-01T00:00:00Z' FROM ids;
