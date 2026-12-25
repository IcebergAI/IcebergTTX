"""Narrative offsets are independent of the real exercise clock and release schedule."""

from typing import Annotated

from pydantic import Field

ScenarioMinutes = Annotated[int, Field(strict=True, ge=-2_147_483_647, le=2_147_483_647)]


def format_scenario_time(value: int | None) -> str | None:
    """Keep long offsets in hours so a narrated day never wraps at midnight."""
    if value is None:
        return None
    prefix = "T-" if value < 0 else "T+"
    hours, minutes = divmod(abs(value), 60)
    if not hours:
        return f"{prefix}{minutes}m"
    return f"{prefix}{hours}h" + (f" {minutes:02d}m" if minutes else "")
