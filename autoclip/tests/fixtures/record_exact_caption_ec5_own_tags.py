"""EC5: a clip whose own tags hold one disclosure tag, for a campaign that requires none. Recorded from the code at
commit 0e54802 (before exact captions): run with that commit's src on PYTHONPATH, from the autoclip folder."""
import json
import sys

sys.path.insert(0, "tests")

from conftest import make_campaign  # noqa: E402

from autoclip import loop  # noqa: E402
from autoclip.types import ClipRecord  # noqa: E402

out = []
for platform in ("instagram", "youtube"):
    for own in ("#ad", "#sponsored", "#Advertisement"):
        for required in ([], ["#acme"]):
            camp = make_campaign(id="ec5", platforms=[platform], required_tags=required, required_mentions=[])
            clip = ClipRecord(id="7", campaign_id="ec5", source_sha256="s", path="/nonexistent/ec5.mp4", duration_s=32.0,
                              caption_text="Two enemies and one bullet left.", hashtags=[own, "#podcast", "#startup"],
                              title="A moment worth seeing")
            caption, tags, title = loop.build_caption(clip, camp, platform, "podcasts")
            out.append({"platform": platform, "own": own, "required": required,
                        "expected": [caption, list(tags), title]})
print(json.dumps(out, indent=1))
