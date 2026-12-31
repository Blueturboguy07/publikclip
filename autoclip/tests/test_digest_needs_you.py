"""The owner sees everything that is stuck (SPEC section 7: "accounts needing the owner").

Each scenario seeds one kind of trouble on account ig2 and expects the digest's needs-you section
(everything from the first line that mentions "need" onward) to show it: the account id and the
kind of trouble appear more often there than in a baseline digest built before the trouble.
Healthy activity must not be listed.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import make_campaign
from loopkit import utcnow


@pytest.fixture
def env(make_env):
    e = make_env()
    e.seed.campaign(make_campaign(id="cr-1"))
    return e


def needs_section(text: str) -> str:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if "need" in line.lower():
            return "\n".join(lines[i:])
    return ""


def build(env) -> str:
    from autoclip import digest

    out = digest.build(env.conn, env.cfg)
    assert isinstance(out, str) and chr(0x2014) not in out
    return out


def hours_ago(h: float):
    return utcnow() - timedelta(hours=h)


def never_public(env):
    env.seed.post("ig2", hours_ago(6), key="k-np", verified_public=0, short_confirmed=1,
                  post_url="https://www.instagram.com/reel/NEVERPUB1/", post_id="NEVERPUB1",
                  error="logged-out check never saw the post")


def expired_submission(env):
    pid = env.seed.post("ig2", hours_ago(4), key="k-exp", post_url="https://www.instagram.com/reel/EXPSUB1/",
                        post_id="EXPSUB1")
    env.seed.submission(pid, "cr-1", status="expired", ref="")


def unknown_submission(env):
    pid = env.seed.post("ig2", hours_ago(3), key="k-us", post_url="https://www.instagram.com/reel/UNKSUB1/",
                        post_id="UNKSUB1")
    env.seed.submission(pid, "cr-1", status="unknown", ref="")


def unknown_post_blocking(env):
    env.seed.post("ig2", hours_ago(14), key="k-up", status="unknown", post_url=None, post_id=None,
                  verified_public=0, short_confirmed=0, error="upload clicked, no confirmation seen")


def lost_post(env):
    env.seed.post("ig2", hours_ago(30), key="k-lost", status="lost",
                  post_url="https://www.instagram.com/reel/LOST1/", post_id="LOST1",
                  verified_public=0, error="gone from the profile")


def challenged_account(env):
    env.seed.event("ig2", hours_ago(2), "challenge", "checkpoint page")


SCENARIOS = [
    ("post that was never public", never_public, "public"),
    ("expired submission", expired_submission, "expired"),
    ("unknown submission", unknown_submission, "unknown"),
    ("unknown post older than 12 h", unknown_post_blocking, "unknown"),
    ("lost post", lost_post, "lost"),
    ("challenged account", challenged_account, "challenge"),
]


@pytest.mark.parametrize("label, seed, word", SCENARIOS, ids=[s[0] for s in SCENARIOS])
def test_needs_you_section_lists_the_trouble(env, label, seed, word):
    before = needs_section(build(env))
    seed(env)
    after = needs_section(build(env))

    assert after, "the digest must have a needs-you section (a line mentioning 'need') once something is stuck"
    assert after.count("ig2") > before.count("ig2"), f"{label}: account ig2 is not listed for the owner"
    assert after.lower().count(word) > before.lower().count(word), \
        f"{label}: the section does not say what is wrong (expected the word {word!r})"


def test_every_kind_of_trouble_at_once_is_listed_for_its_own_account(make_env):
    accounts = [{"id": f"a{i}", "platform": "instagram", "niche": "x", "created_at": "2026-11-01T00:00:00+00:00"}
                for i in range(1, 7)]
    e = make_env(accounts)
    e.seed.campaign(make_campaign(id="cr-1"))
    e.seed.post("a1", hours_ago(6), key="m1", verified_public=0, post_url="https://www.instagram.com/reel/M1/",
                post_id="M1")
    p2 = e.seed.post("a2", hours_ago(4), key="m2", post_url="https://www.instagram.com/reel/M2/", post_id="M2")
    e.seed.submission(p2, "cr-1", status="expired", ref="")
    p3 = e.seed.post("a3", hours_ago(3), key="m3", post_url="https://www.instagram.com/reel/M3/", post_id="M3")
    e.seed.submission(p3, "cr-1", status="unknown", ref="")
    e.seed.post("a4", hours_ago(14), key="m4", status="unknown", post_url=None, post_id=None,
                verified_public=0, short_confirmed=0)
    e.seed.post("a5", hours_ago(30), key="m5", status="lost", post_url="https://www.instagram.com/reel/M5/",
                post_id="M5", verified_public=0)
    e.seed.event("a6", hours_ago(2), "challenge", "checkpoint")
    section = needs_section(build(e))
    for acct in ("a1", "a2", "a3", "a4", "a5", "a6"):
        assert acct in section, f"{acct} is stuck but missing from the needs-you section"


# ---------------------------------------------------------------- healthy things are not listed
def test_a_healthy_published_and_submitted_post_is_not_listed(env):
    before = needs_section(build(env)).count("ig2")
    pid = env.seed.post("ig2", hours_ago(5), key="k-ok", post_url="https://www.instagram.com/reel/OK1/",
                        post_id="OK1")
    env.seed.submission(pid, "cr-1", status="submitted", ref="mk-ok")
    env.conn.execute("INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES (?,?,?,?,?,?)",
                     (pid, utcnow().isoformat(), 900, 30, 4, "public"))
    env.conn.commit()
    assert needs_section(build(env)).count("ig2") <= before


def test_a_fresh_unknown_post_is_not_yet_a_job_for_the_owner(env):
    before = needs_section(build(env)).count("ig2")
    env.seed.post("ig2", hours_ago(2), key="k-fresh-unk", status="unknown", post_url=None, post_id=None,
                  verified_public=0, short_confirmed=0, error="no confirmation seen yet")
    assert needs_section(build(env)).count("ig2") <= before, \
        "an unknown post under 12 h old is still being re-checked by the loop, not a task for the owner"


def test_a_resumed_challenge_leaves_the_needs_you_section(env):
    env.seed.event("ig2", hours_ago(8), "challenge", "checkpoint page")
    flagged = needs_section(build(env)).count("ig2")
    env.seed.event("ig2", hours_ago(1), "resumed", "owner cleared it")
    cleared = needs_section(build(env)).count("ig2")
    assert flagged > 0 and cleared < flagged
