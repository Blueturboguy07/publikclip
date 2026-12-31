"""TU1 rule 1: an upload that still moves is waited for and posted. The rule, the fake page and the timing are described in tu1kit.py."""
from __future__ import annotations

import pytest

from tu1kit import (LATE, T, assert_posted, bot, guards, shown,  # noqa: F401
                    steps)

# ------------------------------------------------------------------------------------- 1: a moving upload is waited for
@pytest.mark.parametrize("points, finish", [
    pytest.param([(0.6 * i, 1730 + 900 * i) for i in range(1, 9)], 5.4, id="slowly_far_past_T"),
    pytest.param([(0.6, 1730), (1.2, 2600), (1.8, 3500), (2.4, 4400), (3.0, 5300)], 3.4, id="still_at_first"),
    pytest.param([(0.5, 3000), (1.0, 6000), (1.6, 9000), (2.2, 9000), (2.2, 9000), (2.5, 9100), (3.1, 12000),
                  (3.7, 15000)], 4.1, id="pauses_halfway"),
    pytest.param([(0.6, 500), (1.2, 900), (1.8, 1100), (2.4, 1500), (3.0, 2000), (3.6, 2600)], 4.0,
                 id="from_KB_to_MB"),
    pytest.param([(0.6 * i, 975 + 15 * i) for i in range(1, 8)], 4.6, id="tiny_growth_over_the_KB_MB_line"),
])
def test_tu1_1_a_moving_upload_is_waited_for_and_posted(bot, points, finish):
    outcome, error, _, _ = bot.upload(first=shown(200), steps=steps(*points), finish=int(finish * T * 1000))
    assert_posted(bot, outcome, error)


def test_tu1_1_a_fast_upload_posts_as_before(bot):
    outcome, error, _, _ = bot.upload(first=shown(1730), finish=200)
    assert_posted(bot, outcome, error)
