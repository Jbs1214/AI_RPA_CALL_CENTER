"""POST /api/rag/analyze 시험. 검색기를 메모리 검색기로 바꿔 끼워 DB 없이 돈다.
마지막 시험만 실제 DB(용어 적재됨)가 있을 때 돈다."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import logging
from contextlib import contextmanager

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app
from app.rag import llm as llm_mod
from app.rag.retriever import MemoryRetriever
from app.routers import rag as rag_router

SEED = pathlib.Path(__file__).resolve().parent.parent / "rag" / "glossary_seed.csv"
client = TestClient(app)
URL = "/api/rag/analyze"
TEXT = "[고객] 결제선을 바꾸고 싶어요. 연락처는 010-1234-5678 입니다. [상담원] 세금 게산서 메뉴에서 바꾸시면 됩니다."


@contextmanager
def _mem():
    yield MemoryRetriever.from_csv(SEED, threshold=0.5, top_k=10)


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(config, "RAG_ENABLED", True)
    monkeypatch.setattr(config, "RAG_AI_ENABLED", False)
    monkeypatch.setattr(config, "API_KEY", "")
    app.dependency_overrides[rag_router.get_retriever_factory] = lambda: _mem
    yield
    app.dependency_overrides.pop(rag_router.get_retriever_factory, None)


def test_rule_mode_shape_and_masking(caplog):
    caplog.set_level(logging.INFO)
    r = client.post(URL, json={"transcript": TEXT})
    assert r.status_code == 200
    b = r.json()
    assert set(b) == {"mode", "corrected_transcript", "corrections", "retrieved", "analysis"}
    assert b["mode"] == "rule" and b["analysis"] is None
    assert "결재선을" in b["corrected_transcript"] and "010-****-5678" in b["corrected_transcript"]
    assert "1234" not in r.text                                       # 응답에 전화번호 원문이 없다
    assert b["corrections"] == [{"from": "결제선", "to": "결재선", "term_id": b["corrections"][0]["term_id"],
                                 "pos": 5, "method": "rule"}]
    kinds = {(x["term"], x["match_type"]) for x in b["retrieved"]}
    assert ("결재선", "exact") in kinds and ("세금계산서", "fuzzy") in kinds
    assert set(b["retrieved"][0]) == {"term_id", "term", "matched_text", "match_type", "score", "kind"}
    logs = "\n".join(m.getMessage() for m in caplog.records)
    assert "1234" not in logs and "결제선" not in logs                  # 로그에 대화 내용이 없다


def test_llm_mode(monkeypatch):
    monkeypatch.setattr(config, "RAG_AI_ENABLED", True)
    monkeypatch.setattr(config, "RAG_AI_API_KEY", "test-key")
    sent = []

    def fake(system, user):
        sent.append(user)
        if "corrections" in system:
            return {"corrections": [{"id": 1, "heard": "세금계산서", "to": "세금계산서"}]}
        return {"category": "질의", "customer_question": "결재선 변경 방법 문의", "action_taken": "메뉴 안내",
                "follow_up_needed": False}
    monkeypatch.setattr(llm_mod, "chat_json", fake)
    b = client.post(URL, json={"transcript": TEXT}).json()
    assert b["mode"] == "llm" and b["analysis"]["category"] == "질의"
    assert [c["method"] for c in b["corrections"]] == ["rule", "llm"]
    assert "세금계산서 메뉴" in b["corrected_transcript"]
    assert all("1234" not in u for u in sent)                         # LLM 에는 마스킹된 글만 간다


def test_llm_failure_falls_back(monkeypatch):
    monkeypatch.setattr(config, "RAG_AI_ENABLED", True)
    monkeypatch.setattr(config, "RAG_AI_API_KEY", "test-key")

    def boom(system, user):
        raise llm_mod.LlmUnavailable("timeout")
    monkeypatch.setattr(llm_mod, "chat_json", boom)
    r = client.post(URL, json={"transcript": TEXT})
    assert r.status_code == 200 and r.json()["mode"] == "rule" and r.json()["analysis"] is None
    assert [c["method"] for c in r.json()["corrections"]] == ["rule"]


def test_use_llm_false(monkeypatch):
    monkeypatch.setattr(config, "RAG_AI_ENABLED", True)
    monkeypatch.setattr(config, "RAG_AI_API_KEY", "test-key")
    monkeypatch.setattr(llm_mod, "chat_json", lambda s, u: pytest.fail("LLM 을 부르면 안 된다"))
    assert client.post(URL, json={"transcript": TEXT, "use_llm": False}).json()["mode"] == "rule"


def test_validation_errors(monkeypatch):
    r = client.post(URL, json={"transcript": "   "})
    assert r.status_code == 422 and r.json()["error"] == "VALIDATION_ERROR" and "비어" in r.json()["message"]
    monkeypatch.setattr(config, "RAG_MAX_TRANSCRIPT_CHARS", 10)
    r = client.post(URL, json={"transcript": "가" * 11})
    assert r.status_code == 422 and "10자 이하" in r.json()["message"]
    r = client.post(URL, json={})
    assert r.status_code == 422 and r.json() == {"error": "VALIDATION_ERROR", "message": "필수값이 없습니다: transcript"}


def test_disabled(monkeypatch):
    monkeypatch.setattr(config, "RAG_ENABLED", False)
    r = client.post(URL, json={"transcript": TEXT})
    assert r.status_code == 503 and r.json()["error"] == "RAG_DISABLED"


def test_api_key(monkeypatch):
    monkeypatch.setattr(config, "API_KEY", "secret-for-test")
    assert client.post(URL, json={"transcript": TEXT}).status_code == 401
    r = client.post(URL, json={"transcript": TEXT}, headers={"X-API-Key": "wrong"})
    assert r.status_code == 401 and r.json()["error"] == "INVALID_API_KEY"
    assert client.post(URL, json={"transcript": TEXT}, headers={"X-API-Key": "secret-for-test"}).status_code == 200


def test_glossary_not_ready():
    class Broken:
        top_k = 10

        def search(self, text, semantic=None):
            raise psycopg.errors.UndefinedTable("glossary_surfaces")

    @contextmanager
    def broken():
        yield Broken()
    app.dependency_overrides[rag_router.get_retriever_factory] = lambda: broken
    r = client.post(URL, json={"transcript": TEXT})
    assert r.status_code == 503 and r.json()["error"] == "GLOSSARY_NOT_READY"


def _db_ready():
    try:
        from app.db import connect
        with connect() as c:
            return c.execute("SELECT COUNT(*) AS n FROM glossary_surfaces").fetchone()["n"] > 0
    except Exception:
        return False


@pytest.mark.skipif(not _db_ready(), reason="DB 또는 적재된 용어사전 없음")
def test_real_db_no_writes():
    from app.db import connect
    app.dependency_overrides.pop(rag_router.get_retriever_factory, None)
    with connect() as c:
        before = c.execute("SELECT COUNT(*) AS n, MAX(updated_at) AS u FROM calls").fetchone()
    b = client.post(URL, json={"transcript": TEXT}).json()
    assert b["corrections"][0]["to"] == "결재선"
    with connect() as c:
        assert c.execute("SELECT COUNT(*) AS n, MAX(updated_at) AS u FROM calls").fetchone() == before


def test_semantic_in_response(monkeypatch, caplog):
    from app.rag import embedder as embed_mod
    from app.rag.embedder import FakeEmbedder, doc_text
    from app.rag.glossary import load_csv
    terms = load_csv(SEED)
    refund = next(t for t in terms if t.term == "환불")
    chunk = "이미 낸 돈 다시 받을 수 있나요"
    fake = FakeEmbedder(dim=4, overrides={doc_text(refund.term, refund.definition, refund.aliases, refund.example): [1, 0, 0, 0],
                                          chunk: [0.95, 0.05, 0, 0], "결제선도 바꿔요": [0, 0, 0, 1]})
    fake.overrides.update({doc_text(t.term, t.definition, t.aliases, t.example): [0, 0, 1, 0]
                           for t in terms if t.term != "환불"})
    monkeypatch.setattr(embed_mod, "get_embedder", lambda: fake)

    @contextmanager
    def mem_sem():
        yield MemoryRetriever(terms, embedder=fake, threshold=0.5, top_k=10, min_sim=0.65, embed_top_k=5)
    app.dependency_overrides[rag_router.get_retriever_factory] = lambda: mem_sem
    caplog.set_level(logging.INFO)
    b = client.post(URL, json={"transcript": f"[고객] {chunk} [상담원] 010-1234-5678 로 안내드릴게요 [고객] 결제선도 바꿔요"}).json()
    sem = [x for x in b["retrieved"] if x["match_type"] == "semantic"]
    assert [(x["term"], x["kind"]) for x in sem] == [("환불", "definition")]
    assert all(c["term_id"] != sem[0]["term_id"] for c in b["corrections"])   # 의미 검색은 교정하지 않는다
    assert "1234" not in str(b)
    assert any("의미검색=ok(1)" in r.getMessage() for r in caplog.records)


def test_semantic_failure_still_ok(monkeypatch):
    from app.rag import embedder as embed_mod
    from app.rag.embedder import EmbedUnavailable, FakeEmbedder
    monkeypatch.setattr(embed_mod, "get_embedder", lambda: FakeEmbedder(dim=4, fail=EmbedUnavailable("http", 429)))
    r = client.post(URL, json={"transcript": TEXT})
    assert r.status_code == 200 and r.json()["corrections"]                       # 임베딩이 실패해도 어휘 결과는 나온다
    assert all(x["match_type"] != "semantic" for x in r.json()["retrieved"])
