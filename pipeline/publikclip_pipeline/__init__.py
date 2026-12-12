"""publikclip pipeline: long video in, scored vertical clips out.

Everything heavy runs locally. The network calls are ingest and model
downloads and the scoring/music calls of the JUDGE step (publik API, your own
Gemini key, or none with Ollama).
"""

from . import compat as _compat

# speechbrain's lazy modules broke every fresh Windows run (compat.py): guard
# them from the first import on, whoever imports speechbrain.
_compat.install_import_guard()

__version__ = "0.1.0"
