"""Battery percentage from the cell voltage a node reports, by chemistry.

A node reports one cell's voltage in millivolts. The curves are open-circuit discharge curves
of one cell at the light, steady load of a repeater, read between the points linearly. They are
estimates: a cell under load reads lower, and on a charger higher, than at rest.
"""

from __future__ import annotations

LI_ION = "li_ion"
LIFEPO4 = "lifepo4"
NONE = "none"
CHEMISTRIES = (LI_ION, LIFEPO4, NONE)
DEFAULT = LI_ION

# (millivolts, percent), falling. Li-ion (NMC/NCA 18650 and pouch cells): 4.20 V full, 3.30 V
# empty, the long flat middle near 3.7-3.9 V and the steep knee below 3.6 V.
LI_ION_CURVE = (
    (4200, 100),
    (4150, 95),
    (4110, 90),
    (4080, 85),
    (4020, 80),
    (3980, 75),
    (3950, 70),
    (3910, 65),
    (3870, 60),
    (3850, 55),
    (3840, 50),
    (3820, 45),
    (3800, 40),
    (3790, 35),
    (3770, 30),
    (3750, 25),
    (3730, 20),
    (3710, 15),
    (3690, 10),
    (3610, 5),
    (3300, 0),
)

# LiFePO4: very flat from 90 % to 20 %, so the percentage there is only a rough guide.
LIFEPO4_CURVE = (
    (3400, 100),
    (3350, 99),
    (3320, 90),
    (3300, 70),
    (3270, 40),
    (3260, 30),
    (3250, 20),
    (3220, 17),
    (3200, 14),
    (3000, 9),
    (2500, 0),
)

CURVES = {LI_ION: LI_ION_CURVE, LIFEPO4: LIFEPO4_CURVE}


def percent(millivolts: int | None, chemistry: str) -> int | None:
    """The estimated charge in whole percent, or None (no reading, or chemistry `none`)."""
    curve = CURVES.get(chemistry)
    if curve is None or not millivolts:
        return None
    if millivolts >= curve[0][0]:
        return 100
    if millivolts <= curve[-1][0]:
        return 0
    for (hi_mv, hi_pc), (lo_mv, lo_pc) in zip(curve, curve[1:]):
        if lo_mv <= millivolts <= hi_mv:
            return round(lo_pc + (millivolts - lo_mv) * (hi_pc - lo_pc) / (hi_mv - lo_mv))
    return None  # not reached: the curve is continuous
