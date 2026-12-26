"""YouTube's own /signin_prompt page in the middle of a cookie renewal is not a sign-out."""

import pytest

from autoclip.post import browser as B
from autoclip.post import youtube as Y

PROMPT = "https://www.youtube.com/signin_prompt?app=desktop&next=x"


class Page:
    def __init__(self, url, html, after):
        self.url, self._html, self._after, self.opened = url, html, after, []

    def content(self):
        return self._html

    def goto(self, url, **_):
        self.opened.append(url)
        self.url = self._after

    def wait_for_timeout(self, _ms):
        pass


def test_signed_in_prompt_opens_studio_once():
    page = Page(PROMPT, '{"LOGGED_IN":true}', "https://studio.youtube.com/channel/UCx")
    assert Y.settle_signin_prompt(page, Y.UPLOAD_URL) is True
    assert page.opened == [Y.UPLOAD_URL] and page.url.startswith("https://studio.youtube.com/")


@pytest.mark.parametrize("url,html", [
    (PROMPT, '{"LOGGED_IN":false}'), (PROMPT, ""),
    ("https://accounts.google.com/v3/signin/identifier", '{"LOGGED_IN":true}'),
    ("https://studio.youtube.com/channel/UCx", '{"LOGGED_IN":true}'),
])
def test_everything_else_is_left_alone(url, html):
    page = Page(url, html, "https://studio.youtube.com/")
    assert Y.settle_signin_prompt(page, Y.UPLOAD_URL) is False
    assert page.opened == []


def test_a_prompt_that_stays_is_still_a_block():
    page = Page(PROMPT, '{"LOGGED_IN":true}', PROMPT)
    Y.settle_signin_prompt(page, Y.UPLOAD_URL)
    assert page.opened == [Y.UPLOAD_URL]  # once, no loop
    assert B.detect_block(page, "youtube").kind == "login_required"
