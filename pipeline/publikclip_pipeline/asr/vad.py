"""Voice activity detection for TRANSCRIBE: Silero VAD from the copy that
ships inside the app (vendor/silero_vad), never through torch.hub.

whisperX's own ``vad_method="silero"`` runs ``torch.hub.load(
'snakers4/silero-vad', trust_repo=True)``. On a first run that asks the
GitHub API whether the repo is a fork (60 requests an hour per network
address without a token) and downloads the repo; on every later run it still
asks github.com which branch is the default. On a shared network (a campus,
an office, a cloud runner) the API answered "HTTP Error 403: rate limit
exceeded" and the job stopped at "Could not load the small speech model"
(Dec 2026 blind test, 2 of 3 Mac sessions). The bundled model is the same
v6.2.3 file torch.hub fetched, and whisperX receives it as ``vad_model=``,
which it prefers over ``vad_method``."""

from __future__ import annotations

# whisperX's defaults in load_model(); merge_chunks reads them from there.
VAD_OPTIONS = {"chunk_size": 30, "vad_onset": 0.500, "vad_offset": 0.363}


def bundled_vad(options: dict | None = None):
    """A whisperX Vad that runs the bundled Silero model. Imports whisperx
    and torch, so call it inside the stage."""
    import torch
    from whisperx.vads import Silero, Vad

    from ..vendor.silero_vad import utils_vad

    opts = {**VAD_OPTIONS, **(options or {})}

    class BundledSilero(Silero):
        # Silero.__init__ is the torch.hub call; everything else (the call
        # that returns speech segments, preprocess_audio, merge_chunks) is
        # whisperX's own code.
        def __init__(self, **kwargs):
            Vad.__init__(self, kwargs["vad_onset"])
            self.vad_onset = kwargs["vad_onset"]
            self.chunk_size = kwargs["chunk_size"]
            self.vad_pipeline = utils_vad.init_jit_model(str(utils_vad.JIT_PATH), torch.device("cpu"))
            self.get_speech_timestamps = utils_vad.get_speech_timestamps
            self.read_audio = None

    return BundledSilero(**opts)
