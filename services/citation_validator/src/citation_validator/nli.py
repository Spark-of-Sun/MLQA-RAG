"""V6 entailment with a pinned NLI cross-encoder (blueprint 11.6, D15, R-47.6, R-47.9, R-47.10, G7.3, G7.4).

The validator calls no generative LLM (R-47.10). V6 is decided by `NliJudge`, which scores the sentence against
windows of the cited chunks with a `Scorer`:

- `NliModel`, the production scorer: an ONNX export of `cross-encoder/nli-deberta-v3-small` (default repo
  `Xenova/nli-deberta-v3-small`), read only from the local model cache (never downloaded at run time), its weights
  checked against `NLI_MODEL_HASH` (SHA-256 of `onnx/model.onnx`) before first use, run on the CPU execution
  provider with one thread, sequential execution and no graph optimizations. Every pair is padded or truncated to
  `max_tokens` and every batch is exactly `batch_size` pairs (the last one padded), so a pair's score does not
  depend on its neighbors and the same input gives the same verdict on every run and after every restart.
- Any object with the same `score_batch` method (tests use a small deterministic fake).

Thresholds, batch size, token length and window size come from the `[nli]` table of `eval/floors.toml`; task 15.12
calibrates the threshold there. When the model, its hash or that table is missing, V6 fails closed: no sentence
passes V6 and the reason says the model is not provisioned.

Windows: each cited chunk is cut into windows of consecutive sentences up to `window_chars`. A sentence is supported
when some window of some cited chunk, or, for a multi-chunk sentence, the concatenation of each cited chunk's best
window, has P(entailment) >= threshold and P(contradiction) < contradiction_max. The best window of each chunk is
the highlighted span used by V8.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)

DEFAULT_REPO = "Xenova/nli-deberta-v3-small"
DEFAULT_FILE = "onnx/model.onnx"
FLOORS = Path(__file__).resolve().parents[4] / "eval" / "floors.toml"
_BOUNDARY = re.compile(r"(?<=[.!?;:])\s+|\n+")


class NliUnavailableError(RuntimeError):
    """Model, hash or configuration missing, or hash mismatch: V6 fails closed."""


@dataclass(frozen=True)
class NliConfig:
    threshold: float
    contradiction_max: float
    batch_size: int
    max_tokens: int
    window_chars: int


def load_config(path: Path = FLOORS) -> NliConfig:
    """The `[nli]` table of eval/floors.toml; raises NliUnavailableError when it is missing or incomplete."""
    try:
        table = tomllib.loads(path.read_text(encoding="utf-8"))["nli"]
        cfg = NliConfig(
            threshold=float(table["threshold"]),
            contradiction_max=float(table["contradiction_max"]),
            batch_size=int(table["batch_size"]),
            max_tokens=int(table["max_tokens"]),
            window_chars=int(table["window_chars"]),
        )
    except (OSError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError) as exc:
        raise NliUnavailableError(f"no [nli] settings in {path.name}") from exc
    if not (0 < cfg.threshold <= 1 and 0 < cfg.contradiction_max <= 1 and cfg.batch_size >= 1):
        raise NliUnavailableError(f"invalid [nli] settings in {path.name}")
    return cfg


@dataclass(frozen=True)
class NliScore:
    entailment: float
    contradiction: float
    neutral: float = 0.0


class Scorer(Protocol):
    def score_batch(self, pairs: Sequence[tuple[str, str]]) -> list[NliScore]:
        """Scores for (premise, hypothesis) pairs; called with exactly `batch_size` pairs."""
        ...


def _softmax(logits: list[float]) -> list[float]:
    m = max(logits)
    exps = [math.exp(x - m) for x in logits]
    total = sum(exps)
    return [e / total for e in exps]


def windows(text: str, max_chars: int) -> list[tuple[int, int]]:
    """(start, end) of every window of consecutive sentences of `text` up to `max_chars`, one per start sentence."""
    units: list[tuple[int, int]] = []
    pos = 0
    for m in _BOUNDARY.finditer(text):
        if text[pos : m.start()].strip():
            units.append((pos, m.start()))
        pos = m.end()
    if text[pos:].strip():
        units.append((pos, len(text.rstrip())))
    if not units:
        return []
    out: list[tuple[int, int]] = []
    for i, (start, end) in enumerate(units):
        for _, next_end in units[i + 1 :]:
            if next_end - start > max_chars:
                break
            end = next_end
        if not out or out[-1] != (start, end):
            out.append((start, end))
    return out


@dataclass
class Judgement:
    supported: bool
    entailment: float
    reason: str
    spans: dict[str, tuple[int, int]] = field(default_factory=dict)


class EntailmentJudge(Protocol):
    """What V6 calls: `NliJudge` (feature `pinned_nli_validator` on), or the judge the gateway injects while that
    feature is off (an LLM check that can only remove; this package never imports it, R-47.10)."""

    def judge(self, hypothesis: str, premises: Sequence[tuple[str, str]]) -> Judgement: ...


@dataclass
class NliJudge:
    """V6. `scorer` and `config` are None when the model is not provisioned; then every call fails closed."""

    scorer: Scorer | None
    config: NliConfig | None
    unavailable: str = ""

    def judge(self, hypothesis: str, premises: Sequence[tuple[str, str]]) -> Judgement:
        """`premises` are (alias, chunk text) of the cited chunks, in citation order."""
        if self.scorer is None or self.config is None:
            return Judgement(False, 0.0, f"NLI model not provisioned: {self.unavailable}")
        cfg = self.config
        try:
            best: dict[str, tuple[float, tuple[int, int]]] = {}
            winner: tuple[float, list[str]] | None = None
            cands = [
                (alias, span, text[span[0] : span[1]])
                for alias, text in premises
                for span in windows(text, cfg.window_chars)
            ]
            scores = self._score([(w, hypothesis) for _, _, w in cands])
            top = 0.0
            for (alias, span, _), s in zip(cands, scores, strict=True):
                # Best window per chunk: highest entailment; on a tie the shorter (tighter highlight), then earlier.
                rank = (s.entailment, -(span[1] - span[0]))
                if alias not in best or rank > (
                    best[alias][0],
                    -(best[alias][1][1] - best[alias][1][0]),
                ):
                    best[alias] = (s.entailment, span)
                top = max(top, s.entailment)
                if self._supports(s) and (winner is None or s.entailment > winner[0]):
                    winner = (s.entailment, [alias])
            aliases = list(dict.fromkeys(a for a, _ in premises))
            if winner is None and len(aliases) > 1 and all(a in best for a in aliases):
                text_of = dict(premises)
                joined = "\n".join(text_of[a][best[a][1][0] : best[a][1][1]] for a in aliases)
                (s,) = self._score([(joined, hypothesis)])
                top = max(top, s.entailment)
                if self._supports(s):
                    winner = (s.entailment, aliases)
        except NliUnavailableError as exc:
            return Judgement(False, 0.0, f"NLI model not provisioned: {exc}")
        spans = {a: span for a, (_, span) in best.items()}
        if winner is None:
            return Judgement(False, top, f"not entailed by the cited passages ({top:.3f})", spans)
        return Judgement(True, winner[0], f"entailment {winner[0]:.3f}", spans)

    def _supports(self, s: NliScore) -> bool:
        assert self.config is not None
        return (
            s.entailment >= self.config.threshold
            and s.contradiction < self.config.contradiction_max
        )

    def _score(self, pairs: list[tuple[str, str]]) -> list[NliScore]:
        assert self.scorer is not None and self.config is not None
        size = self.config.batch_size
        out: list[NliScore] = []
        for i in range(0, len(pairs), size):
            batch = pairs[i : i + size]
            padded = batch + [("", "")] * (size - len(batch))
            out.extend(self.scorer.score_batch(padded)[: len(batch)])
        return out


class NliModel:
    """Production scorer. Loads lazily from the local cache; raises NliUnavailableError when not provisioned."""

    def __init__(
        self,
        cache_dir: Path,
        config: NliConfig,
        *,
        expected_sha256: str | None,
        repo: str = DEFAULT_REPO,
        filename: str = DEFAULT_FILE,
    ) -> None:
        self._cache_dir = cache_dir
        self._config = config
        self._expected = (expected_sha256 or "").strip().lower()
        self._repo = repo
        self._file = filename
        self._session: Any = None
        self._tokenizer: Any = None
        self._labels: dict[str, int] = {}
        self._lock = threading.Lock()
        self.weights_sha256: str | None = None

    def _local(self, name: str) -> Path:
        from huggingface_hub import hf_hub_download
        from huggingface_hub.errors import LocalEntryNotFoundError

        try:
            return Path(
                hf_hub_download(
                    self._repo, name, cache_dir=str(self._cache_dir), local_files_only=True
                )
            )
        except (LocalEntryNotFoundError, FileNotFoundError, OSError) as exc:
            raise NliUnavailableError(f"{self._repo}/{name} is not in the model cache") from exc

    def load(self) -> None:
        with self._lock:
            if self._session is not None:
                return
            if not self._expected:
                raise NliUnavailableError("NLI_MODEL_HASH is not set")
            try:
                import onnxruntime as ort
                from tokenizers import Tokenizer
            except ImportError as exc:  # pragma: no cover - both are locked dependencies
                raise NliUnavailableError("onnxruntime and tokenizers are required") from exc
            model_path = self._local(self._file)
            digest = hashlib.sha256(model_path.read_bytes()).hexdigest()
            if digest != self._expected:
                raise NliUnavailableError("NLI weights do not match NLI_MODEL_HASH")
            config = json.loads(self._local("config.json").read_text(encoding="utf-8"))
            labels = {str(v).lower(): int(k) for k, v in config["id2label"].items()}
            if not {"entailment", "contradiction"} <= set(labels):
                raise NliUnavailableError(f"unexpected NLI labels {sorted(labels)}")
            tok = Tokenizer.from_file(str(self._local("tokenizer.json")))
            tok.enable_truncation(max_length=self._config.max_tokens)
            tok.enable_padding(length=self._config.max_tokens)
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
            self._session = ort.InferenceSession(
                str(model_path), sess_options=opts, providers=["CPUExecutionProvider"]
            )
            self._tokenizer, self._labels, self.weights_sha256 = tok, labels, digest
            log.info("NLI model loaded (sha256 %s...)", digest[:12])

    def score_batch(self, pairs: Sequence[tuple[str, str]]) -> list[NliScore]:
        if len(pairs) != self._config.batch_size:
            raise ValueError(f"NLI batch must be exactly {self._config.batch_size} pairs")
        self.load()
        import numpy as np

        encs = self._tokenizer.encode_batch(list(pairs))
        feeds = {
            "input_ids": np.array([e.ids for e in encs], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in encs], dtype=np.int64),
            "token_type_ids": np.array([e.type_ids for e in encs], dtype=np.int64),
        }
        names = {i.name for i in self._session.get_inputs()}
        logits = self._session.run(None, {k: v for k, v in feeds.items() if k in names})[0]
        neutral = self._labels.get("neutral")
        out: list[NliScore] = []
        for row in logits.tolist():
            probs = _softmax([float(x) for x in row])
            out.append(
                NliScore(
                    entailment=probs[self._labels["entailment"]],
                    contradiction=probs[self._labels["contradiction"]],
                    neutral=probs[neutral] if neutral is not None else 0.0,
                )
            )
        return out


def pinned_judge(cache_dir: Path, expected_sha256: str | None, floors: Path = FLOORS) -> NliJudge:
    """The production V6 judge. Never raises: a missing model, hash or `[nli]` table yields a fail-closed judge."""
    try:
        config = load_config(floors)
        model = NliModel(cache_dir, config, expected_sha256=expected_sha256)
        model.load()
    except NliUnavailableError as exc:
        log.warning("V6 fails closed: %s", exc)
        return NliJudge(None, None, str(exc))
    return NliJudge(model, config)
