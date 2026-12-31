"""Opt-in real CPU/GPU round trip. No live microphone, speaker or agent account."""

import asyncio
import io
import os
import queue

import numpy as np
import pytest
import soundfile as sf

from juno.asr.catalog import Store
from juno.asr.ears import Ears
from juno.config import DEFAULT_VOICE, data_home
from juno.tts.provider import RATE, Ratts

pytestmark = pytest.mark.skipif(
    not os.getenv("JUNO_AUDIO_TEST"), reason="set JUNO_AUDIO_TEST to an installed recognizer"
)


def test_real_synthesis_enrollment_and_dictation(tmp_path):
    from scipy.signal import resample_poly

    async def render():
        engine = Ratts(tmp_path)
        try:

            async def say(voice):
                parts = [
                    p async for p in engine.stream("Tell me a story about the moon and the stars.", voice)
                ]
                return np.frombuffer(b"".join(parts), dtype="<i2")

            samples = await say(DEFAULT_VOICE)
            assert samples.size > RATE and np.std(samples) > 50
            if engine.model.has_voice_cloning:
                wav = io.BytesIO()
                sf.write(wav, np.tile(samples, 2), RATE, format="WAV")
                await engine.clone("temporary", wav.getvalue())
                assert np.std(await say("temporary")) > 50
                assert list(tmp_path.iterdir()) == [tmp_path / "temporary.safetensors"]
            return samples
        finally:
            await engine.close()

    samples = asyncio.run(render())
    audio = resample_poly(samples.astype(np.float32), 16000, RATE)
    pcm = np.pad(np.clip(audio, -32768, 32767).astype("<i2"), (8000, 64000)).tobytes()
    results = queue.Queue()

    def emit(kind, **data):
        if kind in ("ears_draft", "ears_error"):
            results.put((kind, data["text"]))

    def unexpected(*args):
        results.put(("agent", "unexpected turn"))

    ears = Ears(
        Store(data_home() / "models"),
        os.environ["JUNO_AUDIO_TEST"],
        emit,
        lambda text: results.put(("call", text)),
        unexpected,
        unexpected,
    )
    try:
        assert ears.loaded.wait(60) and ears.ready.is_set(), ears.error
        ears.mic(True)
        for expected in ("call", "ears_draft"):
            if expected == "ears_draft":
                ears.reply_finished()
                ears.configure(mode="dictate")
            for i in range(0, len(pcm) - 2559, 2560):
                while ears.jobs.qsize() > 15:
                    if ears.stopped.wait(0.02):
                        pytest.fail("worker stopped")
                ears.feed(pcm[i : i + 2560])
            kind, text = results.get(timeout=30)
            assert kind == expected and "moon" in text.lower(), (kind, text)
    finally:
        ears.close()
