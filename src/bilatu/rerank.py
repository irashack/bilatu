"""An optional local reranker: a small cross-encoder (ms-marco-MiniLM-L6-v2, ONNX) on the CPU.

It scores how well each passage answers the query and reorders search results by that score.
No paid API and no network: the model is a directory on disk (the image bakes one in at
/opt/bilatu/models/ms-marco-MiniLM-L6-v2). When it is off, missing, slow or fails, the
backend's own order stands."""
from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
from pathlib import Path

log = logging.getLogger("bilatu.rerank")

DEFAULT_MODEL = "/opt/bilatu/models/ms-marco-MiniLM-L6-v2"
MAX_PASSAGES = 64
# Passages scored per model run. Attention memory grows with batch x tokens^2: 64 passages of
# 256 tokens took the server past 512 MiB; 8 keep a run near 30 MiB.
BATCH = 8
# The model's logits run from about -11 to +11, and a plain sigmoid pins every relevant result
# at 0.99+. Dividing by this first spreads the top while keeping nonsense near 0.
TEMPERATURE = 4.0


class Reranker:
    """Loads lazily, on first use, in a worker thread; one model per process."""

    def __init__(self, model_dir: str, max_length: int = 256, threads: int = 2):
        self.model_dir = Path(model_dir)
        self.max_length = max_length
        self.threads = threads
        self._lock = threading.Lock()
        self._run = threading.Lock()        # one scoring run at a time, process-wide
        self._session = None
        self._tokenizer = None
        self.broken = ""                    # why it cannot run, once it has failed to load

    def _load(self) -> None:
        with self._lock:
            if self._session is not None or self.broken:
                return
            try:
                # onnxruntime 1.32's Linux wheels link Microsoft's 1DS telemetry SDK, which uploads
                # to mobile.events.data.microsoft.com every few minutes once a session exists;
                # disable_telemetry_events() does not stop it, this does.
                # The image sets it too; this covers a pip install.
                os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
                import onnxruntime as ort
                from tokenizers import Tokenizer
                model = next(iter(sorted(self.model_dir.glob("*.onnx"))), None)
                if model is None:
                    raise FileNotFoundError(f"no .onnx model in {self.model_dir}")
                tok = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
                tok.enable_truncation(max_length=self.max_length)
                tok.enable_padding(pad_id=0, pad_token="[PAD]")
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = self.threads
                opts.inter_op_num_threads = 1
                # Without the arena, memory a run used goes back after it; with it, the peak of
                # the largest run stays allocated for the life of the process.
                opts.enable_cpu_mem_arena = False
                self._session = ort.InferenceSession(str(model), opts, providers=["CPUExecutionProvider"])
                self._tokenizer = tok
                log.info("reranker loaded: %s", model)
            except Exception as exc:        # a missing extra, a missing model, a bad file
                self.broken = f"{type(exc).__name__}: {exc}"[:300]
                log.warning("reranker off: %s", self.broken)

    def score_sync(self, query: str, passages: list[str]) -> list[float]:
        """Relevance in 0..1 for each passage, in the order given."""
        self._load()
        if self.broken:
            raise RuntimeError(self.broken)
        import numpy as np
        wanted = {i.name for i in self._session.get_inputs()}
        scores: list[float] = []
        with self._run:
            for start in range(0, len(passages), BATCH):
                enc = self._tokenizer.encode_batch([(query, p) for p in passages[start:start + BATCH]])
                feeds = {"input_ids": np.array([e.ids for e in enc], dtype=np.int64),
                         "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
                         "token_type_ids": np.array([e.type_ids for e in enc], dtype=np.int64)}
                logits = self._session.run(None, {k: v for k, v in feeds.items() if k in wanted})[0]
                for row in logits:
                    x = float(row[0] if hasattr(row, "__len__") else row)
                    scores.append(1.0 / (1.0 + math.exp(-x / TEMPERATURE)))
        return scores

    async def score(self, query: str, passages: list[str]) -> list[float]:
        return await asyncio.to_thread(self.score_sync, query, passages[:MAX_PASSAGES])


async def rerank(reranker: Reranker | None, query: str, rows: list[dict], timeout: float,
                 text=lambda r: f"{r.get('title', '')}. {r.get('snippet', '')}") -> list[dict]:
    """`rows` reordered by relevance, each with a `score`; the original order on any failure."""
    if reranker is None or len(rows) < 2:
        return rows
    head, tail = rows[:MAX_PASSAGES], rows[MAX_PASSAGES:]
    try:
        scores = await asyncio.wait_for(reranker.score(query, [text(r) for r in head]), timeout)
    except Exception as exc:
        log.info("rerank skipped, backend order kept: %s", type(exc).__name__)
        return rows
    ranked = sorted(zip(scores, range(len(head)), head), key=lambda x: (-x[0], x[1]))
    return [{**r, "score": round(s, 4)} for s, _, r in ranked] + tail


def check(model_dir: str = DEFAULT_MODEL) -> None:
    """`bilatu rerank-check`: load the model, rank two passages, then score a worst-case set
    (MAX_PASSAGES passages at full length) and report peak memory. The image build runs it."""
    import resource
    r = Reranker(model_dir)
    good, bad = r.score_sync("how many legs does a spider have",
                             ["Spiders have eight legs and two body segments.",
                              "The stock market closed higher on Tuesday."])
    if not good > bad:
        raise SystemExit(f"rerank-check: the model ranked the wrong passage first ({good:.3f} <= {bad:.3f})")
    if good > 0.995:
        raise SystemExit(f"rerank-check: the top score saturates ({good:.4f})")
    long = "Spiders are arthropods with eight legs and chelicerae with fangs. " * 40
    r.score_sync("spider legs", [long] * MAX_PASSAGES)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    if peak > 300:
        raise SystemExit(f"rerank-check: peak memory {peak} MiB for {MAX_PASSAGES} long passages (limit 300)")
    print(f"rerank-check ok: {good:.3f} > {bad:.3f}, peak {peak} MiB ({r.model_dir})")
