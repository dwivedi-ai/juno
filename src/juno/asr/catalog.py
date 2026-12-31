"""A model is a pinned set of artifacts. Shared components are downloaded once."""

import hashlib
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event

import httpx


@dataclass(frozen=True)
class Artifact:
    repo: str
    revision: str
    file: str
    size: int
    sha: str

    @property
    def url(self):
        return f"https://huggingface.co/{self.repo}/resolve/{self.revision}/{self.file}"


SMALL = Artifact(
    "handy-computer/parakeet-tdt_ctc-110m-gguf",
    "1c3f0d5378fdd358905cc410a93ed9e64f52d170",
    "parakeet-tdt_ctc-110m-Q8_0.gguf",
    135373280,
    "7dd44c74a331d788a4e5f8b16913b3feb29ced22cf5613aad0e0f6cd30516296",
)
UNIFIED = Artifact(
    "handy-computer/parakeet-unified-en-0.6b-gguf",
    "843b1b175ace04f5a89d379c79e2518c0d065b25",
    "parakeet-unified-en-0.6b-Q8_0.gguf",
    731357568,
    "4b50b6dd862bf6e346929aaf4f5eaacec003bfa3f56462d6c874b41ef2f38795",
)
NEMOTRON = Artifact(
    "handy-computer/nemotron-3.5-asr-streaming-0.6b-gguf",
    "53ce288f69326b415aeef030cfcb02a08a8096dd",
    "nemotron-3.5-asr-streaming-0.6b-Q8_0.gguf",
    751094240,
    "b94545b313b3223fda7b2857a52681da813935c2127643d1e9ff0c23d988089c",
)
VAD = Artifact(
    "handy-computer/silero-vad-v6.2-gguf",
    "a9b2d61c20ae4ddf3644edb34969e8185a485448",
    "silero-vad-v6.2-F32.gguf",
    1241056,
    "0d871a800c420fdd5d1b17a3aea4296d1c39608f0ff4a9295eb76457eb1c88e6",
)
TURN = Artifact(
    "pipecat-ai/smart-turn-v3",
    "f766f81d3cfdf7737ac64aad813d91bbfd56bf93",
    "smart-turn-v3.2-cpu.onnx",
    8679182,
    "2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f",
)


@dataclass(frozen=True)
class Recognizer:
    name: str
    detail: str
    primary: Artifact

    @property
    def files(self):
        return tuple(dict.fromkeys((VAD, TURN, SMALL, self.primary)))


MODELS = {
    "unified": Recognizer("Parakeet Unified", "0.6B · Live captions · Recommended", UNIFIED),
    "compact": Recognizer("Parakeet Compact", "110M · Periodic captions · Low memory", SMALL),
    "nemotron": Recognizer("Nemotron 3.5", "0.6B · Live captions · Streaming", NEMOTRON),
}


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.verified: dict[Artifact, tuple[int, int]] = {}

    def valid(self, asset: Artifact, verify=False) -> bool:
        path = self.root / asset.file
        try:
            stat = path.stat()
        except FileNotFoundError:
            return False
        if stat.st_size != asset.size:
            return False
        stamp = stat.st_ino, stat.st_mtime_ns
        if verify and self.verified.get(asset) != stamp:
            with path.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != asset.sha:
                    return False
            self.verified[asset] = stamp
        return True

    def describe(self, key: str) -> dict:
        model = MODELS[key]
        missing = sum(f.size for f in model.files if not self.valid(f))
        return dict(
            id=key,
            name=model.name,
            detail=model.detail,
            installed=not missing,
            missing=missing,
            size=sum(f.size for f in model.files),
        )

    def check(self, key: str):
        for file in MODELS[key].files:
            if not self.valid(file, verify=True):
                raise ValueError(f"Missing or corrupt {file.file}. Install {MODELS[key].name} again.")

    def remove(self, key: str, selected: str):
        if key == selected or MODELS[key].primary in MODELS[selected].files:
            raise ValueError("This model is in use for recognition or interruption detection.")
        (self.root / MODELS[key].primary.file).unlink(missing_ok=True)

    def install(self, key: str, progress: Callable[[int, int], None], stop: Event):
        todo = [f for f in MODELS[key].files if not self.valid(f, verify=True)]
        total = sum(f.size for f in todo)
        if shutil.disk_usage(self.root).free < total:
            raise ValueError("Not enough free space for this download.")
        done = 0
        progress(0, total)
        for asset in todo:
            if stop.is_set():
                return
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as target:
                tmp = Path(target.name)
            try:
                digest = hashlib.sha256()
                with (
                    tmp.open("wb") as target,
                    httpx.stream("GET", asset.url, follow_redirects=True, timeout=40) as response,
                ):
                    response.raise_for_status()
                    for chunk in response.iter_bytes(256 * 1024):
                        if stop.is_set():
                            return
                        if target.tell() + len(chunk) > asset.size:
                            raise ValueError("Download exceeded the expected size.")
                        target.write(chunk)
                        digest.update(chunk)
                        progress(done + target.tell(), total)
                if tmp.stat().st_size != asset.size or digest.hexdigest() != asset.sha:
                    raise ValueError(f"Integrity check failed for {asset.file}. Please retry.")
                os.replace(tmp, self.root / asset.file)
                done += asset.size
            finally:
                tmp.unlink(missing_ok=True)
