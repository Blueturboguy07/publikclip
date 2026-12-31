"""Where things may stand on the screen (docs/INVARIANTS.md, HS15), in pixels of 1080 x 1920. Pure
functions, no randomness (HS8)."""

from __future__ import annotations

Box = tuple[float, float, float, float]

WIDTH, HEIGHT = 1080, 1920
TOP, BOTTOM = 250, 1536               # 0.13 and 0.80 of the height: the apps cover what is outside
RIGHT = 950                           # 0.88 of the width: beside the buttons of the apps ...
RIGHT_FROM_Y, RIGHT_TO_Y = 864, 1536  # ... from 0.45 to 0.80 of the height
SIDE = 40
TITLE = (346, 384)                    # the middle of a headline that is on top: 0.18 to 0.20
CAPTIONS = (1344, 1497)               # the captions stand wholly in here: 0.70 to 0.78


def inside(b: Box) -> bool:
    """HS15, for one box."""
    beside = b[3] > RIGHT_FROM_Y and b[1] < RIGHT_TO_Y
    return b[0] >= 0 and b[2] <= (RIGHT if beside else WIDTH) and b[1] >= TOP and b[3] <= BOTTOM
