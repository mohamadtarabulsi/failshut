# 0005. Tests run against real Postgres and Redis, and fail if they are missing

- Status: accepted
- Code: `tests/conftest.py`, `tests/tools/test_real_infrastructure.py`, `tests/infra/test_rls.py`, `src/failclosed/tools/mutation_gate.py`

## Context

The guarantees in this repository live in the interaction with storage: a Lua
check-and-increment, a write order between Redis and Postgres, row-level security
policies, `DISTINCT ON` over bitemporal rows, an `ON CONFLICT` that makes the ledger
idempotent. A mock of asyncpg or Redis would reproduce my assumptions about those systems,
not their behaviour, and the tests would pass for the wrong reasons.

The other common failure is quieter: database tests marked "skip if no database", and a
CI run that is green because nothing ran.

## Decision

- Every test that touches state uses **real Postgres 16 and Redis 7**.
- **Isolation by transaction.** Each test gets one connection inside a transaction that
  is rolled back afterwards, lent to production code through the same `ConnectionSource`
  interface the pool implements. Redis tests use a dedicated database and a per-test key
  prefix that is deleted afterwards.
- **Unreachable infrastructure fails the run.** At session start the suite applies
  migrations and pings Redis; if either fails it exits with code 3. There are no skip
  markers. A meta test runs the suite with a dead database URL and a dead Redis URL and
  asserts a non-zero exit and no skips.
- **Failure paths use real failures**: a Redis port nothing listens on, a connection
  source that raises `OSError`, a provider that hangs past its timeout.
- **RLS is proven from the outside**: a login role created for the test, neither
  superuser nor `BYPASSRLS`, on its own connection, against committed rows.
- **Coverage is not the goal; killed mutants are.** The diff-scoped mutation gate checks
  that the tests notice when a changed guard is broken.

## Consequences

- Running the tests needs Docker (or local services). `make up` provides them and CI uses
  service containers.
- The suite is slower than an all-mock suite: about 20 seconds for the whole suite here. That
  is acceptable for this size, and the design (transaction rollback, no truncation)
  scales.
- A few tests must commit (a second connection has to see their rows). They use random
  ids and clean up in `finally`.

## Alternatives considered

- **Mocks or fakes for storage.** Fast, but they cannot show that the guarantees hold.
- **SQLite in place of Postgres.** No RLS, no `DISTINCT ON`, different locking and
  types. It would test a different system.
- **Skipping when services are missing.** Convenient locally, but it is how a suite ends
  up green while proving nothing.
