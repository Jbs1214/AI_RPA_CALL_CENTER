"""챗봇 과거 통화 검색 RAG: 질문과 뜻이 비슷한 완료 통화를 찾아, 그 통화들만 근거로 LLM 이 답한다.

흐름(API 8 /api/chat 안에서, RAG_CHAT_ENABLED=true 일 때만):
  1. 질문을 마스킹해 임베딩한다(RAG_EMBED_*, 질문 1건).
  2. call_embeddings 에서 코사인 유사도가 높은 완료 통화를 RAG_CHAT_TOP_K 건 찾는다(RAG_CHAT_MIN_SIM 이상).
     규칙이 찾은 조회 조건(유형·담당자·고객사·날짜 등)이 있으면 그 안에서만 찾는다. 검색어(q)는 쓰지 않는다
     (글자 일치 대신 뜻으로 찾으려는 것이다).
  3. 질문에 나온 사내 용어의 정의를 용어사전에서 찾는다(있을 때만, 정확 일치·퍼지).
  4. LLM(RAG_AI_*)에 질문, 찾은 통화의 요약(날짜·유형·고객 문의·조치), 용어 정의를 넣고 답과 근거 통화 번호를 받는다.
- LLM 에 보내는 것: 마스킹된 질문, 통화 요약(이미 마스킹된 칸을 한 번 더 마스킹). 대화 원문·고객사·전화번호·담당자는
  보내지 않는다.
- 답 검사: 근거 번호는 찾은 통화 안에 있어야 한다. 답 글에 찾은 통화 밖의 통화 번호가 있으면 답을 버린다(지어낸 근거).
- LLM 이 꺼져 있거나 실패하면 "비슷한 통화 N건"과 목록만 돌려준다.
- 임베딩 실패, 표 없음(색인 전) 이면 None -> 챗봇은 예전 방식(규칙·AI 조회, 도움말)으로 답한다.
"""
import logging
import re
from dataclasses import dataclass
from typing import Optional

import psycopg

from .. import config
from ..services.logic import ITEM_COLS, to_item, where_sql
from ..services.masking import mask_text
from . import llm as llm_mod
from .embedder import Embedder, EmbedUnavailable, cosine, get_embedder, to_pgvector

log = logging.getLogger("rag_call_search")

ANSWER_MAX_CHARS = 600
MAX_TERMS = 3
CALL_ID_RE = re.compile(r"CALL-\d{8}-\d{3,}")

# 처리 방법·사례를 묻는 질문. 규칙이 조회 조건을 찾았어도(예: '세금계산서 관련') 이런 질문은 RAG 로 답한다
HOW_RE = re.compile(
    r"어떻게\s*(처리|대응|안내|해결|응대|답변|조치|했)|"
    r"어떤\s*(조치|안내|답변|대응|처리)|뭐라고\s*(안내|답변|했)|"
    r"(처리|대응|해결|응대)\s*(방법|사례|방식)|"
    r"(비슷한|유사한)\s*(문의|통화|사례|건|요청|불만)|사례"
)

SYSTEM = (
    "너는 콜센터 상담 기록 도우미다. 사용자의 질문에 '과거 통화' 목록만 근거로 한국어로 답한다.\n"
    "- 목록에 없는 내용은 지어내지 않는다. 목록으로 답할 수 없으면 answer 에 그렇게 쓰고 call_ids 는 빈 목록이다.\n"
    "- 통화 요약의 '조치'에 적힌 것만 말한다. 일반적인 상담 요령이나 짐작한 절차를 덧붙이지 않는다.\n"
    "- 근거로 쓴 통화 번호를 call_ids 에 넣는다. 목록에 있는 번호만 쓴다.\n"
    "- 답은 3문장 이내로 쓰고, 여러 통화에 공통된 처리 방식을 먼저 말한다. 전화번호·이름 같은 개인정보는 쓰지 않는다.\n"
    "- '용어' 목록이 있으면 사내 용어의 뜻을 참고한다.\n"
    "다른 설명 없이 JSON 객체 하나로만 답한다.\n"
    '형식: {"answer": "답변", "call_ids": ["CALL-YYYYMMDD-NNN"]}'
)


