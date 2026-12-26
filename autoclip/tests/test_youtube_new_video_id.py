"""A new Short must be recorded under its own link, not under that of an older video on the channel."""
import json

import pytest

from autoclip.post import youtube as yt

NEW, OLD = "sSgulP-eXQY", "gs0LNSfSFtU"


class Links:
    def __init__(self, hrefs):
        self.hrefs = hrefs

    def count(self):
        return len(self.hrefs)

    def nth(self, i):
        return self

    def get_attribute(self, _name):
        return self.hrefs[0]


class Page:
    def __init__(self, dialog=(), behind=()):
        self.dialog, self.behind = list(dialog), list(behind)

    def locator(self, sel):
        return Links(self.behind if sel == yt.OLDER_VIDEO_LINK else self.dialog)


class Resp:
    def __init__(self, vid):
        self.vid = vid

    def text(self):
        return json.dumps({"videoId": self.vid})


@pytest.mark.parametrize("dialog, behind, response, want", [
    ([f"https://youtube.com/shorts/{NEW}"], [f"/video/{OLD}/edit"], OLD, NEW),
    ([], [f"/video/{OLD}/edit"], OLD, None),
    ([], [f"/video/{OLD}/edit"], NEW, NEW),
    ([], [], None, None),
])
def test_the_new_video_id(dialog, behind, response, want):
    assert yt._new_video_id(Page(dialog, behind), [Resp(response)] if response else []) == want
