"""평가 지표(순수 함수): CER, WER, 핵심 용어 재현율.

정규화: NFC, 소문자, 문장부호 제거, 공백 하나로. CER 은 공백을 뺀 글자, WER 은 공백으로 나눈 어절 기준.
코퍼스 값은 행별 편집 거리 합 / 정답 길이 합(마이크로 평균)이다.
"""
import difflib
import re
import unicodedata
from collections import Counter
from typing import Sequence

from app.rag.glossary import surfaces_of
from app.rag.retriever import find_exact

_PUNCT = re.compile(r"[^\w\s]|_")


def norm_eval(s: str) -> str:
    s = unicodedata.normalize("NFC", s or "").lower()
    return re.sub(r"\s+", " ", _PUNCT.sub(" ", s)).strip()


def levenshtein(a: Sequence, b: Sequence) -> int:
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def char_counts(ref: str, hyp: str) -> tuple[int, int]:
    r, h = norm_eval(ref).replace(" ", ""), norm_eval(hyp).replace(" ", "")
    return levenshtein(r, h), len(r)


def word_counts(ref: str, hyp: str) -> tuple[int, int]:
    r, h = norm_eval(ref).split(), norm_eval(hyp).split()
    return levenshtein(r, h), len(r)


def cer(ref: str, hyp: str) -> float:
    e, n = char_counts(ref, hyp)
    return e / n if n else 0.0


def wer(ref: str, hyp: str) -> float:
    e, n = word_counts(ref, hyp)
    return e / n if n else 0.0


def term_counts(text: str, terms) -> Counter:
    """글에 나온 사전 용어(표준 표기·별칭) 수. 오인식 표기는 세지 않는다."""
    surfs = [s for s in surfaces_of(terms) if s.kind != "misrecognition"]
    return Counter(h.term_id for h in find_exact(text, surfs))


def term_recall_counts(gold: str, hyp: str, terms) -> tuple[int, int]:
    """(맞힌 수, 정답에 나온 수). 용어별로 min(가설 수, 정답 수)를 더한다."""
    g, h = term_counts(gold, terms), term_counts(hyp, terms)
    return sum(min(n, h[t]) for t, n in g.items()), sum(g.values())


def _compact(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", s or "").lower())


def correction_ok(gold: str, stt: str, pos: int, end: int, forms: set, slack: int = 2) -> bool:
    """교정이 맞았는지: STT 의 바꾼 구간 [pos, end) 를 정답 쪽 위치로 옮겨, 그 근처(앞뒤 slack 자)에
    바꾼 용어의 표기(표준·별칭, 공백 무시) 중 하나가 있고, 정답 쪽 구간이 그 표기보다 slack 자 넘게 길지 않으면
    맞다고 본다. 길이 조건은 '결제자를 일발'(정답 '결재자를 일괄')을 통째로 '결재자'로 바꿔 말을 지운 것을 걸러 낸다."""
    ops = difflib.SequenceMatcher(None, stt, gold, autojunk=False).get_opcodes()

    def to_gold(p, is_end=False):
        # 바뀐 덩어리 안의 위치는 비례로 옮긴다. 'PT API'->'에이피아이'처럼 옆 단어와 한 덩어리로 묶여도
        # 구간 끝이 덩어리 끝까지 밀리지 않게 한다
        for tag, i1, i2, j1, j2 in ops:
            if i1 <= p < i2 or (is_end and p == i2 and i2 > i1):
                if tag == "equal":
                    return j1 + (p - i1)
                return j1 + round((p - i1) * (j2 - j1) / (i2 - i1))
        return len(gold)
    a, b = to_gold(pos), to_gold(end, is_end=True)
    window = _compact(gold[max(0, a - slack):min(len(gold), b + slack)])
    span = len(_compact(gold[a:b]))
    return any(f and f in window and span <= len(f) + slack for f in forms)
