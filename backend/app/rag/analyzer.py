"""분석기: 교정된 대화 + 검색된 용어 정의 -> category, customer_question, action_taken, follow_up_needed.

유형 기준은 ③ 봇(rpa-genai-stt/05_GenAI.xaml)의 기준을 그대로 옮겼다.
응답 검사(FR-S07 과 같은 규칙):
- category 는 5개 값만. 밖이거나 여러 개면 1회 재시도, 그래도 안 되면 '기타 문의'(+ needs_review=true).
- JSON 이 아니거나 필수 항목 형식이 틀려도 1회 재시도, 그래도 안 되면 분석 없음(None).
- 요지·조치는 줄바꿈을 지우고 200자를 넘으면 문장 단위로 자른다. 결과도 한 번 더 마스킹한다.
- 연결 실패·시간 초과(LlmUnavailable)는 재시도하지 않고 None.
"""
from dataclasses import dataclass
from typing import Optional

from ..services.chat_parser import CATEGORIES
from ..services.masking import mask_text
from . import llm as llm_mod
from .retriever import RetrievalResult
from .text import trim_sentence

MAX_TEXT = 200
MAX_TERMS = 15

SYSTEM = (
    "당신은 콜센터 통화 분석가입니다. 아래 상담 대화를 분석해 JSON 객체 하나만 출력합니다. 설명, 코드블록, 마크다운은 쓰지 않습니다.\n"
    "키는 category, customer_question, action_taken, follow_up_needed 네 개입니다.\n"
    "category는 " + ", ".join(CATEGORIES) + " 중 정확히 하나만 씁니다. 두 개 이상 쓰지 않습니다.\n"
    "[유형 기준] 고객이 이 통화에서 요구한 핵심 목적 하나로 정합니다. 상담원의 말투나 통화 분위기가 아닙니다.\n"
    "- 질의: 정보를 묻고 답을 얻으려는 통화 (사용법, 기능, 절차, 요금, 일정)\n"
    "- 불만: 불쾌감이나 항의가 드러나고 시정이나 보상을 요구하는 통화\n"
    "- 건의: 문제를 따지기보다 기능 추가나 개선을 제안하는 통화\n"
    "- 교육 내용: 사용 교육, 교육 자료, 매뉴얼, 교육 일정과 신청을 요청하거나 묻는 통화\n"
    "- 기타 문의: 위에 해당하지 않거나 목적을 알 수 없는 통화 (잘못 걸린 전화, 담당자 연결, 내용이 너무 짧음)\n"
    "목적이 섞여 있으면 다음 순서에서 먼저 해당하는 유형을 고릅니다: 불만 > 교육 내용 > 건의 > 질의 > 기타 문의.\n"
    "customer_question은 고객의 문의나 불만 요지를 150자 내외 한 문장으로, 줄바꿈 없이 씁니다.\n"
    "action_taken은 상담원이 해 준 조치를 150자 이내로, 줄바꿈 없이 씁니다. 조치가 없으면 빈 문자열입니다.\n"
    "follow_up_needed는 담당자가 나중에 하겠다고 한 일(회신, 확인, 발송, 처리)이 통화가 끝난 뒤에도 남아 있으면 true, "
    "통화 중에 모두 끝났으면 false입니다. 따옴표 없는 불린값으로 씁니다.\n"
    "[참고 용어]는 이 회사에서 쓰는 용어의 뜻입니다. 대화를 이해하는 데만 쓰고, 대화에 없는 내용을 지어내지 않습니다."
)
RETRY_NOTE = "\n\n주의: 직전 응답이 형식에 맞지 않았습니다. category는 다섯 값 중 하나를 글자 그대로 쓰고, 네 키를 모두 넣습니다."


@dataclass
class AnalysisOutcome:
    analysis: Optional[dict] = None
    attempts: int = 0
    reason: str = ""          # disabled | unavailable | invalid_output | ok | category_fallback


def build_user(text: str, retrieval: Optional[RetrievalResult], top_k: int = MAX_TERMS) -> str:
    lines = []
    if retrieval is not None:
        for h in retrieval.top(top_k):
            info = retrieval.terms.get(h.term_id)
            if not info or any(line.startswith(f"- {info['term']}:") for line in lines):
                continue
            cats = ", ".join(info.get("related_categories") or [])
            lines.append(f"- {info['term']}: {info.get('definition') or '정의 없음'}" + (f" (관련 유형: {cats})" if cats else ""))
    ref = "[참고 용어]\n" + ("\n".join(lines) if lines else "- 없음")
    return ref + "\n\n[대화]\n" + mask_text(text)


def _bool(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    return None


def check(obj) -> Optional[tuple[dict, bool]]:
    """(정리된 결과, 유형이 허용값인지). 형식이 틀리면 None."""
    if not isinstance(obj, dict):
        return None
    q, a, fu = obj.get("customer_question"), obj.get("action_taken"), _bool(obj.get("follow_up_needed"))
    if not isinstance(q, str) or not q.strip() or not (a is None or isinstance(a, str)) or fu is None:
        return None
    cat = obj.get("category")
    cat = cat.strip() if isinstance(cat, str) else None
    out = {"category": cat, "customer_question": mask_text(trim_sentence(q, MAX_TEXT)),
           "action_taken": mask_text(trim_sentence(a or "", MAX_TEXT)), "follow_up_needed": fu}
    return out, cat in CATEGORIES


def analyze(text: str, retrieval: Optional[RetrievalResult] = None, llm: Optional[llm_mod.LlmFn] = None,
            use_llm: bool = True) -> AnalysisOutcome:
    """text 는 이미 마스킹·교정된 글. LLM 을 못 쓰면 analysis=None."""
    if not use_llm or (llm is None and not llm_mod.enabled()):
        return AnalysisOutcome(reason="disabled")
    call = llm or llm_mod.chat_json
    user = build_user(text, retrieval)
    last = None
    for attempt in (1, 2):
        try:
            obj = call(SYSTEM, user if attempt == 1 else user + RETRY_NOTE)
        except Exception:                       # LlmUnavailable 포함. 연결 문제는 다시 불러도 같으므로 재시도하지 않는다
            return AnalysisOutcome(attempts=attempt, reason="unavailable")
        res = check(obj)
        if res is not None:
            last = res[0]
            if res[1]:
                return AnalysisOutcome(analysis={**last, "needs_review": False}, attempts=attempt, reason="ok")
    if last is None:
        return AnalysisOutcome(attempts=2, reason="invalid_output")
    return AnalysisOutcome(analysis={**last, "category": "기타 문의", "needs_review": True}, attempts=2,
                           reason="category_fallback")
