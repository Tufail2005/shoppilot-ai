-- =========================================================
-- ShopPilot AI development seed
--
-- This file is safe to replay. A second run against the same
-- database inserts nothing new and never rewrites live state:
--
--   * auth users: an existing id is reused only when its email
--     still matches the seeded identity; roles, names and
--     credentials are never overwritten.
--   * products: an existing id is left untouched (price, stock,
--     name). A seeded SKU owned by a different id, or a seeded id
--     carrying a different SKU, is an incompatible identity and
--     aborts the seed with a diagnostic.
--   * orders: an existing id is left untouched (owner, status,
--     total). Line items are created only for orders inserted by
--     the current execution, so a re-run cannot duplicate them.
--   * tickets: ON CONFLICT DO NOTHING preserves status,
--     priority and assignment.
--
-- The whole file is one transaction: an incompatible identity or
-- any other failure leaves no partially seeded fixture.
-- =========================================================

BEGIN;

-- =========================================================
-- Seed placeholder users for database testing
-- These users cannot sign in.
-- =========================================================

-- Seed the placeholder auth users and adjust the profiles the signup
-- trigger creates for them. A re-seed must never rewrite an existing
-- profile: roles, identities and credentials belong to the running
-- system, not to the seed. The role is applied only when this run
-- actually inserted the auth user.
--
-- A DO block is required rather than a CTE: the profile row is created
-- by the signup trigger inside the INSERT, and a single-statement CTE
-- snapshot would not see it.
DO $$
DECLARE
    seeded RECORD;
    existing_email text;
    email_owner uuid;
BEGIN
    FOR seeded IN
        SELECT *
        FROM (VALUES
            (
                '4447a78a-8b83-4982-8e1e-18f894115645'::uuid,
                'admintest@gmail.com'::text,
                'Admin Test'::text,
                'admin'::public.user_role
            ),
            -- Legacy support-agent accounts are seeded as customers since
            -- Phase 6.9.3 (M4 demotes the role). Phase 6.9.5 removed
            -- every ticket assignment reference to them; they are
            -- retained as legacy placeholders pending an approved
            -- cleanup. Do not delete user data without approval.
            (
                '7a23da22-763c-4d79-a03d-70d044c44f38',
                'agenttest@gmail.com',
                'Agent Test',
                'customer'::public.user_role
            ),
            (
                'a8add1a9-697d-405d-9870-1b7dd5ea4e3b',
                'customertest@gmail.com',
                'Customer Test',
                'customer'::public.user_role
            ),
            (
                '64a8fb47-6be3-4755-9157-f05a30b1c1d0',
                'alice@gmail.com',
                'Alice Johnson',
                'admin'::public.user_role
            ),
            (
                'd7cc6c41-6dee-4ae0-a9a1-e1997c2ac6fe',
                'bob@gmail.com',
                'Bob Smith',
                'customer'::public.user_role
            ),
            (
                '0b89b138-8b5f-4d7f-b5c2-ce673679c300',
                'carol@gmail.com',
                'Carol Williams',
                'customer'::public.user_role
            ),
            (
                'f5b1e608-eadb-40e2-a78b-aa02c14f4854',
                'david-brown@shoppilot.invalid',
                'David Brown',
                'customer'::public.user_role
            ),
            (
                '6e0e2989-4b1b-4549-b2f6-bc7c3dc317b1',
                'emma@gmail.com',
                'Emma Davis',
                'customer'::public.user_role
            )
        ) AS v (id, email, full_name, role)
    LOOP
        SELECT email INTO existing_email
        FROM auth.users
        WHERE id = seeded.id;

        IF FOUND THEN
            -- The id exists. It must be the seeded identity, otherwise a
            -- different account would silently inherit the fixture's
            -- profile. Nothing is overwritten: the live profile stays.
            IF existing_email IS DISTINCT FROM seeded.email THEN
                RAISE EXCEPTION
                    'Seed user % already exists with email % (expected %)',
                    seeded.id, existing_email, seeded.email
                    USING ERRCODE = 'unique_violation';
            END IF;

            CONTINUE;
        END IF;

        -- The id is free, but the seeded email may already belong to a
        -- different account. Inserting would either violate the unique
        -- email index or, worse, attach the fixture to a real identity.
        SELECT id INTO email_owner
        FROM auth.users
        WHERE email = seeded.email
          AND id <> seeded.id;

        IF FOUND THEN
            RAISE EXCEPTION
                'Seed user email % belongs to id % (expected %)',
                seeded.email, email_owner, seeded.id
                USING ERRCODE = 'unique_violation';
        END IF;

        -- An orphan profile for this id would make the signup trigger's
        -- INSERT fail with a duplicate key. Fail with the real reason.
        IF EXISTS (SELECT 1 FROM public.profiles WHERE id = seeded.id) THEN
            RAISE EXCEPTION
                'Seed profile % exists without a matching auth user',
                seeded.id
                USING ERRCODE = 'unique_violation';
        END IF;

        INSERT INTO auth.users (id, email, raw_user_meta_data)
        VALUES (
            seeded.id,
            seeded.email,
            jsonb_build_object('full_name', seeded.full_name)
        );

        UPDATE public.profiles
        SET role = seeded.role,
            full_name = seeded.full_name
        WHERE id = seeded.id;
    END LOOP;
