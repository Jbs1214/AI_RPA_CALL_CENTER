"""용어사전 기반 RAG API(추가 기능). 조회·분석 전용: 통화를 저장하거나 고치지 않는다(SELECT 만 한다)."""
from contextlib import contextmanager

import psycopg
from fastapi import APIRouter, Depends, Request

from .. import config
from ..db import connect
from ..deps import check_key
from ..errors import ApiError, validation_error
from ..models import RagAnalyzeIn
from ..rag import embedder as embed_mod
from ..rag import service
from ..rag.retriever import PgTrgmRetriever, semantic_query

router = APIRouter()


@contextmanager
def _pg_retriever():
    with connect() as conn:
        yield PgTrgmRetriever(conn)


def get_retriever_factory():
    """검색기를 여는 함수. 시험에서는 메모리 검색기로 바꿔 끼운다(app.dependency_overrides)."""
    return _pg_retriever


@router.post("/api/rag/analyze", tags=["RAG"], summary="용어사전 기반 교정·분석(저장 안 함)")
def rag_analyze(body: RagAnalyzeIn, request: Request, factory=Depends(get_retriever_factory)):
    check_key(request)
    if not config.RAG_ENABLED:
        raise ApiError(503, "RAG_DISABLED", "용어사전 기능이 꺼져 있습니다.")
    if not body.transcript.strip():
        raise validation_error("transcript는 비어 있을 수 없습니다.")
    if len(body.transcript) > config.RAG_MAX_TRANSCRIPT_CHARS:
        raise validation_error(f"transcript는 {config.RAG_MAX_TRANSCRIPT_CHARS}자 이하여야 합니다.")
    masked = service.prepare(body.transcript)
    sq = semantic_query(masked, embed_mod.get_embedder())   # 임베딩 호출은 DB 연결 밖에서(꺼져 있으면 None)
    try:
        with factory() as retriever:
            result = retriever.search(masked, sq)
            top_k = retriever.top_k
    except psycopg.errors.UndefinedTable:
        raise ApiError(503, "GLOSSARY_NOT_READY", "용어사전이 준비되지 않았습니다. rag/schema_rag.sql 적용과 용어 적재가 필요합니다.")
    return service.finish(masked, result, body.use_llm, top_k)
