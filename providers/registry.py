"""Builds and holds the active reservation providers."""

from __future__ import annotations

from typing import Optional

from config import SIMULATION_MODE

from .base import ReservationProvider


class ProviderRegistry:
    def __init__(self, db, providers: Optional[list[ReservationProvider]] = None):
        self.db = db
        if providers is None:
            from .opentable_provider import OpenTableProvider
            from .resy_provider import ResyProvider

            providers = [ResyProvider(db), OpenTableProvider(db)]
            if SIMULATION_MODE:
                from .simulated import SimulatedProvider

                providers.append(SimulatedProvider(db))
        self._providers = {p.name: p for p in providers}

    def get(self, name: Optional[str]) -> Optional[ReservationProvider]:
        return self._providers.get((name or "resy").lower())

    def all(self) -> list[ReservationProvider]:
        return list(self._providers.values())

    def names(self) -> set[str]:
        return set(self._providers)

    def close(self) -> None:
        for provider in self._providers.values():
            try:
                provider.close()
            except Exception:
                pass
