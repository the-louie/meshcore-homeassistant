"""The percentage curves."""

from __future__ import annotations

import pytest

from custom_components.meshcore_homeassistant import battery


@pytest.mark.parametrize(
    ("mv", "pc"),
    [
        (4300, 100), (4200, 100), (4110, 90), (4000, 78), (3840, 50), (3700, 12), (3690, 10),
        (3610, 5), (3455, 2), (3300, 0), (3000, 0),
    ],
)
def test_li_ion(mv, pc):
    assert battery.percent(mv, battery.LI_ION) == pc


@pytest.mark.parametrize(
    ("mv", "pc"),
    [(3650, 100), (3400, 100), (3320, 90), (3300, 70), (3285, 55), (3250, 20), (3100, 12), (2500, 0), (2400, 0)],
)
def test_lifepo4(mv, pc):
    assert battery.percent(mv, battery.LIFEPO4) == pc


@pytest.mark.parametrize("chemistry", battery.CHEMISTRIES)
def test_no_reading_is_no_percentage(chemistry):
    assert battery.percent(None, chemistry) is None
    assert battery.percent(0, chemistry) is None


def test_none_gives_no_percentage():
    assert battery.percent(3900, battery.NONE) is None


@pytest.mark.parametrize("chemistry", [battery.LI_ION, battery.LIFEPO4])
def test_curves_fall_and_rise_monotonically(chemistry):
    curve = battery.CURVES[chemistry]
    assert all(a[0] > b[0] and a[1] > b[1] for a, b in zip(curve, curve[1:]))
    values = [battery.percent(mv, chemistry) for mv in range(curve[-1][0] - 100, curve[0][0] + 100, 5)]
    assert values == sorted(values)
    assert values[0] == 0 and values[-1] == 100


def test_default_is_li_ion_full_at_420_empty_at_330():
    assert battery.DEFAULT == battery.LI_ION
    assert battery.LI_ION_CURVE[0] == (4200, 100) and battery.LI_ION_CURVE[-1] == (3300, 0)
