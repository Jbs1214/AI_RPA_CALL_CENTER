"""챗봇 과거 통화 검색 RAG 시험. 순수 함수는 DB 없이, 색인·검색은 pgvector DB 가 있을 때만(되돌려서 남지 않는다),
챗봇 연결은 DB 가 있을 때만(call_search 를 바꿔 끼워 경로만 본다)."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import hashlib
import uuid

import pytest

from app.rag import call_search
from app.rag import llm as llm_mod
from app.rag.embedder import EmbedUnavailable, FakeEmbedder


# ---------- 순수 함수 ----------
def test_call_doc_uses_summary_fields_and_masks():
    d = call_search.call_doc("질의", "결재선 변경 방법 문의 010-1234-5678", "설정 메뉴 안내")
    assert d.startswith("유형: 질의 / 고객 문의: 결재선 변경 방법 문의") and "조치: 설정 메뉴 안내" in d
    assert "1234-5678" not in d
    assert call_search.call_doc(None, "문의만", None) == "고객 문의: 문의만"


@pytest.mark.parametrize("q,yes", [
    ("세금계산서 수정 문의는 어떻게 처리했어?", True),
    ("배송 지연 불만에 어떤 조치를 했어", True),
    ("비슷한 문의 있었어?", True),
    ("환불 대응 사례 알려줘", True),
    ("불만 몇 건이야?", False),
    ("김민수 담당 통화", False),
])
def test_is_how_question(q, yes):
    assert call_search.is_how_question(q) is yes


def test_check_answer():
    ok = call_search.check_answer({"answer": "설정 메뉴로 안내했습니다(CALL-20261120-001).",
                                   "call_ids": ["CALL-20261120-001", "CALL-20990101-001", 3, "CALL-20261120-001"]},
                                  ["CALL-20261120-001", "CALL-20261121-001"])
    assert ok == ("설정 메뉴로 안내했습니다(CALL-20261120-001).", ["CALL-20261120-001"])   # 목록 밖·중복·형식 오류는 뺀다
    made_up = {"answer": "CALL-20990101-009 에서 환불했습니다.", "call_ids": []}
    assert call_search.check_answer(made_up, ["CALL-20261120-001"]) is None              # 지어낸 번호 -> 답을 버린다
    phone = call_search.check_answer({"answer": "010-1234-5678 로 연락했습니다.", "call_ids": []}, [])
    assert phone and "1234-5678" not in phone[0]
    long = call_search.check_answer({"answer": "가" * 900, "call_ids": []}, [])
    assert len(long[0]) == call_search.ANSWER_MAX_CHARS + 1 and long[0].endswith("…")
    for bad in (None, [], {"answer": ""}, {"answer": "x", "call_ids": "CALL-20261120-001"}, {"call_ids": []}):
        assert call_search.check_answer(bad, []) is None


def test_search_memory_orders_and_cuts():
    docs = [("A", [1.0, 0.0]), ("B", [0.8, 0.6]), ("C", [0.0, 1.0])]
    hits = call_search.search_memory([1.0, 0.0], docs, k=2, min_sim=0.5)
    assert [(h.call_id, round(h.score, 2)) for h in hits] == [("A", 1.0), ("B", 0.8)]
    assert [h.call_id for h in call_search.search_memory([1.0, 0.0], docs, k=5, min_sim=0.9)] == ["A"]


def test_build_user_sends_summary_only():
    from datetime import datetime
    rows = [{"call_id": "CALL-20261120-001", "called_at": datetime(2026, 11, 20, 9, 12), "category": "질의",
             "customer_question": "결재선 변경 문의", "action_taken": "설정 메뉴 안내",
             "customer_company": "(주)한국상사", "customer_phone": "010-****-1234", "agent_name": "김민수"}]
    u = call_search.build_user("결재선은 어떻게 바꿔? 010-9999-8888", rows, [("결재선", "승인 순서")])
    assert "CALL-20261120-001 (2026-11-20, 질의) 고객 문의: 결재선 변경 문의 / 조치: 설정 메뉴 안내" in u
    assert "한국상사" not in u and "김민수" not in u and "9999-8888" not in u and "- 결재선: 승인 순서" in u


# ---------- pgvector DB(있을 때만, 되돌린다) ----------
def _vdb():
    try:
        import psycopg
        from psycopg.rows import dict_row
        from app.config import DATABASE_URL
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=3,
                               options="-c timezone=Asia/Seoul")
        conn.execute("SELECT 1 FROM call_embeddings LIMIT 1")
        return conn
    except Exception:
        return None


@pytest.fixture
def vdb():
    conn = _vdb()
    if conn is None:
        pytest.skip("DB 또는 call_embeddings(rag/schema_rag_calls.sql) 없음")
    conn.execute("DELETE FROM call_embeddings")          # 시험 안에서만 비운다(끝나면 되돌린다)
    yield conn
    conn.rollback()
    conn.close()


def _add_call(conn, category, question, action, status="DONE", agent="시험담당"):
    h = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
    cid = "CALL-20991231-" + h[:6]
    conn.execute(
        "INSERT INTO calls (call_id, called_at, agent_name, category, customer_question, action_taken, "
        "follow_up_needed, needs_review, source_filename, file_hash, status, error_message) "
        "VALUES (%s, '2099-12-31 10:00+09', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (cid, agent, category if status == "DONE" else None, question, action,
         False if status == "DONE" else None, False if status == "DONE" else None,
         f"{h[:8]}.wav", h, status, "X: 시험" if status == "FAILED" else None))
    return cid


def test_index_is_idempotent_and_follows_changes(vdb):
    from app.rag.call_index import index_calls
    emb = FakeEmbedder(dim=768)
    a = _add_call(vdb, "질의", "결재선 변경 방법 문의", "설정 메뉴 안내")
    _add_call(vdb, None, "실패 건", None, status="FAILED")
    done = vdb.execute("SELECT count(*) AS n FROM calls WHERE status='DONE' AND customer_question IS NOT NULL"
                       ).fetchone()["n"]
    n1 = index_calls(vdb, emb)
    assert n1 == {"embedded": done, "kept": 0, "removed": 0}
    assert index_calls(vdb, emb) == {"embedded": 0, "kept": done, "removed": 0}             # 다시 돌려도 그대로
    vdb.execute("UPDATE calls SET action_taken = '결재선 메뉴 경로 안내' WHERE call_id = %s", (a,))
    assert index_calls(vdb, emb)["embedded"] == 1                                            # 바뀐 통화만
    vdb.execute("UPDATE calls SET status = 'FAILED', error_message = 'X: 시험' WHERE call_id = %s", (a,))
    assert index_calls(vdb, emb)["removed"] == 1                                             # 완료가 아니면 지운다


def test_search_db_filters_and_matches_memory(vdb):
    from app.rag.call_index import index_calls
    emb = FakeEmbedder(dim=768)
    q1 = _add_call(vdb, "질의", "결재선 변경 방법 문의", "설정 메뉴에서 결재선 수정 안내")
    c1 = _add_call(vdb, "불만", "결재선 변경이 안 돼서 업무가 막힘", "개발팀 확인 요청")
    index_calls(vdb, emb)
    qv = emb.embed_queries(["결재선 변경은 어떻게 처리했어?"])[0]
    hits = call_search.search_db(vdb, qv, {"status": "DONE"}, model="fake", k=5, min_sim=0.1)
    assert {q1, c1} <= {h.call_id for h in hits}
    only = call_search.search_db(vdb, qv, {"status": "DONE", "category": "불만"}, model="fake", k=5, min_sim=0.1)
    assert c1 in {h.call_id for h in only} and q1 not in {h.call_id for h in only}            # 조건 안에서만 찾는다
    assert call_search.search_db(vdb, qv, {"status": "DONE"}, model="other-model", k=5, min_sim=0.0) == []
    docs = [(r["call_id"], [float(x) for x in r["embedding"].strip("[]").split(",")]) for r in vdb.execute(
        "SELECT call_id, embedding::text AS embedding FROM call_embeddings").fetchall()]
    mem = call_search.search_memory(qv, docs, k=5, min_sim=0.1)
    assert [h.call_id for h in hits] == [h.call_id for h in mem]


def test_search_db_not_ready(vdb):
    vdb.execute("ALTER TABLE call_embeddings RENAME TO call_embeddings_tmp")                  # 시험 뒤 되돌린다
    with pytest.raises(call_search.NotReady):
        call_search.search_db(vdb, [0.0] * 768, {"status": "DONE"})
    assert vdb.execute("SELECT 1 AS x").fetchone()["x"] == 1                                    # 연결은 계속 쓸 수 있다


def test_chat_answer_end_to_end(vdb, monkeypatch):
    from app.rag.call_index import index_calls
    emb = FakeEmbedder(dim=768)
    q1 = _add_call(vdb, "질의", "결재선 변경 방법 문의", "설정 메뉴에서 결재선 수정 안내")
    index_calls(vdb, emb)
    monkeypatch.setattr(call_search, "_embedder", lambda: emb)
    monkeypatch.setattr(call_search.config, "RAG_CHAT_MIN_SIM", 0.3)
    seen = []

    def fake_llm(system, user):
        seen.append(user)
        return {"answer": f"설정 메뉴에서 결재선을 고치도록 안내했습니다({q1}).", "call_ids": [q1]}
    monkeypatch.setattr(call_search, "_llm", lambda: fake_llm)
    out = call_search.chat_answer(vdb, "결재선 변경은 어떻게 처리했어?", {"status": "DONE"}, explicit=True,
                                  query_view={"status": "DONE"})
    assert out["intent"] == "search" and out["mode"] == "rag" and out["rag"]["status"] == "ok"
    assert out["items"][0]["call_id"] == q1 and out["rag"]["cited"] == [q1] and q1 in out["reply"]
    assert set(out) >= {"reply", "intent", "mode", "query", "total", "items", "stats", "suggested_actions"}
    assert "시험담당" not in seen[0]                                                          # 담당자는 LLM 에 안 보낸다

    def down(system, user):
        raise llm_mod.LlmUnavailable("http", 429)
    monkeypatch.setattr(call_search, "_llm", lambda: down)
    out2 = call_search.chat_answer(vdb, "결재선 변경은 어떻게 처리했어?", {"status": "DONE"}, explicit=True,
                                   query_view={})
    assert out2["rag"]["status"] == "llm_failed" and out2["items"] and "목록만" in out2["reply"]

    far = "전혀 관계없는 날씨 이야기"
    monkeypatch.setattr(call_search.config, "RAG_CHAT_MIN_SIM", 0.99)
    assert call_search.chat_answer(vdb, far, {"status": "DONE"}, explicit=False, query_view={}) is None
    nm = call_search.chat_answer(vdb, far, {"status": "DONE"}, explicit=True, query_view={})
    assert nm["rag"]["status"] == "no_match" and nm["items"] == [] and nm["total"] == 0

    monkeypatch.setattr(call_search, "_embedder", lambda: FakeEmbedder(dim=768, fail=EmbedUnavailable("http", 503)))
    assert call_search.chat_answer(vdb, "결재선", {"status": "DONE"}, explicit=True, query_view={}) is None


# ---------- 챗봇 연결(DB 있을 때만, RAG 는 바꿔 끼운다) ----------
def _db_ok():
    try:
        from app.db import connect
        with connect() as c:
            c.execute("SELECT 1")
        return True
    except Exception:
        return False


@pytest.fixture
def client():
    if not _db_ok():
        pytest.skip("DB 없음")
    from fastapi.testclient import TestClient
    from app.main import app
    return TestClient(app)


def _stub(monkeypatch, result):
    calls = []

    def fake(conn, message, filters, explicit, query_view):
        calls.append({"filters": filters, "explicit": explicit, "view": query_view})
        return result(filters, explicit) if callable(result) else result
    monkeypatch.setattr(call_search, "chat_answer", fake)
    monkeypatch.setattr(call_search, "enabled", lambda: True)
    from app.services import chat_ai
    monkeypatch.setattr(chat_ai, "interpret", lambda *a, **k: None)
    return calls


RAG_OUT = {"reply": "RAG 답", "intent": "search", "mode": "rag", "query": {}, "total": 0, "items": [],
           "stats": None, "suggested_actions": [], "rag": {"status": "ok", "cited": [], "scores": {}}}


def test_chat_rag_off_is_unchanged(client, monkeypatch):
    monkeypatch.setattr(call_search.config, "RAG_CHAT_ENABLED", False)
    called = []
    monkeypatch.setattr(call_search, "chat_answer", lambda *a, **k: called.append(1))
    r = client.post("/api/chat", json={"message": "세금계산서 관련 문의는 어떻게 처리했어?"}).json()
    assert r["intent"] == "list" and r["mode"] == "rule" and r["query"]["q"] == "세금계산서" and called == []


def test_chat_how_question_goes_to_rag_with_filters(client, monkeypatch):
    calls = _stub(monkeypatch, RAG_OUT)
    r = client.post("/api/chat", json={"message": "불만 중에 세금계산서 관련은 어떻게 처리했어?"}).json()
    assert r["intent"] == "search" and r["reply"] == "RAG 답"
    f = calls[0]["filters"]
    assert calls[0]["explicit"] and "q" not in f and f["status"] == "DONE" and f["category"] == "불만"
    assert calls[0]["view"] == {"category": "불만", "status": "DONE"}


def test_chat_rag_none_falls_back(client, monkeypatch):
    _stub(monkeypatch, None)
    r = client.post("/api/chat", json={"message": "세금계산서 관련 문의는 어떻게 처리했어?"}).json()
    assert r["intent"] == "list" and r["query"]["q"] == "세금계산서"                     # 예전 방식(검색어 조회)
    h = client.post("/api/chat", json={"message": "안녕하세요 반가워요"}).json()
    assert h["intent"] == "help"


def test_chat_unknown_question_tries_rag_without_explicit(client, monkeypatch):
    calls = _stub(monkeypatch, lambda f, e: RAG_OUT)
    r = client.post("/api/chat", json={"message": "결재 올린 문서가 사라졌다는 문의 있었나"}).json()
    assert r["intent"] == "search" and calls and calls[-1]["explicit"] is False
    assert calls[-1]["filters"] == {"status": "DONE"}


def test_chat_failed_or_stats_questions_skip_rag(client, monkeypatch):
    calls = _stub(monkeypatch, RAG_OUT)
    r = client.post("/api/chat", json={"message": "실패한 통화는 어떻게 처리했어?"}).json()
    assert r["intent"] != "search"                                                            # 실패 건은 RAG 범위 밖
    s = client.post("/api/chat", json={"message": "불만 몇 건이야?"}).json()
    assert s["intent"] == "stats" and calls == []


# ---------- 평가 도구 ----------
def test_eval_metrics_and_keyword_baseline():
    from rag.eval import call_search_eval as ev
    calls = [{"id": "A", "category": "질의", "customer_question": "결재선 변경 방법", "action_taken": "설정 메뉴 안내"},
             {"id": "B", "category": "불만", "customer_question": "배송 지연", "action_taken": "물류팀 확인"}]
    qs = [{"id": "Q1", "text": "결재선 변경은 어떻게 처리했어?", "gold": ["A"]},
          {"id": "N1", "text": "주차장 문의는 어떻게 처리했어?", "gold": []}]
    assert ev.keyword_rank(qs[0]["text"], calls, 5) == ["A"] and ev.keyword_rank(qs[1]["text"], calls, 5) == []
    m = ev.metrics({"Q1": ["B", "A"], "N1": ["B"]}, qs, 5)
    assert (m["hit1"], m["hitk"], m["recall"], m["mrr"], m["fp"]) == (0, 1, 1, 0.5, 1)
    res = ev.evaluate(calls, qs, FakeEmbedder(dim=64), k=5, thresholds=(0.0, 0.99))
    assert res["semantic"]["hitk"] == 1.0 and [t for t, _ in res["sweep"]] == [0.0, 0.99]
    assert res["sweep"][1][1]["fp"] == 0                                                     # 하한을 올리면 오탐이 준다


def test_answer_prompt_forbids_additions():
    assert "덧붙이지 않는다" in call_search.SYSTEM and "목록에 있는 번호만" in call_search.SYSTEM
