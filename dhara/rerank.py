"""Second-stage rerankers, each one an ablation row.

- cross_encoder: a cross-encoder reads query and passage together; off-the-shelf or our
  fine-tuned or distilled model (train_reranker.py)
- blended: the cross-encoder's order fused by rank with the retrievers' order, as served
- llm: gpt-6-luna orders the top-N in one call, the baseline the small model has to beat on
  quality per rupee and per millisecond
"""

from dataclasses import replace
from typing import Any

import numpy as np

from dhara import llm
from dhara.retrieve import MODEL_LOCK, Hit, Index, Query

_cross: dict[str, Any] = {}
_scored: dict[tuple[str, str, int], float] = {}


def texts(ix: Index, hits: list[Hit]) -> list[str]:
    ids = [ix.ids[h.ord] for h in hits]
    rows = dict(ix.con.execute(f"SELECT id, text FROM units WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall())
    return [rows[i] for i in ids]


def _reorder(hits: list[Hit], top: int, scores: list[float]) -> list[Hit]:
    head = [h for _, h in sorted(zip(scores, hits[:top], strict=True), key=lambda x: -x[0])]
    for h, s in zip(head, sorted(scores, reverse=True), strict=True):
        h.score = float(s)
    return head + hits[top:]


def clear_cache() -> None:
    """Forget scores and loaded models, so the next row pays for its own and a GPU holds one model at a time."""
    _scored.clear()
    _cross.clear()
    import torch

    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def cross_encoder(ix: Index, q: Query, hits: list[Hit], model_name: str, top: int = 50) -> list[Hit]:
    from sentence_transformers import CrossEncoder

    from dhara.index import _device

    with MODEL_LOCK:
        if model_name not in _cross:
            _cross[model_name] = CrossEncoder(model_name, max_length=512, device=_device())
        model = _cross[model_name]
    # a (question, passage) pair is scored once: ablation rows and repeat questions share most pairs
    if len(_scored) > 500_000:
        _scored.clear()
    keys = [(model_name, q.text, h.ord) for h in hits[:top]]
    # read into a local dict: another thread may clear the shared one before this call is done
    scores = {k: _scored[k] for k in keys if k in _scored}
    todo = [(k, h) for k, h in zip(keys, hits, strict=False) if k not in scores]
    if todo:
        cand = texts(ix, [h for _, h in todo])
        with MODEL_LOCK:
            out = model.predict([(q.text, t) for t in cand], batch_size=16, show_progress_bar=False)
        new = dict(zip([k for k, _ in todo], np.asarray(out, dtype=float).tolist(), strict=True))
        scores |= new
        _scored.update(new)
    return _reorder(hits, len(keys), [scores[k] for k in keys])


def blended(ix: Index, q: Query, hits: list[Hit], model_name: str, top: int = 50, k: int = 60) -> list[Hit]:
    """Reciprocal rank fusion of the retrievers' order and the cross-encoder's, over the top `top`.
    A passage that keyword, citation, dense and sparse search all rank highly keeps that weight
    even when the cross-encoder prefers a later judgment that quotes it. k=60 is the usual RRF
    constant, the same one the first stage uses."""
    before = {h.ord: i for i, h in enumerate(hits[:top])}
    read = cross_encoder(ix, q, [replace(h) for h in hits], model_name, top)
    score = {h.ord: 1 / (k + before[h.ord] + 1) + 1 / (k + i + 1) for i, h in enumerate(read[:top])}
    head = sorted((replace(h, score=score[h.ord]) for h in read[:top]), key=lambda h: -h.score)
    return head + read[top:]


LLM_SYS = (
    "You rank search results for an Indian criminal-law research tool. Old and new codes map to each other "
    "(IPC→BNS, CrPC→BNSS, Evidence Act→BSA), so a passage citing the old number of the provision in the query "
    "can be exactly right. Return the passage numbers from most to least useful for answering the query."
)
LLM_SCHEMA = {
    "type": "object",
    "properties": {"order": {"type": "array", "items": {"type": "integer"}}},
    "required": ["order"],
    "additionalProperties": False,
}


def llm_rerank(ix: Index, q: Query, hits: list[Hit], top: int = 20) -> list[Hit]:
    cand = texts(ix, hits[:top])
    listing = "\n\n".join(f"[{i}] {' '.join(t.split()[:120])}" for i, t in enumerate(cand))
    order = llm.json_call(
        LLM_SYS, f"Query: {q.text}\n\nPassages:\n{listing}", LLM_SCHEMA, "rerank:llm", max_tokens=600
    ).get("order", [])
    order = [i for i in dict.fromkeys(order) if 0 <= i < len(cand)]
    order += [i for i in range(len(cand)) if i not in order]
    scores = [0.0] * len(cand)
    for rank, i in enumerate(order):
        scores[i] = float(len(order) - rank)
    return _reorder(hits, len(cand), scores)
