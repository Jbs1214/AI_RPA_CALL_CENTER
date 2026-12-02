"""STT 오인식 교정기. 사전에 근거가 있는 구간만 바꾼다(과교정 금지).

1단계(규칙, 항상): 검색기가 정확히 찾은 오인식 표기(kind=misrecognition)의 바꿀 구간을 표준 용어로 바꾼다.
  검색기가 이미 긴 표기를 먼저 고르고 겹치는 것을 버렸으므로 여기서는 그대로 쓴다.
2단계(LLM, 선택): 퍼지로만 걸린 구간마다 앞뒤 문맥과 후보 용어를 보내고, 바꿀지와 어느 후보로 바꿀지만 받는다.
  응답의 id 는 보낸 구간 번호여야 하고 to 는 그 구간의 후보 용어여야 한다. 아니면 그 항목을 버린다.
  LLM 이 꺼져 있거나 실패하면 1단계 결과만 쓴다.
  - 문맥은 1단계를 적용한 글에서 자른다. 고치기 전 글('전자결제에서 결제선을')을 보이면 LLM 이 틀린 문맥에 끌려간다.
  - 바꾸는 곳은 퍼지 구간 전체가 아니라 바꿀 구간(core, 검색기가 좁힌 것)이다.
  - 소리 거리 검사(RAG_AI_MAX_JAMO_EDIT): 바꿀 구간과 음절 수가 같고 자모 편집 거리가 상한 이하인 후보 용어만
    LLM 에 보낸다. 남는 후보가 없으면 그 구간은 보내지 않는다. LLM 은 그럴듯한 사전 용어가 보이면 heard 까지
    그 용어로 쓰는 일이 있어서('청구'->'청구서', '교육 자격'->'교육 자료') 확인 단계만으로는 막지 못했다.

확인 단계(verify, 기본 켜짐): LLM 이 먼저 화자가 실제로 말했을 말(heard)을 쓰고, heard 가 고른 용어의
  표준 표기나 별칭과 같을 때만 바꾼다. 사전에 없는 말(예: '담당자')을 STT 가 틀리게 적었을 때 소리가 비슷한
  사전 용어('상담원')로 끌려가는 과교정을 막는다. 퍼지 점수로는 맞는 교정과 틀린 교정을 가를 수 없었다
  (둘 다 0.50 안팎, rag/README.md).
"""
from dataclasses import dataclass, field, replace
from typing import Optional

from .. import config
from ..services.masking import mask_text
from . import llm as llm_mod
from .retriever import Hit, RetrievalResult
from .text import normalize, sound_close

CONTEXT_CHARS = 20
MAX_LLM_ITEMS = 30

# 이전 방식(확인 단계 없음). 비교 평가용으로 남겨 둔다
SYSTEM_LEGACY = (
    "너는 콜센터 통화 STT 결과의 용어 교정기다. 각 구간이 후보 용어를 잘못 알아들은 것인지 문맥으로 판단한다.\n"
    "바꿔야 하면 to 에 후보 용어 중 하나를 그대로 쓰고, 원래 말이 맞거나 확실하지 않으면 to 를 null 로 쓴다.\n"
    "후보에 없는 말은 절대 쓰지 않는다. 다른 설명 없이 JSON 객체 하나로만 답한다.\n"
    '형식: {"corrections": [{"id": 구간번호, "to": "후보 용어" 또는 null}]}'
)

