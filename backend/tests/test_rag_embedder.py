"""임베더 시험(키·DB 없음). Gemini 호출은 urlopen 을 가짜로 바꿔 요청 모양과 오류 처리만 본다."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import io
import json
import urllib.error
import urllib.request

import pytest

from app.rag import embedder as E


def test_query_chunks_customer_turns_only():
    t = "[상담원] 안녕하세요 무엇을 도와드릴까요 [고객] 낸 돈을 돌려받고 싶어요 [상담원] 네 확인할게요 [고객] 네 [고객] 언제 들어오나요?"
    ch = E.query_chunks(t, max_chunks=10)
    assert [c[2] for c in ch] == ["낸 돈을 돌려받고 싶어요", "언제 들어오나요?"]   # 상담원 발화, 너무 짧은 '네'는 뺀다
    for a, b, s in ch:
        assert t[a:b] == s                                                # 위치가 원문과 맞다


def test_query_chunks_sentences_and_limit():
    t = "결재 순서를 바꾸고 싶어요. 교육 기간도 늘려 주세요! 그리고 한 가지 더 있어요"
    assert len(E.query_chunks(t, max_chunks=10)) == 3
    assert len(E.query_chunks(t, max_chunks=2)) == 2
    assert E.query_chunks("네. 예.", max_chunks=5) == []


def test_doc_text_and_hash():
    d = E.doc_text("환불", "이미 낸 돈을 돌려받는 일", ["환불 요청"], "환불해 주세요")
    assert d == "환불: 이미 낸 돈을 돌려받는 일 (다른 이름: 환불 요청) 예: 환불해 주세요"
    assert E.content_hash("m", 768, d) != E.content_hash("m2", 768, d)   # 모델이 바뀌면 다시 임베딩
    assert E.content_hash("m", 768, d) == E.content_hash("m", 768, d)


def test_fake_embedder_deterministic_and_overrides():
    f = E.FakeEmbedder(dim=16, overrides={"x": [1.0] * 16})
    a, b = f.embed_documents(["결재선 변경", "결재선 변경"])
    assert a == b and len(a) == 16
    assert f.embed_queries(["x"]) == [[1.0] * 16]
    assert f.calls == [("doc", 2), ("query", 1)]
    assert E.cosine([1, 0], [1, 0]) == 1.0 and E.cosine([1, 0], [0, 1]) == 0.0 and E.cosine([0, 0], [1, 0]) == 0.0


def test_get_embedder(monkeypatch):
    monkeypatch.setattr(E.config, "RAG_EMBED_ENABLED", False)
    assert E.get_embedder() is None
    monkeypatch.setattr(E.config, "RAG_EMBED_ENABLED", True)
    monkeypatch.setattr(E.config, "RAG_EMBED_API_KEY", "")
    assert E.get_embedder() is None                                       # 키가 없으면 쓰지 않는다
    monkeypatch.setattr(E.config, "RAG_EMBED_API_KEY", "k")
    assert isinstance(E.get_embedder(), E.GeminiEmbedder)


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_gemini_request_shape(monkeypatch):
    seen = {}

    def fake(req, timeout):
        seen["url"], seen["key"] = req.full_url, req.get_header("X-goog-api-key")
        seen["body"] = json.loads(req.data)
        n = len(seen["body"]["requests"])
        return _Resp(json.dumps({"embeddings": [{"values": [0.1] * 8} for _ in range(n)]}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    g = E.GeminiEmbedder("secret-key", model="gemini-embedding-001", dim=8, base_url="https://x/v1beta", timeout=3)
    assert g.embed_queries(["가", "나"]) == [[0.1] * 8, [0.1] * 8]
    assert seen["url"] == "https://x/v1beta/models/gemini-embedding-001:batchEmbedContents"
    assert seen["key"] == "secret-key"                                    # 키는 주소가 아니라 헤더로 보낸다
    r0 = seen["body"]["requests"][0]
    assert r0["taskType"] == "RETRIEVAL_QUERY" and r0["outputDimensionality"] == 8
    assert r0["content"]["parts"][0]["text"] == "가"
    g.embed_documents(["다"])
    assert seen["body"]["requests"][0]["taskType"] == "RETRIEVAL_DOCUMENT"


def test_gemini_batches_over_100(monkeypatch):
    sizes = []

    def fake(req, timeout):
        n = len(json.loads(req.data)["requests"])
        sizes.append(n)
        return _Resp(json.dumps({"embeddings": [{"values": [0.0] * 4} for _ in range(n)]}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert len(E.GeminiEmbedder("k", dim=4).embed_documents(["a"] * 230)) == 230
    assert sizes == [100, 100, 30]


def test_gemini_errors(monkeypatch, caplog):
    def http429(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 429, "x", {"retry-after": "5"}, io.BytesIO(b"{}"))
    monkeypatch.setattr(urllib.request, "urlopen", http429)
    with pytest.raises(E.EmbedUnavailable) as e:
        E.GeminiEmbedder("secret-key", dim=4).embed_queries(["대화 원문"])
    assert (e.value.status, e.value.retry_after) == (429, 5.0)
    logs = " ".join(r.getMessage() for r in caplog.records)
    assert "429" in logs and "secret-key" not in logs and "대화 원문" not in logs

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout: _Resp(json.dumps({"embeddings": [{"values": [0.0] * 3}]}).encode()))
    with pytest.raises(E.EmbedUnavailable):                               # 차원이 다르면 거부
        E.GeminiEmbedder("k", dim=4).embed_queries(["a"])


# ---------- DB + pgvector(있을 때만, 되돌리므로 DB 에 남지 않는다) ----------
def _vdb():
    try:
        import psycopg
        from psycopg.rows import dict_row
        from app.config import DATABASE_URL
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=3)
        conn.execute("SELECT 1 FROM glossary_embeddings LIMIT 1")
        return conn
    except Exception:
        return None


@pytest.fixture
def vdb():
    conn = _vdb()
    if conn is None:
        pytest.skip("DB 또는 pgvector(glossary_embeddings) 없음")
    yield conn
    conn.rollback()
    conn.close()


def test_embed_terms_idempotent_and_dim_check(vdb):
    from app.rag.glossary import GlossaryError, load_csv
    from app.rag.ingest import embed_terms, ingest
    seed = pathlib.Path(__file__).resolve().parent.parent / "rag" / "glossary_seed.csv"
    terms = load_csv(seed)
    ingest(vdb, terms)
    vdb.execute("DELETE FROM glossary_embeddings")
    f = E.FakeEmbedder(dim=768)
    n1 = embed_terms(vdb, f, terms)
    assert n1["embedded"] == len(terms) and f.calls == [("doc", len(terms))]   # 한 번에 모아 부른다
    n2 = embed_terms(vdb, f, terms)
    assert n2["embedded"] == 0 and n2["kept"] == len(terms)                    # 내용이 같으면 다시 부르지 않는다
    terms[0].definition += " (수정)"
    assert embed_terms(vdb, f, terms)["embedded"] == 1                          # 바뀐 용어만
    ingest(vdb, terms[1:])                                                      # 첫 용어 사용 중지
    assert embed_terms(vdb, f, terms[1:])["removed"] == 1
    with pytest.raises(GlossaryError):
        embed_terms(vdb, E.FakeEmbedder(dim=64), terms)                         # 차원이 다르면 거부
