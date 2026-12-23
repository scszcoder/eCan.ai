"""The plain-text fallback must find LightRAG's own chunker."""

import pytest

pytest.importorskip("lightrag.chunker")


class _CharTokenizer:
    def encode(self, text):
        return [ord(c) for c in text]

    def decode(self, tokens):
        return "".join(map(chr, tokens))


def test_plain_text_falls_back_to_lightrags_token_chunker() -> None:
    from knowledge.advanced_chunker import universal_chunking_func

    chunks = universal_chunking_func(
        _CharTokenizer(), "这是一段没有表格的普通文本。" * 20, chunk_overlap_token_size=10, chunk_token_size=100
    )

    assert len(chunks) > 1
    assert chunks[0]["content"].startswith("这是一段")
