"""RAG 처리 흐름: 마스킹 -> 검색 -> 교정 -> 분석. 저장하지 않는다(조회·분석 전용).

라우터는 prepare -> semantic_query(임베딩, 선택) -> (DB 연결 안에서) retriever.search -> finish 순서로 부른다.
DB 연결은 검색이 끝나면 닫고, 느린 외부 호출(임베딩, LLM)은 연결 밖에서 한다.
"""
import logging
import unicodedata
from typing import Optional

from ..services.masking import mask_text
from . import analyzer, corrector
from .llm import LlmFn
from .retriever import RetrievalResult

log = logging.getLogger("rag")


def prepare(transcript: str) -> str:
    """맨 처음 마스킹한다. 이후 검색·교정·LLM·응답은 모두 마스킹된 글만 쓴다."""
    return mask_text(unicodedata.normalize("NFC", transcript))


def finish(masked: str, result: RetrievalResult, use_llm: bool, top_k: int, llm: Optional[LlmFn] = None) -> dict:
    corr = corrector.correct(masked, result, use_llm=use_llm, llm=llm)
    ana = analyzer.analyze(corr.text, result, llm=llm, use_llm=use_llm)
    mode = "llm" if ana.analysis is not None else "rule"
    # 건수와 상태만 남긴다(대화 원문·교정 내용은 남기지 않는다)
    log.info("RAG 분석 mode=%s 검색=%d 의미검색=%s(%d) 교정=%d 교정LLM=%s 분석=%s", mode,
             len(result.exact) + len(result.fuzzy), result.semantic_status, len(result.semantic),
             len(corr.corrections), "실패" if corr.llm_failed else ("사용" if corr.llm_used else "안 씀"), ana.reason)
    return {
        "mode": mode,
        "corrected_transcript": corr.text,
        "corrections": [c.public() for c in corr.corrections],
        "retrieved": [h.public() for h in result.top(top_k)],
        "analysis": ana.analysis,
    }
