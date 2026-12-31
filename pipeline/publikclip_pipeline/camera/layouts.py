"""The three layouts of a finished clip (docs/INVARIANTS.md, HS9): where the picture lies on the 1080 x 1920 screen.

full: the picture fills the screen. tall: it is 1080 x 1600 below a band for the headline. bands: it is 1080 x 1240 between a
top and a lower band. The bands show a blurred and lit copy of the picture (HS17). The trajectory of a clip says which one it was made for (`meta.layout`); one without a word about it is full."""

from __future__ import annotations

FULL, TALL, BANDS = "full", "tall", "bands"
WIDTH, HEIGHT = 1080, 1920
TOP, BOTTOM = 320, 1560                       # where the picture of the bands starts and ends
_PICTURE = {FULL: (0, HEIGHT), TALL: (TOP, HEIGHT), BANDS: (TOP, BOTTOM)}

# The blurred copy beside a picture is lit (HS17): a brightness of 0 to 1 becomes DARKEST + SHARE of it, whatever the source shows.
DARKEST, SHARE, COLOR = 0.28, 0.55, 1.35


def of(trajectory: dict) -> str:
    name = (trajectory.get("meta") or {}).get("layout")
    return name if name in _PICTURE else FULL


def picture(layout: str) -> tuple[int, int]:
    """(top, height) of the picture on the screen."""
    top, bottom = _PICTURE[layout]
    return top, bottom - top


def aspect(layout: str) -> float:
    """Width over height of the crop."""
    return WIDTH / picture(layout)[1]
