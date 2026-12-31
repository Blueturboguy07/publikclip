"""Diarization clustering tests, including the exact shape that span-locked
the first implementation into an infinite loop."""

import numpy as np

from publikclip_pipeline.diarize import cluster


def test_turns_of_terminates_on_same_speaker_islands():
    """A short turn sitting across silence gaps from SAME-speaker neighbors
    must not loop forever (the production hang: relabel was a no-op but the
    loop flag fired anyway)."""
    windows = [
        (0.0, 5.0), (5.0, 10.0),      # speaker 0, long
        (20.0, 20.6),                  # speaker 0, tiny island across a gap
        (40.0, 45.0), (45.0, 50.0),    # speaker 0, long
    ]
    labels = np.array([0, 0, 0, 0, 0])
    turns = cluster.turns_of(windows, labels)  # must return, not hang
    assert turns == [
        {"speaker": 0, "start": 0.0, "end": 10.0},
        {"speaker": 0, "start": 20.0, "end": 20.6},
        {"speaker": 0, "start": 40.0, "end": 50.0},
    ]


def test_voices_absorbs_short_voice():
    windows = [(float(i * 2), float(i * 2 + 2)) for i in range(10)]
    # HS12: a distinct voice heard for less than 6 seconds goes to the nearest voice.
    embeddings = np.eye(2)[[0, 0, 0, 0, 1, 0, 0, 0, 0, 0]]
    labels = cluster.voices(windows, windows, embeddings)
    assert labels.tolist() == [0] * 10
    turns = cluster.turns_of(windows, labels)
    assert len(turns) == 1
    assert turns[0]["speaker"] == 0


def test_turns_of_keeps_real_turn_taking():
    windows = [(float(i * 2), float(i * 2 + 2)) for i in range(10)]
    labels = np.array([0] * 5 + [1] * 5)
    turns = cluster.turns_of(windows, labels)
    assert [t["speaker"] for t in turns] == [0, 1]


def test_assign_words_largest_intersection():
    segments = [
        {"start": 0.0, "end": 10.0, "words": [
            {"word": "hi", "start": 1.0, "end": 1.4},
            {"word": "yo", "start": 6.0, "end": 6.4},
        ]},
    ]
    turns = [
        {"speaker": 0, "start": 0.0, "end": 5.0},
        {"speaker": 1, "start": 5.0, "end": 10.0},
    ]
    cluster.assign_words(segments, turns)
    words = segments[0]["words"]
    assert words[0]["speaker"] == 0
    assert words[1]["speaker"] == 1


def test_voices_two_clear_speakers():
    rng = np.random.default_rng(0)
    a = rng.normal(0, 0.05, (40, 192)) + np.eye(192)[0]
    b = rng.normal(0, 0.05, (40, 192)) + np.eye(192)[1]
    emb = np.vstack([a, b])
    emb = emb / np.linalg.norm(emb, axis=1, keepdims=True)
    # HS12: a sentence ending and a pause both split speech into pieces.
    words = [{"word": word, "start": i, "end": i + 1} for i, word in enumerate(["We", "waited.", "They", "came."])]
    words[3].update(start=5, end=6)
    assert cluster.pieces_of([{"words": words}]) == [(0, 2), (2, 3), (5, 6)]
    windows = [(i / 5, (i + 1) / 5) for i in range(80)]
    pieces = [(0, 4), (4, 8), (8, 12), (12, 16)]
    labels = cluster.voices(pieces, windows, emb)
    assert labels.tolist() == [0, 0, 1, 1]