END
$$;


-- =========================================================
-- Products
-- =========================================================

DO $$
DECLARE
    seeded RECORD;
    existing_sku text;
    sku_owner uuid;
    has_currency boolean;
BEGIN
    SELECT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'products'
          AND column_name = 'currency'
    ) INTO has_currency;

    FOR seeded IN
        SELECT *
        FROM (VALUES
            ('10000000-0000-0000-0000-000000000001'::uuid, 'TSHIRT-001'::text, 'Classic Black T-Shirt'::text, 'Cotton everyday t-shirt'::text, 199.90::numeric(12, 2), 100::integer, 'Clothing'::text),
            ('10000000-0000-0000-0000-000000000002', 'TSHIRT-002', 'Classic White T-Shirt', 'Cotton everyday t-shirt', 199.90, 120, 'Clothing'),
            ('10000000-0000-0000-0000-000000000003', 'JEANS-001', 'Slim Fit Jeans', 'Blue slim-fit denim', 499.90, 70, 'Clothing'),
            ('10000000-0000-0000-0000-000000000004', 'HOODIE-001', 'Gray Hoodie', 'Fleece hoodie', 399.90, 50, 'Clothing'),
            ('10000000-0000-0000-0000-000000000005', 'SHOE-001', 'Everyday Sneakers', 'Casual sneakers', 599.90, 40, 'Footwear'),
            ('10000000-0000-0000-0000-000000000006', 'SHOE-002', 'Running Shoes', 'Lightweight running shoes', 799.90, 35, 'Footwear'),
            ('10000000-0000-0000-0000-000000000007', 'BAG-001', 'Urban Backpack', 'Water-resistant backpack', 449.90, 60, 'Accessories'),
            ('10000000-0000-0000-0000-000000000008', 'CAP-001', 'Classic Cap', 'Adjustable cotton cap', 149.90, 90, 'Accessories'),
            ('10000000-0000-0000-0000-000000000009', 'BELT-001', 'Leather Belt', 'Genuine leather belt', 299.90, 45, 'Accessories'),
            ('10000000-0000-0000-0000-000000000010', 'WALLET-001', 'Slim Wallet', 'Minimal leather wallet', 249.90, 55, 'Accessories'),
            ('10000000-0000-0000-0000-000000000011', 'JACKET-001', 'Denim Jacket', 'Classic denim jacket', 699.90, 25, 'Clothing'),
            ('10000000-0000-0000-0000-000000000012', 'SHORTS-001', 'Casual Shorts', 'Lightweight summer shorts', 249.90, 65, 'Clothing'),
            ('10000000-0000-0000-0000-000000000013', 'SOCKS-001', 'Sport Socks', 'Pack of 3', 99.90, 200, 'Clothing'),
            ('10000000-0000-0000-0000-000000000014', 'WATCH-001', 'Minimal Watch', 'Minimal analog watch', 899.90, 20, 'Accessories'),
            ('10000000-0000-0000-0000-000000000015', 'SUN-001', 'Classic Sunglasses', 'UV protected sunglasses', 349.90, 80, 'Accessories'),
            ('10000000-0000-0000-0000-000000000016', 'PERF-001', 'Fresh Eau de Parfum', 'Fresh everyday fragrance', 549.90, 35, 'Beauty'),
            ('10000000-0000-0000-0000-000000000017', 'CARE-001', 'Face Wash', 'Gentle daily face wash', 129.90, 100, 'Beauty'),
            ('10000000-0000-0000-0000-000000000018', 'CARE-002', 'Moisturizer', 'Daily moisturizer', 189.90, 85, 'Beauty'),
            ('10000000-0000-0000-0000-000000000019', 'HOME-001', 'Travel Mug', 'Insulated stainless steel mug', 229.90, 70, 'Home'),
            ('10000000-0000-0000-0000-000000000020', 'HOME-002', 'Desk Lamp', 'LED desk lamp', 319.90, 30, 'Home')
        ) AS v (id, sku, name, description, price, stock, category)
    LOOP
        SELECT sku INTO existing_sku
        FROM public.products
        WHERE id = seeded.id;

        IF FOUND THEN
            -- Existing product: preserve every live modification. Only an
            -- identity mismatch is unsafe, because the seeded order items
            -- reference this id.
            IF existing_sku IS DISTINCT FROM seeded.sku THEN
                RAISE EXCEPTION
                    'Seed product % already exists with sku % (expected %)',
                    seeded.id, existing_sku, seeded.sku
                    USING ERRCODE = 'unique_violation';
            END IF;

            CONTINUE;
        END IF;

        SELECT id INTO sku_owner
        FROM public.products
        WHERE sku = seeded.sku;

        IF FOUND THEN
            RAISE EXCEPTION
                'Seed product sku % belongs to product id % (expected %)',
                seeded.sku, sku_owner, seeded.id
                USING ERRCODE = 'unique_violation';
        END IF;

        INSERT INTO public.products (
            id,
            sku,
            name,
            description,
            price,
            stock,
            category
        )
        VALUES (
            seeded.id,
            seeded.sku,
            seeded.name,
            seeded.description,
            CASE WHEN has_currency THEN seeded.price ELSE round(seeded.price / 10, 2) END,
            seeded.stock,
            seeded.category
        );
    END LOOP;
