"""의미 검색(임베딩) 시험. 가짜 임베더로 DB·키 없이 돌고, DB(pgvector)가 있으면 DB 결과가 메모리와 같은지 본다."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import pytest

from app.rag import analyzer, corrector
from app.rag.embedder import EmbedUnavailable, FakeEmbedder, doc_text
from app.rag.glossary import parse_rows
from app.rag.retriever import MemoryRetriever, SemanticQuery, semantic_query

SEED = pathlib.Path(__file__).resolve().parent.parent / "rag" / "glossary_seed.csv"


def row(term, aliases="", mis="", definition=""):
    return {"term": term, "aliases": aliases, "misrecognitions": mis, "definition": definition,
            "related_categories": "", "example": "", "source": "assumed", "active": "true"}


TERMS = parse_rows([row("환불", definition="이미 낸 돈을 돌려받는 일"),
                    row("결재선", mis="결제선", definition="결재자 순서"),
                    row("수강 연장", definition="교육 기간을 늘리는 일")])
DOCS = {t.term: doc_text(t.term, t.definition, t.aliases, t.example) for t in TERMS}
# 뜻이 같은 글끼리 같은 방향 벡터가 되게 직접 정한다(가짜 임베더는 뜻을 모른다)
V = {"환불": [1, 0, 0, 0], "결재선": [0, 1, 0, 0], "수강 연장": [0, 0, 1, 0]}
Q = {"낸 돈을 돌려받고 싶어요": [0.9, 0.1, 0, 0.1],      # 환불과 가깝다
     "결제선도 바꿔 주세요": [0, 0.9, 0, 0.1],          # 결재선(어휘로 이미 걸림)과 가깝다
     "날씨가 좋네요 정말로": [0.2, 0.2, 0.2, 0.9]}        # 어디에도 가깝지 않다


def fake(**kw):
    return FakeEmbedder(dim=4, overrides={**{DOCS[k]: v for k, v in V.items()}, **Q}, **kw)


def search(text, emb=None, **kw):
    emb = emb or fake()
    r = MemoryRetriever(TERMS, embedder=emb, min_sim=kw.pop("min_sim", 0.65), embed_top_k=kw.pop("k", 5))
    return r.search(text, semantic_query(text, emb))


T = "[고객] 낸 돈을 돌려받고 싶어요 [상담원] 네 [고객] 결제선도 바꿔 주세요 [고객] 날씨가 좋네요 정말로"


def test_semantic_hit_and_order():
    r = search(T)
    assert r.semantic_status == "ok"
    assert [(h.term, h.match_type, h.kind) for h in r.semantic] == [("환불", "semantic", "definition")]
    assert r.semantic[0].matched_text == "낸 돈을 돌려받고 싶어요" and 0.65 <= r.semantic[0].score < 1
    assert [h.match_type for h in r.top(10)] == ["exact", "semantic"]          # 어휘 결과가 먼저
    assert r.terms[r.semantic[0].term_id]["definition"] == "이미 낸 돈을 돌려받는 일"


def test_lexical_terms_not_duplicated():
    assert "결재선" not in [h.term for h in search(T).semantic]               # 이미 정확 일치로 걸렸다


def test_threshold_and_top_k():
    assert search(T, min_sim=0.999).semantic == []
    many = FakeEmbedder(dim=4, overrides={**{DOCS[k]: v for k, v in V.items()},
                                          "모두 해당하는 말입니다": [1, 1, 1, 0]})
    assert len(search("모두 해당하는 말입니다", emb=many, min_sim=0.5, k=2).semantic) == 2


def test_corrections_ignore_semantic():
    with_sem = search(T)
    without = MemoryRetriever(TERMS).search(T)
    a = corrector.correct(T, with_sem, use_llm=False)
    b = corrector.correct(T, without, use_llm=False)
    assert a.text == b.text and [c.public() for c in a.corrections] == [c.public() for c in b.corrections]


def test_semantic_query_states():
    assert semantic_query(T, None) is None                                      # 꺼짐
    sq = semantic_query(T, FakeEmbedder(dim=4, fail=EmbedUnavailable("http", 429)))
    assert sq.vectors is None and len(sq.chunks) == 3
    r = MemoryRetriever(TERMS).search(T, sq)
    assert r.semantic_status == "failed" and r.semantic == [] and r.exact      # 실패해도 어휘 검색은 그대로
    assert semantic_query("네", fake()).chunks == []
    assert MemoryRetriever(TERMS).search(T).semantic_status == "off"


def test_doc_embeddings_built_once():
    emb = fake()
    r = MemoryRetriever(TERMS, embedder=emb)
    r.search(T, semantic_query(T, emb))
    r.search(T, semantic_query(T, emb))
    assert [c for c in emb.calls if c[0] == "doc"] == [("doc", 3)]


def test_analyzer_gets_semantic_definition():
    r = search(T)
    user = analyzer.build_user(T, r)
    assert "- 환불: 이미 낸 돈을 돌려받는 일" in user


# ---------- DB + pgvector(있을 때만, 되돌리므로 남지 않는다) ----------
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


def test_pg_semantic_matches_memory(vdb):
    from app.rag.glossary import load_csv
    from app.rag.ingest import embed_terms, ingest
    from app.rag.retriever import PgTrgmRetriever
    terms = load_csv(SEED)
    ingest(vdb, terms)
    vdb.execute("DELETE FROM glossary_embeddings")
    emb = FakeEmbedder(dim=768)
    embed_terms(vdb, emb, terms)
    text = "[고객] 세금 관련 증빙 문서 발행이 늦어요 [고객] 교육 자료를 메일로 받고 싶어요"
    sq = semantic_query(text, emb)
    p = PgTrgmRetriever(vdb, embed_model="fake", min_sim=0.2, embed_top_k=5).search(text, sq)
    m = MemoryRetriever(load_csv(SEED), embedder=emb, min_sim=0.2, embed_top_k=5).search(text, sq)
    assert p.semantic_status == m.semantic_status == "ok" and p.semantic
    assert [(h.term, round(h.score, 4)) for h in p.semantic] == [(h.term, round(h.score, 4)) for h in m.semantic]


def test_pg_semantic_not_ready_keeps_lexical(vdb):
    from app.rag.retriever import PgTrgmRetriever
    vdb.execute("ALTER TABLE glossary_embeddings RENAME TO glossary_embeddings_tmp")   # 시험 뒤 되돌린다
    text = "[고객] 결제선을 바꾸고 싶어요"
    r = PgTrgmRetriever(vdb).search(text, SemanticQuery(chunks=[(5, 16, "결제선을 바꾸고 싶어요")],
                                                        vectors=[[0.0] * 768]))
    assert r.semantic_status == "not_ready" and r.exact and r.terms               # 같은 연결로 어휘 결과는 나온다
