"""Private, atomic voice enrollment. Only conditioning tensors are retained."""

import io
import os
import re
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf

from ..config import ASSETS, DEFAULT_VOICE, VOICE_PATTERN

MAX_BYTES = 16 * 1024 * 1024


def decode(data: bytes, rate: int) -> np.ndarray:
    from scipy.signal import resample_poly

    if len(data) > MAX_BYTES:
        raise ValueError("Audio must be 16 MiB or smaller.")
    try:
        with sf.SoundFile(io.BytesIO(data)) as f:
            if f.format not in {"WAV", "WAVEX", "FLAC", "OGG", "MP3"}:
                raise ValueError("Choose a WAV, FLAC, MP3 or Ogg recording.")
            if f.channels not in (1, 2) or not 8000 <= f.samplerate <= 96000:
                raise ValueError("Use mono or stereo audio at 8 to 96 kHz.")
            if not 3 <= len(f) / f.samplerate <= 30:
                raise ValueError("Choose 3 to 30 seconds of speech.")
            samples = f.read(30 * f.samplerate, dtype="float32", always_2d=True).mean(axis=1)
            source_rate = f.samplerate
    except sf.LibsndfileError as e:
        raise ValueError("Could not decode this recording. Try WAV or FLAC.") from e
    if len(samples) < 3 * source_rate or not np.isfinite(samples).all() or np.std(samples) < 0.001:
        raise ValueError("The recording is too quiet or incomplete.")
    return np.clip(resample_poly(samples, rate, source_rate), -1, 1)


class Voices:
    def __init__(self, root: Path):
        self.root = root

    def names(self) -> list[str]:
        return [
            DEFAULT_VOICE,
            *sorted(
                p.stem
                for p in self.root.glob("*.safetensors")
                if p.stem != DEFAULT_VOICE and re.fullmatch(VOICE_PATTERN, p.stem)
            ),
        ]

    def path(self, name: str) -> Path:
        if not re.fullmatch(VOICE_PATTERN, name):
            raise ValueError("Use lowercase letters, digits, hyphens and underscores for the voice name.")
        return (ASSETS if name == DEFAULT_VOICE else self.root) / f"{name}.safetensors"

    def enroll(self, model, name: str, data: bytes):
        dest = self.path(name)
        if dest.exists() or name == DEFAULT_VOICE:
            raise ValueError("This voice name is already in use.")
        if not model.has_voice_cloning:
            raise ValueError(
                "Cloning needs access to kyutai/pocket-tts. Accept its terms, run hf auth login and restart Juno."
            )
        import torch
        from pocket_tts import export_model_state

        samples = decode(data, model.config.mimi.sample_rate)
        state = model.get_state_for_audio_prompt(torch.from_numpy(samples).unsqueeze(0))
        with tempfile.TemporaryDirectory(dir=self.root) as folder:
            tmp = Path(folder) / "voice.safetensors"
            export_model_state(state, tmp)
            tmp.chmod(0o600)
            os.link(tmp, dest)  # publish complete state without replacing an existing profile

    def remove(self, name: str):
        if name == DEFAULT_VOICE:
            raise ValueError("The default voice cannot be removed.")
        self.path(name).unlink(missing_ok=True)