END
$$;


-- =========================================================
-- Orders and order items
-- =========================================================

-- One statement: line items exist only for orders this execution
-- inserted. An existing order keeps its owner, status and total, and
-- its items are never touched (so a re-run cannot duplicate them and
-- an incomplete order is not silently repaired).
WITH seeded_orders (id, customer_id, status, total) AS (
    VALUES
    -- Customer Test
    (
        '20000000-0000-0000-0000-000000000001'::uuid,
        'a8add1a9-697d-405d-9870-1b7dd5ea4e3b'::uuid,
        'delivered'::public.order_status,
        64.98::numeric(12, 2)
    ),
    (
        '20000000-0000-0000-0000-000000000002',
        'a8add1a9-697d-405d-9870-1b7dd5ea4e3b',
        'pending',
        24.99
    ),
    (
        '20000000-0000-0000-0000-000000000003',
        'a8add1a9-697d-405d-9870-1b7dd5ea4e3b',
        'shipped',
        114.98
    ),

    -- Carol Williams
    (
        '20000000-0000-0000-0000-000000000004',
        '0b89b138-8b5f-4d7f-b5c2-ce673679c300',
        'processing',
        44.99
    ),
    (
        '20000000-0000-0000-0000-000000000005',
        '0b89b138-8b5f-4d7f-b5c2-ce673679c300',
        'confirmed',
        99.98
    ),
    (
        '20000000-0000-0000-0000-000000000006',
        '0b89b138-8b5f-4d7f-b5c2-ce673679c300',
        'cancelled',
        39.99
    ),

    -- David Brown
    (
        '20000000-0000-0000-0000-000000000007',
        'f5b1e608-eadb-40e2-a78b-aa02c14f4854',
        'delivered',
        69.98
    ),
    (
        '20000000-0000-0000-0000-000000000008',
        'f5b1e608-eadb-40e2-a78b-aa02c14f4854',
        'shipped',
        67.98
    ),
    (
        '20000000-0000-0000-0000-000000000009',
        'f5b1e608-eadb-40e2-a78b-aa02c14f4854',
        'pending',
        31.99
    ),

    -- Emma Davis
    (
        '20000000-0000-0000-0000-000000000010',
        '6e0e2989-4b1b-4549-b2f6-bc7c3dc317b1',
        'delivered',
        41.98
    ),
    (
        '20000000-0000-0000-0000-000000000011',
        '6e0e2989-4b1b-4549-b2f6-bc7c3dc317b1',
        'processing',
        69.99
    ),
    (
        '20000000-0000-0000-0000-000000000012',
        '6e0e2989-4b1b-4549-b2f6-bc7c3dc317b1',
        'confirmed',
        49.98
    )
),
inserted_orders AS (
    INSERT INTO public.orders (
        id,
        customer_id,
        status,
        total
    )
    SELECT id, customer_id, status, total
    FROM seeded_orders
    ON CONFLICT (id) DO NOTHING
    RETURNING id
),
seeded_items (order_id, product_id, quantity, price) AS (
    VALUES
    -- Customer Test: delivered
    (
        '20000000-0000-0000-0000-000000000001'::uuid,
        '10000000-0000-0000-0000-000000000001'::uuid,
        1::integer,
        19.99::numeric(12, 2)
    ),
    (
        '20000000-0000-0000-0000-000000000001',
        '10000000-0000-0000-0000-000000000007',
        1,
        44.99
    ),

    -- Customer Test: pending
    (
        '20000000-0000-0000-0000-000000000002',
        '10000000-0000-0000-0000-000000000010',
        1,
        24.99
    ),

    -- Customer Test: shipped
    (
        '20000000-0000-0000-0000-000000000003',
        '10000000-0000-0000-0000-000000000006',
        1,
        79.99
    ),
    (
        '20000000-0000-0000-0000-000000000003',
        '10000000-0000-0000-0000-000000000015',
        1,
        34.99
    ),

    -- Carol Williams: processing
    (
        '20000000-0000-0000-0000-000000000004',
        '10000000-0000-0000-0000-000000000007',
        1,
        44.99
    ),

    -- Carol Williams: confirmed
    (
        '20000000-0000-0000-0000-000000000005',
        '10000000-0000-0000-0000-000000000003',
        2,
        49.99
    ),

    -- Carol Williams: cancelled
    (
        '20000000-0000-0000-0000-000000000006',
        '10000000-0000-0000-0000-000000000004',
        1,
        39.99
    ),

    -- David Brown: delivered
    (
        '20000000-0000-0000-0000-000000000007',
        '10000000-0000-0000-0000-000000000005',
        1,
        59.99
    ),
    (
        '20000000-0000-0000-0000-000000000007',
        '10000000-0000-0000-0000-000000000013',
        1,
        9.99
    ),

    -- David Brown: shipped
    (
        '20000000-0000-0000-0000-000000000008',
        '10000000-0000-0000-0000-000000000016',
        1,
        54.99
    ),
    (
        '20000000-0000-0000-0000-000000000008',
        '10000000-0000-0000-0000-000000000017',
        1,
        12.99
    ),

    -- David Brown: pending
    (
        '20000000-0000-0000-0000-000000000009',
        '10000000-0000-0000-0000-000000000020',
        1,
        31.99
    ),

    -- Emma Davis: delivered
    (
        '20000000-0000-0000-0000-000000000010',
        '10000000-0000-0000-0000-000000000019',
        1,
        22.99
    ),
    (
        '20000000-0000-0000-0000-000000000010',
        '10000000-0000-0000-0000-000000000018',
        1,
        18.99
    ),

    -- Emma Davis: processing
    (
        '20000000-0000-0000-0000-000000000011',
        '10000000-0000-0000-0000-000000000011',
        1,
        69.99
    ),

    -- Emma Davis: confirmed
    (
        '20000000-0000-0000-0000-000000000012',
        '10000000-0000-0000-0000-000000000002',
        1,
        19.99
    ),
    (
        '20000000-0000-0000-0000-000000000012',
        '10000000-0000-0000-0000-000000000009',
        1,
        29.99
    )
)
INSERT INTO public.order_items (
    order_id,
    product_id,
    quantity,
    price
)
SELECT si.order_id, si.product_id, si.quantity, si.price
FROM seeded_items si
JOIN inserted_orders io ON io.id = si.order_id;


