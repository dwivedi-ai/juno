"""One owner per native session. Adapt batch-only ASR to partial and final transcripts."""

import os
from contextlib import ExitStack
from dataclasses import dataclass

import numpy as np

from .catalog import MODELS, SMALL, TURN, VAD, Store


@dataclass
class Caption:
    committed: str = ""
    tentative: str = ""


class BatchStream:
    """Refresh the tentative caption every 800 ms, then decode once at the endpoint."""

    def __init__(self, session):
        self.session = session
        self.audio = []
        self.caption = Caption()

    def feed(self, samples):
        self.audio.append(samples)
        if len(self.audio) % 5 == 0:
            self.caption = Caption(tentative=self.session.run(np.concatenate(self.audio)).text)

    def text(self):
        return self.caption

    def finalize(self):
        self.caption = Caption(committed=self.session.run(np.concatenate(self.audio)).text)

    def reset(self):
        self.audio.clear()


class Engines:
    def __init__(self, store: Store, key: str, resources: ExitStack):
        import onnxruntime as ort
        import transcribe_cpp as tc

        store.check(key)
        primary = MODELS[key].primary
        backend = os.getenv("JUNO_EARS_BACKEND", "vulkan")
        try:
            model = tc.Model(store.root / primary.file, backend=backend)
        except tc.TranscribeError:
            if backend == "cpu":
                raise
            model = tc.Model(store.root / primary.file, backend="cpu")
        resources.enter_context(model)
        self.backend = str(model.backend)
        threads = int(os.getenv("JUNO_EARS_THREADS", "0")) or (2 if "vulkan" in self.backend.lower() else 4)
        self.main = resources.enter_context(model.session(n_threads=threads))
        self.batch = primary == SMALL
        if self.batch:
            self.peek = self.main
        else:
            helper = resources.enter_context(tc.Model(store.root / SMALL.file, backend="cpu"))
            self.peek = resources.enter_context(helper.session(n_threads=threads))
        vad = resources.enter_context(tc.Model(store.root / VAD.file, backend="cpu"))
        self.vad = resources.enter_context(vad.vad_session(n_threads=1))
        opts = ort.SessionOptions()
        opts.inter_op_num_threads, opts.intra_op_num_threads = 1, 2
        self.turn = ort.InferenceSession(
            str(store.root / TURN.file), opts, providers=["CPUExecutionProvider"]
        )

    def stream(self):
        return BatchStream(self.main) if self.batch else self.main.stream()
