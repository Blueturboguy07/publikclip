"""DL6: autoclip adlabel status counts published paid posts per platform accurately."""
from __future__ import annotations

import json

from autoclip import adlabel, cli, exactcaption, unpaid
from autoclip.types import ClipRecord
from unpaidkit import account


def _seed_post(
    env,
    *,
    idx: int,
    platform: str,
    status: str = "published",
    kind: str = "paid",
    handed: tuple[str, str] | None = None,
    exact: tuple[str, str] | None = None,
    clip_caption: str = "",
    clip_tags: list[str] | None = None,
    yt_switch: str | None = None,
) -> str:
    acct = {"instagram": "ig1", "tiktok": "tt1", "youtube": "yt1"}[platform]
    if kind == "unpaid-id":
        campaign_id, source = unpaid.CAMPAIGN_ID, "unpaid"
    elif kind == "unpaid-source":
        campaign_id, source = f"camp-unpaid-{idx}", unpaid.CAMPAIGN_ID
    elif kind == "warmup-lower":
        campaign_id, source = f"camp-warm-{idx}", "warmup"
    elif kind == "warmup-mixed":
        campaign_id, source = f"camp-warm-m-{idx}", "WarmUp"
    elif kind == "warmup-row":
        campaign_id, source = f"camp-warm-r-{idx}", "contentrewards"
    else:
        campaign_id, source = f"camp-paid-{idx}", "contentrewards"

    env.conn.execute(
        "INSERT OR IGNORE INTO campaigns(id,source,json) VALUES(?,?,'{}')",
        (campaign_id, source),
    )
    clip = ClipRecord(
        id=f"clip-{idx}",
        campaign_id=campaign_id,
        source_sha256="sha",
        path=f"/tmp/clip-{idx}.mp4",
        duration_s=20.0,
        caption_text=clip_caption,
        hashtags=list(clip_tags or []),
        title="Stored Title",
    )
    env.conn.execute(
        "INSERT INTO clips(id,campaign_id,status,json) VALUES(?,?,?,?)",
        (clip.id, campaign_id, "posted" if status == "published" else "ready", json.dumps(clip.to_dict())),
    )
    if kind == "warmup-row":
        env.conn.execute("INSERT INTO warmups(clip_id,account_id,item_key,person,source_url,moment_json,permission_url,permission_quote,why,created_at) VALUES(?,?,'','','','','','','','')", (clip.id, acct))

    key = f"k-{idx}"
    env.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status) VALUES(?,?,?,?,?)",
        (clip.id, acct, platform, key, status),
    )
    if handed is not None:
        env.conn.execute(
            "INSERT INTO kv(key,value) VALUES(?,?)",
            (f"handed_text:{key}", json.dumps([handed[0], handed[1]])),
        )
    if exact is not None:
        env.conn.execute(
            "INSERT INTO kv(key,value) VALUES(?,?)",
            (f"{exactcaption.KEY_PREFIX}{clip.id}", json.dumps([exact[0], exact[1]])),
        )
    if yt_switch is not None:
        env.conn.execute(
            "INSERT INTO kv(key,value) VALUES(?,?)",
            (f"adlabel:youtube:{key}", yt_switch),
        )
    env.conn.commit()
    return key


def test_dl6_empty_db_reports_zero_for_all_platforms(make_env, capsys):
    env = make_env([account("ig1", "instagram"), account("tt1", "tiktok"), account("yt1", "youtube")])
    try:
        assert adlabel.status(env.conn) == {
            "instagram": {"labelled": 0, "not_labelled": 0},
            "tiktok": {"labelled": 0, "not_labelled": 0},
            "youtube": {"labelled": 0, "not_labelled": 0},
        }
        assert cli.main(["adlabel", "status"]) == 0
        assert capsys.readouterr().out.splitlines() == [
            "instagram: 0 labelled, 0 not labelled",
            "tiktok: 0 labelled, 0 not labelled",
            "youtube: 0 labelled, 0 not labelled",
        ]
    finally:
        env.conn.close()