class NotReady(Exception):
    """call_embeddings 표나 pgvector 가 없다(색인 전)."""


@dataclass
class CallHit:
    call_id: str
    score: float


def enabled() -> bool:
    return bool(config.RAG_CHAT_ENABLED) and get_embedder() is not None


def is_how_question(message: str) -> bool:
    return bool(HOW_RE.search(message or ""))


def call_doc(category: Optional[str], question: Optional[str], action: Optional[str]) -> str:
    """통화 하나를 임베딩할 글. 유형·고객 문의·조치만 쓴다."""
    parts = []
    if category:
        parts.append(f"유형: {category}")
    if question:
        parts.append(f"고객 문의: {question}")
    if action:
        parts.append(f"조치: {action}")
    return mask_text(" / ".join(parts))


# ---------- 검색 ----------
def search_db(conn, qvec: list, filters: dict, model: Optional[str] = None, k: Optional[int] = None,
              min_sim: Optional[float] = None) -> list[CallHit]:
    """filters: normalize_filters 를 거친 조건(q 는 빼고, status 는 DONE). 값은 모두 바인딩 파라미터로 넣는다."""
    k = config.RAG_CHAT_TOP_K if k is None else k
    min_sim = config.RAG_CHAT_MIN_SIM if min_sim is None else min_sim
    where, args = where_sql({key: v for key, v in filters.items() if key != "q"})
    v = to_pgvector(qvec)
    try:
        with conn.transaction():                 # 표가 없으면 savepoint 만 되돌린다(같은 연결의 다른 조회는 계속 쓴다)
            rows = conn.execute(
                f"SELECT e.call_id, 1 - (e.embedding <=> %s::vector) AS sim FROM call_embeddings e "
                f"JOIN (SELECT call_id FROM calls {where}) c ON c.call_id = e.call_id "
                f"WHERE e.model = %s ORDER BY e.embedding <=> %s::vector LIMIT %s",
                [v, *args, model or config.RAG_EMBED_MODEL, v, k]).fetchall()
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedObject, psycopg.errors.UndefinedFunction):
        raise NotReady() from None
    return [CallHit(r["call_id"], float(r["sim"])) for r in rows if float(r["sim"]) >= min_sim]


def search_memory(qvec: list, docs: list[tuple[str, list]], k: int, min_sim: float) -> list[CallHit]:
    """평가·시험용: (call_id, 벡터) 목록에서 같은 규칙으로 찾는다."""
    scored = sorted(((cid, cosine(qvec, d)) for cid, d in docs), key=lambda x: (-x[1], x[0]))
    return [CallHit(cid, s) for cid, s in scored[:k] if s >= min_sim]


def glossary_defs(conn, question: str) -> list[tuple[str, str]]:
    """질문에 나온 사전 용어의 (용어, 정의). 용어사전 표가 없거나 오류면 빈 목록."""
    from .retriever import PgTrgmRetriever
    try:
        with conn.transaction():
            res = PgTrgmRetriever(conn).search(question)
    except psycopg.Error:
        return []
    out, seen = [], set()
    for h in res.top(MAX_TERMS * 2):
        info = res.terms.get(h.term_id) or {}
        if h.term_id in seen or not info.get("definition"):
            continue
        seen.add(h.term_id)
        out.append((info["term"], info["definition"]))
    return out[:MAX_TERMS]


# ---------- 답변 ----------
def build_user(question: str, rows: list[dict], defs: list[tuple[str, str]]) -> str:
    lines = [f"질문: {mask_text(question)}", "", "과거 통화:"]
    for i, r in enumerate(rows, start=1):
        day = r["called_at"].date().isoformat() if hasattr(r["called_at"], "date") else str(r["called_at"])[:10]
        lines.append(f"{i}. {r['call_id']} ({day}, {r['category']}) "
                     + mask_text(f"고객 문의: {r['customer_question'] or '-'} / 조치: {r['action_taken'] or '-'}")
                     .replace("\n", " "))
    if defs:
        lines += ["", "용어:"] + [f"- {t}: {d}" for t, d in defs]
    return "\n".join(lines)


