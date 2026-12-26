"""YouTube's "Sign in to confirm you're not a bot" page says nothing about the video: the embed lookup decides."""
from types import SimpleNamespace as NS

import pytest

from autoclip import post

URL = "https://www.youtube.com/shorts/sSgulP-eXQY"


class Client:
    def __init__(self, page, embed):
        self.page, self.embed, self.asked = page, embed, []

    def get(self, url):
        self.asked.append(url)
        if "/oembed" in url:
            return NS(status_code=self.embed, url=url, text="")
        return NS(status_code=200, url=url, text=self.page)


def page(status, reason):
    return '"playabilityStatus":{"status":"%s","reason":"%s"}' % (status, reason)


@pytest.mark.parametrize("status, reason, embed, public, lookups", [
    ("LOGIN_REQUIRED", "Sign in to confirm you\u2019re not a bot", 200, True, 2),
    ("LOGIN_REQUIRED", "Sign in to confirm you\u2019re not a bot", 403, False, 2),
    ("LOGIN_REQUIRED", "This is a private video. Please sign in", 200, False, 1),
    ("LOGIN_REQUIRED", "Sign in to confirm your age", 200, False, 1),
    ("ERROR", "Video unavailable", 200, False, 1),
    ("OK", "", 404, True, 1),
])
def test_bot_wall(status, reason, embed, public, lookups):
    c = Client(page(status, reason), embed)
    assert post._public_check_detail(URL, client=c)[0] is public
    assert len(c.asked) == lookups
