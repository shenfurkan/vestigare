"""Compatibility re-exports for provider query profiles."""

from vestigare.providers.profile import (
    LITERATURE_PROFILES,
    NUMERICAL_VENUES,
    build_ads_query,
    resolve_venues,
    validate_venues,
)

__all__ = [
    "LITERATURE_PROFILES",
    "NUMERICAL_VENUES",
    "build_ads_query",
    "resolve_venues",
    "validate_venues",
]
