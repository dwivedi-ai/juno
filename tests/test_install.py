import hashlib
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from juno.asr import catalog
from juno.config import Preferences


@pytest.fixture
def sample(home, monkeypatch):
    asset = catalog.Artifact("owner/repo", "version", "model.bin", 4, hashlib.sha256(b"abcd").hexdigest())
    monkeypatch.setitem(catalog.MODELS, "test", SimpleNamespace(name="test", files=(asset,)))
    return catalog.Store(home / "models"), asset


def mock_download(monkeypatch, data):
    @contextmanager
    def stream(*args, **kwargs):
        yield SimpleNamespace(raise_for_status=lambda: None, iter_bytes=lambda size: iter(data))

    monkeypatch.setattr(catalog.httpx, "stream", stream)


def test_install_and_repair(sample, monkeypatch):
    store, asset = sample
    mock_download(monkeypatch, [b"ab", b"cd"])
    store.install("test", lambda *args: None, Event())
    store.check("test")
    path = store.root / asset.file
    path.write_bytes(b"xxxx")
    with pytest.raises(ValueError):
        store.check("test")
    store.install("test", lambda *args: None, Event())
    assert path.read_bytes() == b"abcd"


@pytest.mark.parametrize("chunks", [[b"XXXX"], [b"a"], [b"abcdef"]])
def test_invalid_bytes_never_published(sample, monkeypatch, chunks):
    store, _ = sample
    mock_download(monkeypatch, chunks)
    with pytest.raises(ValueError):
        store.install("test", lambda *args: None, Event())
    assert list(store.root.iterdir()) == []


def test_cancel_download(sample, monkeypatch):
    store, _ = sample
    stop = Event()
    mock_download(monkeypatch, [b"ab", b"cd"])

    def cancel(n, total):
        if n > 0:
            stop.set()

    store.install("test", cancel, stop)
    assert not list(store.root.iterdir())


def test_protect_shared_assets(home):
    store = catalog.Store(home / "models")
    for model in ("compact", "unified"):
        with pytest.raises(ValueError):
            store.remove(model, "unified")


def test_settings_round_trip(home):
    choices = Preferences(agent="codex", asr="compact", voice="mine")
    choices.save(home)
    assert (home / "config/settings.json").is_file()
    assert not (home / "settings.json").exists()
    assert Preferences.read(home) == choices
    with pytest.raises(ValueError):
        Preferences.model_validate({"voice": "../unsafe"})
    with pytest.raises(ValueError):
        Preferences.model_validate({"agent": "shell"})


def test_migrate_legacy_settings(tmp_path):
    legacy = tmp_path / "settings.json"
    choices = Preferences(agent="codex", asr="compact")
    legacy.write_text(choices.model_dump_json())
    assert Preferences.read(tmp_path) == choices
    assert not legacy.exists()
    assert (tmp_path / "config/settings.json").read_text() == choices.model_dump_json()


def test_new_settings_take_priority(home):
    choices = Preferences(agent="codex")
    choices.save(home)
    legacy = home / "settings.json"
    legacy.write_text("{}")
    assert Preferences.read(home) == choices
    assert legacy.read_text() == "{}"
