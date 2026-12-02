"""STT 오인식 교정기. 사전에 근거가 있는 구간만 바꾼다(과교정 금지).

1단계(규칙, 항상): 검색기가 정확히 찾은 오인식 표기(kind=misrecognition)의 바꿀 구간을 표준 용어로 바꾼다.
  검색기가 이미 긴 표기를 먼저 고르고 겹치는 것을 버렸으므로 여기서는 그대로 쓴다.
2단계(LLM, 선택): 퍼지로만 걸린 구간마다 앞뒤 문맥과 후보 용어를 보내고, 바꿀지와 어느 후보로 바꿀지만 받는다.
  응답의 id 는 보낸 구간 번호여야 하고 to 는 그 구간의 후보 용어여야 한다. 아니면 그 항목을 버린다.
  LLM 이 꺼져 있거나 실패하면 1단계 결과만 쓴다.
"""
from dataclasses import dataclass, field
from typing import Optional

from ..services.masking import mask_text
from . import llm as llm_mod
from .retriever import Hit, RetrievalResult

CONTEXT_CHARS = 20
MAX_LLM_ITEMS = 30

SYSTEM = (
    "너는 콜센터 통화 STT 결과의 용어 교정기다. 각 구간이 후보 용어를 잘못 알아들은 것인지 문맥으로 판단한다.\n"
    "바꿔야 하면 to 에 후보 용어 중 하나를 그대로 쓰고, 원래 말이 맞거나 확실하지 않으면 to 를 null 로 쓴다.\n"
    "후보에 없는 말은 절대 쓰지 않는다. 다른 설명 없이 JSON 객체 하나로만 답한다.\n"
    '형식: {"corrections": [{"id": 구간번호, "to": "후보 용어" 또는 null}]}'
)


@dataclass
class Correction:
    from_text: str
    to: str
    term_id: int
    pos: int          # 입력 글 기준 시작 위치
    end: int
    method: str       # rule | llm

    def public(self) -> dict:
        return {"from": self.from_text, "to": self.to, "term_id": self.term_id, "pos": self.pos,
                "method": self.method}


@dataclass
class CorrectionOutcome:
    text: str
    corrections: list = field(default_factory=list)
    llm_used: bool = False          # LLM 응답을 받아 검사까지 마쳤다
    llm_failed: bool = False        # 부르려 했으나 실패해 1단계 결과만 썼다


def rule_corrections(text: str, exact: list[Hit]) -> list[Correction]:
    out = []
    for h in exact:
        if h.kind != "misrecognition":
            continue
        src = text[h.core_start:h.core_end]
        if src != h.term:
            out.append(Correction(src, h.term, h.term_id, h.core_start, h.core_end, "rule"))
    return out


def apply(text: str, corrections: list[Correction]) -> str:
    """겹치지 않는 교정을 뒤에서부터 적용한다(앞 위치가 밀리지 않게)."""
    for c in sorted(corrections, key=lambda c: c.pos, reverse=True):
        text = text[:c.pos] + c.to + text[c.end:]
    return text


def _llm_user(text: str, items: list[Hit]) -> str:
    lines = []
    for i, h in enumerate(items, start=1):
        a, b = max(0, h.start - CONTEXT_CHARS), min(len(text), h.end + CONTEXT_CHARS)
        ctx = mask_text(text[a:h.start] + "【" + text[h.start:h.end] + "】" + text[h.end:b]).replace("\n", " ")
        cands = ", ".join(t for _, t, _ in h.alternatives)
        lines.append(f"{i}. 구간: {mask_text(h.matched_text)} / 문맥: {ctx} / 후보: {cands}")
    return "\n".join(lines)


def check_llm(obj, items: list[Hit]) -> Optional[list[tuple[int, int, str]]]:
    """LLM 응답 검사. 형식이 틀리면 None, 맞으면 [(구간 번호, term_id, term)]. 허용되지 않은 항목은 버린다."""
    if not isinstance(obj, dict) or not isinstance(obj.get("corrections"), list):
        return None
    out, seen = [], set()
    for it in obj["corrections"]:
        if not isinstance(it, dict):
            continue
        i, to = it.get("id"), it.get("to")
        if isinstance(i, bool) or not isinstance(i, int) or not (1 <= i <= len(items)) or i in seen:
            continue
        if to is None or not isinstance(to, str):
            continue
        match = [(tid, t) for tid, t, _ in items[i - 1].alternatives if t == to]
        if not match:
            continue                                   # 후보 밖의 말 -> 버린다
        seen.add(i)
        out.append((i, match[0][0], match[0][1]))
    return out


def correct(text: str, result: RetrievalResult, use_llm: bool = True,
            llm: Optional[llm_mod.LlmFn] = None) -> CorrectionOutcome:
    """text 는 이미 마스킹된 글이어야 한다."""
    fixes = rule_corrections(text, result.exact)
    out = CorrectionOutcome(text=text)
    items = [h for h in result.fuzzy if h.alternatives][:MAX_LLM_ITEMS]
    call = llm or llm_mod.chat_json
    if use_llm and items and (llm is not None or llm_mod.enabled()):
        try:
            checked = check_llm(call(SYSTEM, _llm_user(text, items)), items)
        except llm_mod.LlmUnavailable:
            checked = None
        except Exception:                              # 가짜·실제 어떤 오류든 규칙 결과로 대체
            checked = None
        if checked is None:
            out.llm_failed = True
        else:
            out.llm_used = True
            for i, tid, term in checked:
                h = items[i - 1]
                src = text[h.start:h.end]
                if src != term:
                    fixes.append(Correction(src, term, tid, h.start, h.end, "llm"))
    out.corrections = sorted(fixes, key=lambda c: c.pos)
    out.text = apply(text, out.corrections)
    return out
