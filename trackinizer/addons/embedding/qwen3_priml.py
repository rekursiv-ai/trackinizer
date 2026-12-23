"""Qwen3-Embedding-0.6B on priml: the embedding add-on's default model.

It tokenizes as the shipped Hugging Face embedder does and embeds the token rows
with :func:`priml.inference.embed.embed_packed`. It shares that embedder's
name, width, document/query recipe and truncation, so its rows carry the same
settings key and answer the same queries. Like the shipped model, it needs the
``embedding`` extra and imports nothing heavy until its first embed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import asyncio

from configgle import Fig

from trackinizer.addons.embedding.qwen3_0p6b import (
    MAX_TOKENS,
    QUERY_INSTRUCT,
    Qwen06BEmbedder,
)
from trackinizer.lib.worker_count import default_workers


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from priml.inference.embed import embed_packed
    from priml.model.transformer.qwen3 import Qwen3
    from transformers import AutoTokenizer

    import torch
else:
    from wrapt import lazy_import

    torch = lazy_import("torch")
    AutoTokenizer = lazy_import("transformers", "AutoTokenizer")
    embed_packed = lazy_import("priml.inference.embed", "embed_packed")
    Qwen3 = lazy_import("priml.model.transformer.qwen3", "Qwen3")


__all__ = ["PrimlQwen3Embedder"]


class PrimlQwen3Embedder:
    """Trackinizer's ``Embedder``: Qwen3-Embedding-0.6B on priml, unit vectors."""

    class Config(Fig["PrimlQwen3Embedder"]):
        model: str = "Qwen/Qwen3-Embedding-0.6B"
        """Hub repo id or local checkpoint directory; the shipped embedder's model."""

        device: str = "cpu"
        """Torch device: ``"cpu"`` in the server; ``"cuda:0"`` for the re-embed."""

        threads: int = 0
        """Torch CPU threads; 0 is the host's ``default_workers()``."""

        tokens_per_forward: int = 2_048
        """Most tokens one forward packs; a longer text rides alone."""

    name = Qwen06BEmbedder.name
    dim = Qwen06BEmbedder.dim

    def __init__(self, config: Config) -> None:
        self._config = config
        self._threads = config.threads or default_workers()
        self._loaded: tuple[Callable[[str], list[int]], Qwen3] | None = None
        self._load_lock = asyncio.Lock()

    async def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed ``texts`` as documents, bare, as the shipped embedder does."""
        if not texts:
            return []
        prefixed = [Qwen06BEmbedder.doc_prefix + text for text in texts]
        return await self._embed(prefixed)

    async def embed_query(self, text: str) -> list[float]:
        """Embed a search query wrapped in the card's retrieval instruction."""
        (vector,) = await self._embed([f"Instruct: {QUERY_INSTRUCT}\nQuery:{text}"])
        return vector

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        """Load once, then embed ``texts`` off the event loop."""
        async with self._load_lock:
            if self._loaded is None:
                self._loaded = await asyncio.to_thread(
                    _load,
                    self._config.model,
                    self._config.device,
                    threads=self._threads,
                )
        tokenize, model = self._loaded
        vectors = await asyncio.to_thread(
            embed_packed,
            model,
            [tokenize(text) for text in texts],
            tokens_per_forward=self._config.tokens_per_forward,
            dim=self.dim,
        )
        return [cast("list[float]", row) for row in vectors.tolist()]


def _load(
    model: str,
    device: str,
    *,
    threads: int,
) -> tuple[Callable[[str], list[int]], Qwen3]:
    """Read the tokenizer and the bfloat16 weights, torch on ``threads`` threads."""
    torch.set_num_threads(threads)
    tokenizer = AutoTokenizer.from_pretrained(model)

    def tokenize(text: str) -> list[int]:
        ids = tokenizer(text, truncation=True, max_length=MAX_TOKENS)["input_ids"]
        return cast("list[int]", cast(object, ids))

    loaded = Qwen3.load(model, device=device, dtype=torch.bfloat16)
    return tokenize, loaded.eval()
