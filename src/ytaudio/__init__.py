"""ytaudio - high-fidelity YouTube audio extraction for videos and playlists.

Design principle: preserve the best audio stream YouTube actually serves.
Never claim that a lossy -> lossless conversion improves quality.
"""

__version__ = "1.0.0"

APP_NAME = "ytaudio"

__all__ = ["__version__", "APP_NAME"]