def check_answer(obj, allowed: list[str]) -> Optional[tuple[str, list[str]]]:
    """LLM 응답 검사. 맞지 않으면 None. 맞으면 (마스킹한 답, 근거 통화 번호)."""
    if not isinstance(obj, dict):
        return None
    ans, ids = obj.get("answer"), obj.get("call_ids", [])
    if not isinstance(ans, str) or not ans.strip() or not isinstance(ids, list):
        return None
    allow = set(allowed)
    if any(m not in allow for m in CALL_ID_RE.findall(ans)):
        return None                                  # 찾은 통화 밖의 번호를 댔다 -> 지어낸 근거로 보고 버린다
    cited = []
    for c in ids:
        if isinstance(c, str) and c in allow and c not in cited:
            cited.append(c)
    ans = mask_text(re.sub(r"\s+", " ", ans).strip())
    if len(ans) > ANSWER_MAX_CHARS:
        ans = ans[:ANSWER_MAX_CHARS].rstrip() + "…"
    return ans, cited


def _llm() -> Optional[llm_mod.LlmFn]:
    return llm_mod.chat_json if llm_mod.enabled() else None


def _embedder() -> Optional[Embedder]:
    return get_embedder()


def chat_answer(conn, message: str, filters: dict, explicit: bool, query_view: dict) -> Optional[dict]:
    """API 8 응답(dict). None 이면 RAG 로 답하지 않는다(호출한 쪽이 예전 방식으로 답한다).
    explicit: 처리 방법을 묻는 질문이라 비슷한 통화가 없어도 '찾지 못했다'고 답한다.
    query_view: 응답 query 칸에 보일 조건(화면의 '적용된 조건')."""
    emb = _embedder()
    if emb is None:
        return None
    try:
        qvec = emb.embed_queries([mask_text(message)])[0]
    except EmbedUnavailable as e:
        log.warning("챗봇 RAG 질문 임베딩 실패, 예전 방식으로 답함: %s", e.status or e)
        return None
    try:
        hits = search_db(conn, qvec, filters, model=emb.model)
    except NotReady:
        log.warning("챗봇 RAG 건너뜀: call_embeddings 없음(rag/schema_rag_calls.sql, app.rag.call_index)")
        return None
    base = {"intent": "search", "mode": "rag", "query": query_view, "stats": None, "suggested_actions": []}
    if not hits:
        if not explicit:
            return None
        return {**base, "reply": "질문과 비슷한 과거 통화를 찾지 못했습니다.", "total": 0, "items": [],
                "rag": {"status": "no_match", "cited": [], "scores": {}}}
    ids = [h.call_id for h in hits]
    rows = {r["call_id"]: r for r in conn.execute(
        f"SELECT {ITEM_COLS} FROM calls WHERE call_id = ANY(%s)", (ids,)).fetchall()}
    ordered = [rows[i] for i in ids if i in rows]
    scores = {h.call_id: round(h.score, 4) for h in hits if h.call_id in rows}
    status, cited, reply = "llm_off", [], f"질문과 비슷한 과거 통화 {len(ordered)}건입니다."
    call = _llm()
    if call is not None:
        try:
            checked = check_answer(call(SYSTEM, build_user(message, ordered, glossary_defs(conn, message))),
                                   [r["call_id"] for r in ordered])
        except llm_mod.LlmUnavailable:
            checked = None
        except Exception:                            # 어떤 오류든 목록만 보여 준다
            checked = None
        if checked is None:
            status = "llm_failed"
            reply += " (AI 답변을 만들지 못해 목록만 보여 드립니다.)"
        else:
            status, (reply, cited) = "ok", checked
    first = [r for r in ordered if r["call_id"] in cited] + [r for r in ordered if r["call_id"] not in cited]
    items = [to_item(r) for r in first]
    log.info("챗봇 RAG: 찾은 통화 %d건, 근거 %d건, 상태 %s", len(items), len(cited), status)
    return {**base, "reply": reply, "total": len(items), "items": items,
            "rag": {"status": status, "cited": cited, "scores": scores}}
