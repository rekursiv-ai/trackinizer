"""Tests for the priml Qwen3 embedder: what it hands priml, and what it loads."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import Mock, call

import asyncio

from priml.model.transformer.qwen3 import Qwen3

import torch

from trackinizer.addons.embedding import qwen3_priml
from trackinizer.addons.embedding.qwen3_0p6b import (
    MAX_TOKENS,
    QUERY_INSTRUCT,
    QWEN_MODEL_ID,
    Qwen06BEmbedder,
)
from trackinizer.addons.embedding.qwen3_priml import PrimlQwen3Embedder


if TYPE_CHECKING:
    import pytest


def test_the_embedder_shares_the_shipped_model_s_identity() -> None:
    """Its rows carry the shipped embedder's settings key, from its weights."""
    priml = PrimlQwen3Embedder.Config().make()
    assert (priml.name, priml.dim) == (Qwen06BEmbedder.name, Qwen06BEmbedder.dim)
    assert PrimlQwen3Embedder.Config().model == QWEN_MODEL_ID


def test_it_runs_where_the_shipped_embedder_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the server's CPU, on the host's worker count unless told otherwise."""
    monkeypatch.setenv("WORKERS_DEFAULT", "7")
    config = PrimlQwen3Embedder.Config()
    assert config.device == Qwen06BEmbedder.Config().device == "cpu"
    assert PrimlQwen3Embedder(config)._threads == 7
    config.threads = 3
    assert PrimlQwen3Embedder(config)._threads == 3


def test_documents_embed_bare_and_queries_with_the_instruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loaded once for both calls; each call's token rows go to priml in order."""
    model = object()
    load = Mock(return_value=(_codes, model))
    embed = Mock(side_effect=[torch.tensor([[2.0, 0.5], [3.0, 0.5]]), torch.ones(1, 2)])
    monkeypatch.setattr(qwen3_priml, "_load", load)
    monkeypatch.setattr(qwen3_priml, "embed_packed", embed)
    config = PrimlQwen3Embedder.Config()
    config.tokens_per_forward = 7
    priml = config.make()

    documents = asyncio.run(priml.embed_batch(["ab", "cde"]))
    query = asyncio.run(priml.embed_query("ab"))

    load.assert_called_once_with(QWEN_MODEL_ID, "cpu", threads=priml._threads)
    wrapped = f"Instruct: {QUERY_INSTRUCT}\nQuery:ab"
    assert embed.call_args_list == [
        call(model, [[97, 98], [99, 100, 101]], tokens_per_forward=7, dim=priml.dim),
        call(model, [_codes(wrapped)], tokens_per_forward=7, dim=priml.dim),
    ]
    assert (documents, query) == ([[2.0, 0.5], [3.0, 0.5]], [1.0, 1.0])
    assert asyncio.run(priml.embed_batch([])) == []


def test_loading_reads_the_shipped_model_s_tokenizer_and_bfloat16_weights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Texts truncate at the shipped embedder's limit; weights load on the device."""
    tokenizer = Mock(return_value={"input_ids": [5, 6]})
    from_pretrained = Mock(return_value=tokenizer)
    monkeypatch.setattr(
        qwen3_priml,
        "AutoTokenizer",
        Mock(from_pretrained=from_pretrained),
    )
    evaluated = Mock()
    model = Mock(eval=Mock(return_value=evaluated))
    load = Mock(return_value=model)
    monkeypatch.setattr(Qwen3, "load", load)
    set_threads = Mock()
    monkeypatch.setattr(torch, "set_num_threads", set_threads)
    tokenize, loaded = qwen3_priml._load("some/model", "cuda:1", threads=5)
    set_threads.assert_called_once_with(5)
    assert loaded is evaluated
    assert tokenize("hello") == [5, 6]
    from_pretrained.assert_called_once_with("some/model")
    tokenizer.assert_called_once_with("hello", truncation=True, max_length=MAX_TOKENS)
    load.assert_called_once_with("some/model", device="cuda:1", dtype=torch.bfloat16)


def _codes(text: str) -> list[int]:
    """Stand in for the tokenizer: one token per character, its code point."""
    return [ord(character) for character in text]


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
