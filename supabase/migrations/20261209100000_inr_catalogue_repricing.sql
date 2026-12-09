-- T-19.3: Catalogue repricing (10x) and INR currency metadata for products and new orders.
-- Historical orders and USD refund_decisions / return_policies remain untouched in USD
-- pending explicit owner approval of historical financial migration and refund threshold.

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'products'
          AND column_name = 'currency'
    ) THEN
        ALTER TABLE public.products
            ADD COLUMN currency text NOT NULL DEFAULT 'INR'
            CHECK (currency = 'INR');

        UPDATE public.products
        SET price = round(price * 10, 2),
            updated_at = now();
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'orders'
          AND column_name = 'currency'
    ) THEN
        ALTER TABLE public.orders
            ADD COLUMN currency text NOT NULL DEFAULT 'USD'
            CHECK (currency IN ('USD', 'INR'));
    END IF;
END
$$;
