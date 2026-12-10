-- Refuse NaN and infinities from any writer; NaN sorts above Infinity.
-- Existing bad rows stop this migration: delete them and migrate again.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_constraint
        WHERE conrelid = 'pit_observations'::regclass AND conname = 'pit_observations_value_finite'
    ) THEN
        ALTER TABLE pit_observations
            ADD CONSTRAINT pit_observations_value_finite CHECK (value > '-Infinity' AND value < 'Infinity');
    END IF;
END
$$;
