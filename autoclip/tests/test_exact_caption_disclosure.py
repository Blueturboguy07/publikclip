"""EC4: without an exact caption the bot writes exactly one disclosure tag: #Ad if it is among the required ones, else
the first one listed. All other required tags stay."""
from __future__ import annotations

import pytest

from exactkit import (ACCOUNT_OF, MENTION, PLATFORMS, camp_of, disclosures_in, has_tag, make_world, paid,
                      post_until_tried)


@pytest.fixture
def w(make_env, monkeypatch, tmp_path):
    return make_world(make_env, monkeypatch, tmp_path)


CASES = [
    (["#Ad", "#Advertisement", "#Sponsored"], "#ad"),
    (["#Sponsored", "#Advertisement", "#Ad"], "#ad"),
    (["#Sponsored", "#Advertisement"], "#sponsored"),
    (["#Advertisement", "#Sponsored"], "#advertisement"),
    (["#SPONSORED", "#AD"], "#ad"),
    (["#mw4", "#Sponsored", "#dmz", "#Advertisement", "#Adventure"], "#sponsored"),
]


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("required,kept", CASES)
def test_ec4_one_disclosure_tag_is_typed(w, platform, required, kept):
    cid = paid(w, platform=platform, tags=required)
    tries = post_until_tried(w, cid)
    assert tries, f"never posted: {w.rows('SELECT status, json FROM clips WHERE id=?', (cid,))[0][:]}"
    text = tries[0]["text"]
    assert [t.lower() for t in disclosures_in(text)] == [kept], text
    for tag in required:
        if tag.lower() not in ("#ad", "#advertisement", "#sponsored"):
            assert has_tag(text, tag), f"{tag} is gone: {text}"
    assert MENTION in text


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec4_the_models_own_disclosure_tags_are_not_added(w, platform):
    import json

    cid = paid(w, platform=platform)
    payload = json.loads(w.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0])
    payload["hashtags"] = ["#sponsored", "#Advertisement", "#ad", "#gaming", "#dmz", "#fps"]
    w.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(payload), cid))
    w.conn.commit()
    text = post_until_tried(w, cid)[0]["text"]
    assert [t.lower() for t in disclosures_in(text)] == ["#ad"], text


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("required,own,said", [
    ("#Ad", ["#sponsored", "#Advertisement", "#dmz"], ""),
    ("#Sponsored", ["#ad", "#fps"], ""),
    ("#Ad", ["#dmz"], "#sponsored"),
    ("#Advertisement", [], "#Ad"),
    ("#Sponsored", ["#advertisement"], "#ad"),
])
def test_ec4_another_disclosure_of_the_clips_own_is_dropped(w, platform, required, own, said):
    """R2: the campaign lists one; a different one among the clip's tags or in its hook does not go out."""
    import json

    hook = f"One wrong door and the whole run is gone {said}".strip()
    cid = paid(w, platform=platform, tags=[required], hook=hook)
    payload = json.loads(w.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0])
    payload["hashtags"] = own
    w.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(payload), cid))
    w.conn.commit()
    tries = post_until_tried(w, cid)
    assert tries, f"never posted: {w.rows('SELECT status, json FROM clips WHERE id=?', (cid,))[0][:]}"
    assert [t.lower() for t in disclosures_in(tries[0]["text"])] == [required.lower()], tries[0]["text"]


def test_ec4_a_second_way_demanded_only_on_the_member_page(w):
    from autoclip import memberrules

    cid = paid(w, tags=["#Ad"])
    memberrules.store(w.conn, camp_of(w, cid).id, "Your post must include #Advertisement and #Sponsored.", w.now)
    text = post_until_tried(w, cid)[0]["text"]
    assert [t.lower() for t in disclosures_in(text)] == ["#ad"], text


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec4_the_later_check_looks_for_the_text_that_was_typed(w, platform):
    cid = paid(w, platform=platform)
    w.site.script = {ACCOUNT_OF[platform]: ["unknown_live"]}
    first = post_until_tried(w, cid)[0]
    w.run(4, stages=("recheck", "post"))
    field = "title" if platform == "youtube" else "text"
    assert {x["wanted"] for x in w.site.looked_for} == {first[field]}
    assert len(disclosures_in(first["text"])) == 1


def test_ec4_the_audit_of_ready_clips_accepts_the_one_tag(w):
    from autoclip import compliance

    paid(w)
    out = compliance.quarantine_noncompliant_ready_clips(w.conn, w.cfg)
    assert out["quarantined"] == 0, out["items"]