def test_dl6_counts_all_disclosure_sources_lookalikes_and_exclusions(make_env, capsys):
    env = make_env([account("ig1", "instagram"), account("tt1", "tiktok"), account("yt1", "youtube")])
    try:
        rows = [
            # --- Instagram: expect 3 labelled, 4 not labelled ---
            dict(platform="instagram", handed=("#aD. Hook line", "T")),                     # labelled (handed #ad)
            dict(platform="instagram", handed=("Hook\n#AdVeRtIsEmEnT!", "T")),             # labelled (handed #advertisement)
            dict(platform="instagram", exact=("Hook\n#Sponsored", "T")),                   # labelled (exact fallback)
            dict(platform="instagram", handed=("Hook #adventure #ads #sponsor", "T")),     # not labelled (lookalikes)
            dict(platform="instagram", handed=("word#ad https://x.test/#ad", "T")),        # not labelled (not whole hashtag)
            dict(platform="instagram", handed=("Plain caption", "T"), yt_switch="confirmed"),  # not labelled (IG has no switch)
            dict(platform="instagram", clip_caption="Legacy clip", clip_tags=["#gaming"]), # not labelled (legacy clip fallback)
            # --- TikTok: expect 2 labelled, 2 not labelled ---
            dict(platform="tiktok", handed=("Hook #SPONSORED", "T")),                      # labelled
            dict(platform="tiktok", clip_caption="Legacy hook", clip_tags=["#ad"]),        # labelled (legacy clip fallback)
            dict(platform="tiktok", handed=("Hook", "T"), yt_switch="confirmed"),          # not labelled (TT has no switch)
            dict(platform="tiktok", clip_caption="", clip_tags=[]),                        # not labelled (no text)
            # --- YouTube: expect 4 labelled, 3 not labelled ---
            dict(platform="youtube", handed=("#ad Hook", "T")),                            # labelled (handed #ad)
            dict(platform="youtube", handed=("No tag here", "T"), yt_switch="confirmed"),  # labelled (verified switch)
            dict(platform="youtube", clip_caption="", clip_tags=[], yt_switch="confirmed"),# labelled (empty text + verified switch)
            dict(platform="youtube", exact=("Exact #advertisement", "T")),                 # labelled (exact fallback)
            dict(platform="youtube", handed=("No tag here", "T"), yt_switch="pending"),    # not labelled (pending switch)
            dict(platform="youtube", handed=("Hook #adventure", "T")),                     # not labelled (lookalike)
            dict(platform="youtube", exact=("Exact plain", "T")),                          # not labelled (exact without tag)
            # --- Excluded: non-published statuses ---
            dict(platform="instagram", status="pending", handed=("#ad", "T")),
            dict(platform="youtube", status="unknown", handed=("#ad", "T"), yt_switch="confirmed"),
            dict(platform="youtube", status="failed_safe", handed=("Plain", "T")),
            dict(platform="tiktok", status="failed", handed=("Plain", "T")),
            # --- Excluded: unpaid & warm-ups ---
            dict(platform="instagram", kind="unpaid-id", handed=("Unpaid", "T")),
            dict(platform="youtube", kind="unpaid-source", handed=("Unpaid", "T")),
            dict(platform="instagram", kind="warmup-lower", handed=("Warm", "T")),
            dict(platform="youtube", kind="warmup-mixed", handed=("Warm", "T")),
            dict(platform="tiktok", kind="warmup-row", handed=("Warm", "T")),
        ]
        for idx, spec in enumerate(rows, start=1):
            _seed_post(env, idx=idx, **spec)

        counts = adlabel.status(env.conn)
        assert counts == {
            "instagram": {"labelled": 3, "not_labelled": 4},
            "tiktok": {"labelled": 2, "not_labelled": 2},
            "youtube": {"labelled": 4, "not_labelled": 3},
        }
        assert cli.main(["adlabel", "status"]) == 0
        assert capsys.readouterr().out.splitlines() == [
            "instagram: 3 labelled, 4 not labelled",
            "tiktok: 2 labelled, 2 not labelled",
            "youtube: 4 labelled, 3 not labelled",
        ]
    finally:
        env.conn.close()
