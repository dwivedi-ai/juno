import io

import numpy as np
import pytest
import soundfile as sf

from juno.asr.ears import CALLED, STOP_ONLY, strip_call, strip_echo, turn_features
from juno.config import DEFAULT_VOICE
from juno.tts.speech import Speech, TagHider
from juno.tts.voices import Voices, decode


@pytest.mark.parametrize("call", ["Hey Juno, ready?", "Juneau, ready?", "Ready, Juno?", "A Juno, ready?"])
def test_calls(call):
    assert CALLED.search(call)
    assert strip_call(call).lower() == "ready?"


@pytest.mark.parametrize(
    "line", ["a Juno probe", "Juno was a film.", "Hi Bruno, open this.", "Wait until Monday."]
)
def test_not_addressed(line):
    assert not CALLED.search(line)
    assert not STOP_ONLY.match(line)


def test_interruption():
    assert STOP_ONLY.match("Wait, stop.")
    assert (
        strip_echo(
            "France for centuries actually make it shorter of government",
            "France for centuries of government",
        )
        == "actually make it shorter"
    )


def test_features():
    x = turn_features(np.zeros(32000))
    assert x.shape == (1, 80, 800)
    assert np.isfinite(x).all()


def test_sentence_boundaries():
    speech = Speech({"Juno": "June-oh"})
    assert list(speech.feed("[ca")) == []
    assert list(speech.feed("lm] Wait... Dr. Juno is ready. Go! ")) == [
        ("Wait... Dr. June-oh is ready.", "calm"),
        ("Go!", "calm"),
    ]
    assert list(
        speech.feed(
            "[neutral] Try [this](https://abc.xyz).\n```py\nprint(123)\n```\nDone!\nSources: https://example.com",
            flush=True,
        )
    ) == [("Try this.", "neutral"), ("Done!", "excited")]


def test_hide_split_tags():
    h = TagHider()
    assert "".join(h.feed(c) for c in "[calm]Test [42][listen]") + h.flush() == "Test [42]"


@pytest.mark.parametrize("bad", ["", "../escape", "ABC", "a/b", "x.wav", "x" * 41, "/tmp/secret"])
def test_profile_names(home, bad):
    with pytest.raises(ValueError):
        Voices(home / "voices").path(bad)


def test_builtin_is_protected(home):
    v = Voices(home / "voices")
    assert v.names() == [DEFAULT_VOICE]
    assert not list((home / "voices").iterdir())
    with pytest.raises(ValueError):
        v.remove(DEFAULT_VOICE)
    with pytest.raises(ValueError):
        v.enroll(None, DEFAULT_VOICE, b"")


def test_reject_bad_audio():
    with pytest.raises(ValueError):
        decode(b"not an audio file", 24000)
    for n in (8000, 24000, 248001):
        wav = io.BytesIO()
        sf.write(wav, np.zeros(n), 8000, format="WAV")
        with pytest.raises(ValueError):
            decode(wav.getvalue(), 24000)


def test_valid_stereo():
    a = np.sin(np.arange(48000) * 0.2) * 0.3
    buf = io.BytesIO()
    sf.write(buf, np.stack([a, a], axis=1), 16000, format="FLAC")
    assert decode(buf.getvalue(), 24000).shape == (72000,)
