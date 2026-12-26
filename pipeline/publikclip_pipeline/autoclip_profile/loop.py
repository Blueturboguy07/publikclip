"""Loop ending rule (SPEC 3d, research R8).

Clips under LOOP_UNDER_S seconds are built to loop: the last LOOP_XFADE_S of
picture cross-fades into a still of the first frame, so the final frame equals
the first, and the audio fades out and back in over a few milliseconds so the
restart has no click. Longer clips instead end within ENDING_MAX_AFTER_PAYOFF_S
of the payoff (`lengths.fit_window` ends the clip at the payoff sentence).
"""

from __future__ import annotations

LOOP_UNDER_S = 20.0
LOOP_XFADE_S = 0.4
AUDIO_EDGE_FADE_S = 0.08
ENDING_MAX_AFTER_PAYOFF_S = 2.0


def wants_loop(duration: float) -> bool:
    return duration < LOOP_UNDER_S


def ending_ok(clip_end: float, payoff_end: float | None) -> bool:
    """True when the clip ends no earlier than the payoff and within 2 s after it."""
    if payoff_end is None:
        return False
    return payoff_end - 0.05 <= clip_end <= payoff_end + ENDING_MAX_AFTER_PAYOFF_S


def loop_potential(duration: float, ends_on_payoff: bool, loop_built: bool) -> float:
    """0 to 1 for the pre-publish score: a built loop is full marks, otherwise a
    clean payoff ending plus short length."""
    if loop_built:
        return 1.0
    short = 1.0 if duration < 30 else 0.5 if duration < 45 else 0.0
    return min(1.0, (0.6 if ends_on_payoff else 0.0) + 0.4 * short)


def loop_video_filters(in_label: str, out_label: str, duration: float, fps: float) -> list[str]:
    """ffmpeg filter_complex fragments: cross-fade the tail of `in_label` into a
    still of its first frame; output keeps the same duration.

    The still is made from the first frame of the same stream, so the cross-fade
    ends exactly on the opening picture."""
    x = min(LOOP_XFADE_S, max(0.1, duration / 4.0))
    offset = max(0.0, duration - x)
    frames = max(2, int(round(x * fps)))
    return [
        f"[{in_label}]split=2[lp_main][lp_head]",
        f"[lp_head]trim=end_frame=1,setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop={frames}[lp_still]",
        f"[lp_main][lp_still]xfade=transition=fade:duration={x:.3f}:offset={offset:.3f}[{out_label}]",
    ]


def loop_audio_filter(duration: float) -> str:
    """Short fade in and fade out so the audio restarts without a click."""
    f = AUDIO_EDGE_FADE_S
    return f"afade=t=in:st=0:d={f},afade=t=out:st={max(0.0, duration - f):.3f}:d={f}"
