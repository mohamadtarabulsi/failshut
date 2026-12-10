"""A seeded synthetic market: random-walk stock prices and generated option chains.

Every ticker is fictional and every price is made up. The same seed always gives the
same prices, so the demo and tests are reproducible.

Prices are modelled in floating point (a geometric random walk, Black-Scholes with a flat
volatility) and leave this module only as Decimals rounded to the cent.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from failclosed.mcp.market import Quote, UnknownSymbolError
from failclosed.rails.bounded_loss import OptionContract, Right, format_osi, parse_instrument

STARTING_PRICES: dict[str, float] = {"ALFA": 100.0, "BRVO": 45.0, "CHRL": 230.0, "DLTA": 12.5}
"""Fictional tickers and their starting prices."""

_CENT = Decimal("0.01")
_STRIKES_EACH_SIDE = 6


def _cents(value: float) -> Decimal:
    return Decimal(repr(round(value, 6))).quantize(_CENT, rounding=ROUND_HALF_UP)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes(spot: float, strike: float, years: float, vol: float, right: Right) -> float:
    """Black-Scholes value with zero rates and dividends.

    Args:
        spot: Underlying price.
        strike: Strike.
        years: Time to expiry in years.
        vol: Annualised volatility.
        right: Call or put.

    Returns:
        The option value.
    """
    if years <= 0:
        return max(spot - strike, 0.0) if right is Right.CALL else max(strike - spot, 0.0)
    sd = vol * math.sqrt(years)
    d1 = (math.log(spot / strike) + 0.5 * sd * sd) / sd
    d2 = d1 - sd
    if right is Right.CALL:
        return spot * _norm_cdf(d1) - strike * _norm_cdf(d2)
    return strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def third_friday(year: int, month: int) -> date:
    """Return the third Friday of a month (the standard monthly expiry).

    Args:
        year: Year.
        month: Month.

    Returns:
        The date.
    """
    first = date(year, month, 1)
    offset = (4 - first.weekday()) % 7
    return first + timedelta(days=offset + 14)


def strike_step(spot: Decimal) -> Decimal:
    """Strike spacing for a price level.

    Args:
        spot: Underlying price.

    Returns:
        The spacing.
    """
    if spot < 25:
        return Decimal("1")
    if spot < 200:
        return Decimal("5")
    return Decimal("10")


@dataclass
class SyntheticMarket:
    """Seeded random-walk market with monthly option chains."""

    seed: int = 7
    asof: datetime = field(default_factory=lambda: datetime(2026, 1, 15, 15, 0, tzinfo=UTC))
    vol: float = 0.30
    _rng: random.Random = field(init=False, repr=False)
    _spots: dict[str, float] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Seed the walk and take a warm-up of 30 daily steps."""
        self._rng = random.Random(self.seed)  # noqa: S311 - synthetic prices, not cryptography
        self._spots = dict(STARTING_PRICES)
        for _ in range(30):
            self.step()

    def step(self, days: int = 1) -> None:
        """Move every price by a daily log-normal step and advance the clock.

        Args:
            days: Days to advance.
        """
        daily = self.vol / math.sqrt(252)
        for _ in range(days):
            for symbol in sorted(self._spots):
                self._spots[symbol] *= math.exp(self._rng.gauss(-0.5 * daily * daily, daily))
            self.asof += timedelta(days=1)

    def tickers(self) -> tuple[str, ...]:
        """The stock universe."""
        return tuple(sorted(self._spots))

    def spot(self, ticker: str) -> Decimal:
        """Current price of a ticker, to the cent.

        Args:
            ticker: A universe ticker.

        Returns:
            The price.

        Raises:
            UnknownSymbolError: Not in the universe.
        """
        if ticker not in self._spots:
            raise UnknownSymbolError(ticker)
        return _cents(self._spots[ticker])

    def expiries(self) -> tuple[date, ...]:
        """The next three monthly expiries after ``asof``."""
        found: list[date] = []
        year, month = self.asof.year, self.asof.month
        while len(found) < 3:
            expiry = third_friday(year, month)
            if expiry > self.asof.date():
                found.append(expiry)
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return tuple(found)

    def strikes(self, ticker: str) -> tuple[Decimal, ...]:
        """Listed strikes around the current price.

        Args:
            ticker: A universe ticker.

        Returns:
            Strikes, ascending.
        """
        spot = self.spot(ticker)
        step = strike_step(spot)
        atm = (spot / step).to_integral_value() * step
        listed = (atm + step * i for i in range(-_STRIKES_EACH_SIDE, _STRIKES_EACH_SIDE + 1))
        return tuple(k for k in listed if k > 0)

    def chain(self, ticker: str, expiry: date) -> tuple[str, ...]:
        """OSI symbols for one expiry, calls then puts.

        Args:
            ticker: A universe ticker.
            expiry: One of :meth:`expiries`.

        Returns:
            The symbols.
        """
        return tuple(
            format_osi(OptionContract(ticker, expiry, right, strike))
            for right in (Right.CALL, Right.PUT)
            for strike in self.strikes(ticker)
        )

    def is_known(self, symbol: str) -> bool:
        """Return whether ``symbol`` is a universe ticker or a listed option."""
        try:
            self.quote(symbol)
        except UnknownSymbolError:
            return False
        return True

    def quote(self, symbol: str) -> Quote:
        """Quote a ticker or a listed option.

        Args:
            symbol: Ticker or OSI symbol.

        Returns:
            The quote.

        Raises:
            UnknownSymbolError: Not a universe ticker or listed option.
        """
        try:
            instrument = parse_instrument(symbol)
        except ValueError as exc:
            raise UnknownSymbolError(symbol) from exc
        if isinstance(instrument, str):
            mid = self.spot(instrument)
            return self._two_sided(symbol, mid, Decimal("0.01"))
        if (
            instrument.root not in self._spots
            or instrument.expiry not in self.expiries()
            or instrument.strike not in self.strikes(instrument.root)
        ):
            raise UnknownSymbolError(symbol)
        years = (instrument.expiry - self.asof.date()).days / 365.0
        value = black_scholes(
            self._spots[instrument.root], float(instrument.strike), years, self.vol, instrument.right
        )
        mid = max(_cents(value), _CENT)
        half_spread = max(_CENT, (mid * Decimal("0.02")).quantize(_CENT))
        return self._two_sided(format_osi(instrument), mid, half_spread)

    def _two_sided(self, symbol: str, mid: Decimal, half_spread: Decimal) -> Quote:
        bid = max(mid - half_spread, _CENT)
        return Quote(symbol=symbol, bid=bid, ask=mid + half_spread, last=mid, asof=self.asof)
