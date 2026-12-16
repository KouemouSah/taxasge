"""reindex_legislacion_pdfs: every chunk of every PDF page is embedded, and chunks
left by another embedding model are re-embedded (single vector space)."""
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import get_settings
from app.modules.service_requests.api import cron_routes


class _Page:
    def __init__(self, text: str):
        self._text = text

    def extract_text(self) -> str:
        return self._text


class _Pdf:
    def __init__(self, pages):
        self.pages = pages

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _run(tmp_path, page_texts, indexed_rows):
    """Run the cron on one fake PDF; return (result, embed_mock, db)."""
    (tmp_path / "ley_test.pdf").write_bytes(b"%PDF-fake")
    fake_pdfplumber = types.SimpleNamespace(open=lambda _p: _Pdf([_Page(t) for t in page_texts]))
    embed = AsyncMock(return_value=[0.1] * 768)
    fake_service = types.SimpleNamespace(enabled=True, generate_embedding=embed)
    db = MagicMock()
    db.fetch = AsyncMock(return_value=indexed_rows)
    db.execute = AsyncMock()
    import os

    with patch.dict(sys.modules, {"pdfplumber": fake_pdfplumber}), \
         patch("app.modules.chatbot.services.embedding_service.embedding_service", fake_service), \
         patch.object(os.path, "isdir", lambda p: True), \
         patch("glob.glob", lambda pattern: [str(tmp_path / "ley_test.pdf")] if pattern.endswith(".pdf") else []):
        import asyncio
        result = asyncio.run(cron_routes.reindex_legislacion_pdfs(force=False, doc="", db=db, _auth=True))
    return result, embed, db


def test_every_chunk_of_a_page_is_embedded(tmp_path):
    s = get_settings()
    step = max(1, s.PDF_CHUNK_SIZE - s.PDF_CHUNK_OVERLAP)
    page = ("Artículo primero de la ley fiscal. " * 400)[: step * 3 + 100]
    expected = len([i for i in range(0, len(page), step) if len(page[i:i + s.PDF_CHUNK_SIZE].strip()) >= 50])
    assert expected >= 3  # guard: the fixture really spans several chunks

    result, embed, db = _run(tmp_path, [page], indexed_rows=[])

    assert embed.await_count == expected, result
    assert result["inserted"] == expected
    chunk_ids = {call.args[3] for call in db.execute.await_args_list}
    assert len(chunk_ids) == expected


def test_chunks_from_another_model_are_reembedded(tmp_path):
    s = get_settings()
    page = "Disposición adicional única del reglamento. " * 3
    # DB filters on embedding_model = current model; a chunk embedded with the old
    # model is therefore NOT returned and must be embedded again.
    result, embed, db = _run(tmp_path, [page], indexed_rows=[])
    sql, *params = db.fetch.await_args_list[0].args
    assert "embedding_model = $2" in sql
    assert params == ["ley_test", s.GEMINI_EMBEDDING_MODEL]
    assert embed.await_count == 1
    assert result["skipped"] == 0


def test_chunk_already_embedded_with_current_model_is_skipped(tmp_path):
    page = "Disposición adicional única del reglamento. " * 3
    result, embed, _db = _run(tmp_path, [page], indexed_rows=[{"chunk_id": "ley_test_p1_c0"}])
    assert embed.await_count == 0
    assert result["skipped"] == 1


@pytest.mark.parametrize("path", [
    "app/modules/homepage/api/homepage_routes.py",
    "app/modules/service_requests/api/cron_routes.py",
    "scripts/populate_embeddings.py",
])
def test_no_stale_embedding_model_hardcoded(path):
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / path).read_text(encoding="utf-8")
    code = [ln for ln in src.splitlines() if not ln.strip().startswith(("#", "Called after"))]
    assert not any('"text-embedding-004"' in ln for ln in code), path