-- =========================================================
-- Tickets
-- =========================================================

INSERT INTO public.tickets (
    id,
    customer_id,
    order_id,
    subject,
    description,
    status,
    priority,
    assigned_to_type
)
VALUES
(
    '30000000-0000-0000-0000-000000000001',
    'a8add1a9-697d-405d-9870-1b7dd5ea4e3b',
    '20000000-0000-0000-0000-000000000001',
    'Delivery confirmation',
    'Please confirm the delivery details for my order.',
    'resolved',
    'medium',
    'ai'
),
(
    '30000000-0000-0000-0000-000000000002',
    'a8add1a9-697d-405d-9870-1b7dd5ea4e3b',
    '20000000-0000-0000-0000-000000000002',
    'Pending order update',
    'My order is still pending. Can you provide an update?',
    'in_progress',
    'medium',
    'ai'
),
(
    '30000000-0000-0000-0000-000000000003',
    '0b89b138-8b5f-4d7f-b5c2-ce673679c300',
    '20000000-0000-0000-0000-000000000004',
    'Backpack delivery update',
    'I would like an update on my backpack order.',
    'open',
    'high',
    'ai'
),
(
    '30000000-0000-0000-0000-000000000004',
    '0b89b138-8b5f-4d7f-b5c2-ce673679c300',
    '20000000-0000-0000-0000-000000000006',
    'Refund for cancelled order',
    'Please explain the refund process for my cancelled order.',
    'open',
    'high',
    'ai'
),
(
    '30000000-0000-0000-0000-000000000005',
    'f5b1e608-eadb-40e2-a78b-aa02c14f4854',
    '20000000-0000-0000-0000-000000000007',
    'Delivered order question',
    'I have a question about the items in my delivered order.',
    'closed',
    'low',
    'ai'
),
(
    '30000000-0000-0000-0000-000000000006',
    'f5b1e608-eadb-40e2-a78b-aa02c14f4854',
    '20000000-0000-0000-0000-000000000008',
    'Tracking information',
    'Please provide the latest tracking information.',
    'in_progress',
    'medium',
    'ai'
),
(
    '30000000-0000-0000-0000-000000000007',
    '6e0e2989-4b1b-4549-b2f6-bc7c3dc317b1',
    '20000000-0000-0000-0000-000000000010',
    'Delivery confirmation',
    'I would like to verify the delivery of my order.',
    'resolved',
    'low',
    'ai'
),
(
    '30000000-0000-0000-0000-000000000008',
    '6e0e2989-4b1b-4549-b2f6-bc7c3dc317b1',
    '20000000-0000-0000-0000-000000000011',
    'Order processing delay',
    'My jacket order is still processing. Can you check it?',
    'open',
    'medium',
    'ai'
)
-- Existing tickets are never rewritten by a re-seed: this preserves
-- valid admin assignments, ticket status and every other live change.
ON CONFLICT (id) DO NOTHING;

COMMIT;
