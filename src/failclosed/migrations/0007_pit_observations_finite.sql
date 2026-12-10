-- A point-in-time value is a finite number. PitStore.record refuses NaN and the infinities
-- before it writes; this refuses them from any other writer too (a bulk load, a script),
-- so a decision can never read one back. NaN sorts above every number in Postgres, so
-- "< 'Infinity'" refuses it as well. A table that already holds such a row stops this
-- migration (check_violation): delete those rows and migrate again.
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
