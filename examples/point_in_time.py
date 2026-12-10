"""Read history as it was known at a decision instant, and reject leaking training rows.

Apply the schema once, then run against your own Postgres::

    failclosed-migrate
    python examples/point_in_time.py

A value published late, or restated later, must not be visible to a decision made
before it was known. The store bounds both time axes; the lookahead check rejects a
feature row that used anything known at or after its decision.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from failclosed.core import DirectSource, Settings, configure_logging
from failclosed.pit import FeatureRow, LookaheadError, Observation, PitStore, check_rows, require_clean

SERIES = "example:quarterly-revenue"


async def run(settings: Settings) -> tuple[Decimal | None, Decimal | None]:
    """Record a value and its restatement, then read it as of two instants.

    Args:
        settings: Process settings (``FAILCLOSED_DATABASE_URL``).

    Returns:
        The value visible before and after the restatement was published.
    """
    settings.require("database_url")
    db = DirectSource(
        settings.database_url,
        connect_timeout_s=settings.db_connect_timeout_s,
        statement_timeout_s=settings.db_statement_timeout_s,
    )
    store = PitStore(db, timeout_s=settings.db_statement_timeout_s)
    quarter_end = datetime(2026, 3, 31, 20, 0, tzinfo=UTC)
    published = quarter_end + timedelta(days=30)
    restated = quarter_end + timedelta(days=90)
    await store.record(SERIES, Observation(quarter_end, published, Decimal("120.0")))
    await store.record(SERIES, Observation(quarter_end, restated, Decimal("95.0")))

    before = await store.latest(SERIES, asof=published + timedelta(days=1))
    after = await store.latest(SERIES, asof=restated + timedelta(days=1))
    print(f"a day after publication: {before.value if before else None} (the restatement is not known yet)")
    print(f"a day after the restatement: {after.value if after else None}")

    decision = published + timedelta(days=1)
    leaking = FeatureRow(decision_at=decision, feature_known_at={"revenue": restated})
    try:
        require_clean(check_rows([leaking]))
    except LookaheadError as exc:
        print(f"training row rejected: {exc}")
    return (before.value if before else None, after.value if after else None)


def main() -> None:
    """Entry point."""
    configure_logging()
    asyncio.run(run(Settings.from_env()))


if __name__ == "__main__":
    main()
