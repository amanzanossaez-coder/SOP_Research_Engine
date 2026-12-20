"""Level-based MSCI signals from the US dominance monitor specification."""

from dataclasses import dataclass
from math import isfinite


MSCI_THRESHOLDS = {
    # (lower red, lower amber, upper amber, upper red), in percent.
    "ACWI": (50, 55, 70, 75),
    "USA": (None, None, 30, 35),
}


@dataclass(frozen=True)
class MSCISignal:
    level: str
    boundary: int | None = None
    direction: str | None = None


def valid_msci_weight(weight):
    return type(weight) in (float, int) and isfinite(weight) and 0 < weight <= 100


def evaluate_msci_weight(index, weight):
    low_red, low_amber, high_amber, high_red = MSCI_THRESHOLDS[index]
    if not valid_msci_weight(weight):
        return MSCISignal("pending")
    if low_red is not None and weight < low_red:
        return MSCISignal("red", low_red, "below")
    if weight > high_red:
        return MSCISignal("red", high_red, "above")
    if low_amber is not None and weight < low_amber:
        return MSCISignal("amber", low_amber, "below")
    if weight > high_amber:
        return MSCISignal("amber", high_amber, "above")
    return MSCISignal("normal")
