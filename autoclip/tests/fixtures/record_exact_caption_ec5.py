"""Record the EC5 expected outputs. Run ONCE, from the code as it was before exact captions (commit 0e54802):

    cd autoclip && PYTHONPATH=src:tests python tests/fixtures/record_exact_caption_ec5.py

Never run it again to make a failing test pass: a difference is what EC5 forbids.
"""
import json
from pathlib import Path

from exactkit import ec5_cases, ec5_outputs

OUT = Path(__file__).with_name("exact_caption_ec5.json")
OUT.write_text(json.dumps({c["id"]: ec5_outputs(c) for c in ec5_cases()}, indent=0, sort_keys=True, ensure_ascii=True) + "\n",
               encoding="utf-8")
print(len(ec5_cases()), "cases written to", OUT)
