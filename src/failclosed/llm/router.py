"""Tier router: a tier maps to an ordered list of models; the gateway falls back in order."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from failclosed.llm.errors import UnknownTierError
from failclosed.llm.pricing import ModelPrice


class ModelSpec(BaseModel):
    """A routable model. A model without a price cannot be routed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    price: ModelPrice


class TierRouter:
    """Maps tiers to ordered model lists, validated at construction."""

    def __init__(self, tiers: Mapping[str, Sequence[str]], models: Sequence[ModelSpec]) -> None:
        """Create the router.

        Args:
            tiers: Tier name -> model names, most preferred first.
            models: Every model the tiers reference.

        Raises:
            ValueError: A tier is empty or references an unknown model.
        """
        self._models = {spec.name: spec for spec in models}
        self._tiers: dict[str, tuple[ModelSpec, ...]] = {}
        for tier, names in tiers.items():
            if not names:
                raise ValueError(f"tier {tier!r} has no models")
            missing = [name for name in names if name not in self._models]
            if missing:
                raise ValueError(f"tier {tier!r} references unknown models: {missing}")
            self._tiers[tier] = tuple(self._models[name] for name in names)

    def models_for(self, tier: str) -> tuple[ModelSpec, ...]:
        """Return the tier's models, most preferred first.

        Args:
            tier: Tier name.

        Returns:
            The model specs.

        Raises:
            UnknownTierError: The tier is not configured.
        """
        specs = self._tiers.get(tier)
        if specs is None:
            raise UnknownTierError(f"unknown tier {tier!r}")
        return specs