SYSTEM = (
    "너는 콜센터 통화 STT 결과의 용어 교정기다. 【】 안의 구간은 STT 가 잘못 알아들었을 수 있는 말이다.\n"
    "STT 는 소리가 같거나 비슷한 다른 글자로 적거나, 띄어쓰기를 틀리거나, 영어 이름을 한글 소리로 적는다. "
    "문맥에도 STT 오류가 남아 있을 수 있다.\n"
    "1) 앞뒤 문맥을 보고 【】 자리에서 화자가 실제로 말했을 말을 heard 에 쓴다. 【】 밖의 말은 heard 에 넣지 않는다.\n"
    "   구간이 그대로 문맥에서 자연스러운 말이면 heard 는 구간 그대로다. "
    "비슷한 뜻의 후보 용어로 바꿔 말하지 않는다.\n"
    "   구간이 문맥에서 어색하고 후보 용어를 넣으면 자연스러우면 heard 는 그 용어다.\n"
    "2) heard 가 후보 용어 중 하나와 같은 말일 때만 to 에 그 용어를 그대로 쓴다. 아니면 to 는 null 이다.\n"
    "예: 구간 '교육장'(문맥: 【교육장】 위치가 어디예요) 후보 '교육 자료' -> heard '교육장', to null.\n"
    "예: 구간 '안내원'(문맥: 【안내원】이 친절했어요) 후보 '상담원' -> heard '안내원', to null.\n"
    "예: 구간 '수시'(문맥: 엑셀 【수시】가 깨져요) 후보 '수식' -> heard '수식', to '수식'.\n"
    "예: 구간 '현금영쑤증'(문맥: 【현금영쑤증】 발급해 주세요) 후보 '현금영수증' -> heard '현금영수증', to '현금영수증'.\n"
    "후보에 없는 말을 to 에 쓰지 않는다. 다른 설명 없이 JSON 객체 하나로만 답한다.\n"
    '형식: {"corrections": [{"id": 구간번호, "heard": "【】 자리에서 화자가 실제로 말했을 말", "to": "후보 용어" 또는 null}]}'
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


def _shift(fixes: list[Correction]):
    """원래 글의 위치 -> fixes 를 적용한 글의 위치(fixes 구간과 겹치지 않는 위치만 쓴다)."""
    def f(p: int) -> int:
        return p + sum(len(c.to) - (c.end - c.pos) for c in fixes if c.end <= p)
    return f


def _llm_user(text: str, items: list[Hit], fixes: Optional[list[Correction]] = None) -> str:
    """text: 원래 글. 문맥은 fixes(1단계 규칙 교정)를 적용한 글에서 자르고, 【】 에는 바꿀 구간(core)만 넣는다."""
    fixes = fixes or []
    base, sh = apply(text, fixes), _shift(fixes)
    lines = []
    for i, h in enumerate(items, start=1):
        cs, ce = sh(h.core_start), sh(h.core_end)
        a, b = max(0, cs - CONTEXT_CHARS), min(len(base), ce + CONTEXT_CHARS)
        ctx = mask_text(base[a:cs] + "【" + base[cs:ce] + "】" + base[ce:b]).replace("\n", " ")
        cands = ", ".join(t for _, t, _ in h.alternatives)
        lines.append(f"{i}. 구간: {mask_text(base[cs:ce])} / 문맥: {ctx} / 후보: {cands}")
    return "\n".join(lines)


def _llm_user_legacy(text: str, items: list[Hit]) -> str:
    """이전 방식(비교용): 고치기 전 글에서 문맥을 자르고, 퍼지 구간 전체를 보인다."""
    lines = []
    for i, h in enumerate(items, start=1):
        a, b = max(0, h.start - CONTEXT_CHARS), min(len(text), h.end + CONTEXT_CHARS)
        ctx = mask_text(text[a:h.start] + "【" + text[h.start:h.end] + "】" + text[h.end:b]).replace("\n", " ")
        cands = ", ".join(t for _, t, _ in h.alternatives)
        lines.append(f"{i}. 구간: {mask_text(h.matched_text)} / 문맥: {ctx} / 후보: {cands}")
    return "\n".join(lines)


def _compact(s: str) -> str:
    return normalize(s).replace(" ", "")


def check_llm(obj, items: list[Hit], terms: Optional[dict] = None,
              verify: bool = True) -> Optional[list[tuple[int, int, str]]]:
    """LLM 응답 검사. 형식이 틀리면 None, 맞으면 [(구간 번호, term_id, term)]. 허용되지 않은 항목은 버린다.
    verify 이면 heard 가 그 용어의 표준 표기·별칭과 같을 때만 받는다(terms: term_id -> {aliases})."""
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
        if verify:
            heard = it.get("heard")
            if not isinstance(heard, str) or not heard.strip():
                continue                               # 실제로 말했을 말을 쓰지 않았으면 버린다
            tid, term = match[0]
            forms = {_compact(term)} | {_compact(a) for a in ((terms or {}).get(tid) or {}).get("aliases", [])}
            if _compact(heard) not in forms:
                continue                               # 화자는 다른 말을 했다고 본 것 -> 바꾸지 않는다
        seen.add(i)
        out.append((i, match[0][0], match[0][1]))
    return out


def sound_filter(text: str, hits: list[Hit], terms: dict, max_edit: int) -> list[Hit]:
    """후보 용어 중 바꿀 구간과 소리가 가까운 것(표준 표기나 별칭 하나라도)만 남긴 퍼지 구간 목록."""
    out = []
    for h in hits:
        src = text[h.core_start:h.core_end]
        alts = [a for a in h.alternatives
                if any(sound_close(src, f, max_edit) for f in [a[1], *((terms.get(a[0]) or {}).get("aliases", []))])]
        if alts:
            out.append(replace(h, alternatives=alts))
    return out


def correct(text: str, result: RetrievalResult, use_llm: bool = True,
            llm: Optional[llm_mod.LlmFn] = None, verify: bool = True,
            max_edit: Optional[int] = None) -> CorrectionOutcome:
    """text 는 이미 마스킹된 글이어야 한다. verify=False 는 이전 방식(확인 단계·소리 거리 검사 없음, 비교용)."""
    fixes = rule_corrections(text, result.exact)
    out = CorrectionOutcome(text=text)
    items = [h for h in result.fuzzy if h.alternatives]
    if verify:
        items = sound_filter(text, items, result.terms,
                             config.RAG_AI_MAX_JAMO_EDIT if max_edit is None else max_edit)
    items = items[:MAX_LLM_ITEMS]
    call = llm or llm_mod.chat_json
    if use_llm and items and (llm is not None or llm_mod.enabled()):
        try:
            system = SYSTEM if verify else SYSTEM_LEGACY
            user = _llm_user(text, items, fixes) if verify else _llm_user_legacy(text, items)
            checked = check_llm(call(system, user), items, result.terms, verify=verify)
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
                s, e = (h.core_start, h.core_end) if verify else (h.start, h.end)
                src = text[s:e]
                if src != term:
                    fixes.append(Correction(src, term, tid, s, e, "llm"))
    out.corrections = sorted(fixes, key=lambda c: c.pos)
    out.text = apply(text, out.corrections)
    return out
