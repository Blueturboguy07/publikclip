"""The `autoclip` profile: everything the autonomous clipping loop needs on top
of the stock pipeline, reachable only through `publikclip run --profile autoclip`.

Modules (all pure and unit-testable unless noted):

  options      AutoclipOptions, the JSON-serialisable knobs of the profile
  text         word flattening and sentence splitting
  tighten      gap tightening: pause detection, cut planning, and output-time remapping
  hook         hook trim and hook rejection rules (SPEC 3a)
  frame1       first-frame face / motion check (ffmpeg, optional face model)
  lengths      length targets and experiment bucket selection (SPEC 3b)
  originality  storyline edit, context card, TTS line: prompts and validation (SPEC 3c)
  rotation     caption preset and card style rotation (SPEC 3c)
  cards        context card as ASS drawing, one look per card style (SPEC 3c)
  tts          optional local text to speech intro, OFF by default (SPEC 3c)
  loop         loop ending rule (SPEC 3d)
  phash        perceptual hash per rendered clip (SPEC 3e)
  stage        AutoclipStage: plans which clips to make and how (between score and camera)
  render       render_unit: one ffmpeg pass for single or storyline clips

The pre-publish score itself lives in scoring/rubric.py (`prepublish_score`).
"""

PROFILE_NAME = "autoclip"
