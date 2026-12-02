"""평가 지표(순수 함수): CER, WER, 핵심 용어 재현율.

정규화: NFC, 소문자, 문장부호 제거, 공백 하나로. CER 은 공백을 뺀 글자, WER 은 공백으로 나눈 어절 기준.
코퍼스 값은 행별 편집 거리 합 / 정답 길이 합(마이크로 평균)이다.
"""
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
