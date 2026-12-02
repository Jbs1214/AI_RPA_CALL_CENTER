"""합성 오류 주입: stt 가 없는 평가 행에서 gold 로 STT 결과를 흉내 낸다. 결과는 시드로 재현된다.

모드
- dict: 사전의 오인식 표기를 거꾸로 넣는다. gold 에 '앞 문맥 + 용어 + 뒤 문맥'이 있으면 '앞 문맥 + 오인식 + 뒤 문맥'으로 바꾼다.
        같은 사전에서 오류를 뽑으므로 규칙 교정이 거의 다 맞힌다(순환). 규칙 경로가 동작하는지 보는 용도다.
- jamo: 사전 용어가 나온 자리에서 음절 하나의 자모를 비슷한 소리로 바꾼다(ㅐ↔ㅔ, ㅓ↔ㅗ, 예사소리→된소리 등).
        사전에 없는 오류라서 퍼지 검색(+LLM)이 얼마나 잡는지 보는 용도다. 실제 STT 오류 분포와 같다는 근거는 없다(가정).
rate: 주입할 수 있는 자리마다 바꿀 확률.
"""
import random

from app.rag.glossary import Surface, surfaces_of
from app.rag.retriever import find_exact

_CHO = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
_JUNG = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
_VOWEL_SWAP = {"ㅐ": "ㅔ", "ㅔ": "ㅐ", "ㅓ": "ㅗ", "ㅗ": "ㅓ", "ㅕ": "ㅛ", "ㅛ": "ㅕ", "ㅚ": "ㅙ", "ㅙ": "ㅞ",
               "ㅞ": "ㅚ", "ㅢ": "ㅣ", "ㅡ": "ㅜ", "ㅜ": "ㅡ"}
_CONS_SWAP = {"ㄱ": "ㄲ", "ㄷ": "ㄸ", "ㅂ": "ㅃ", "ㅅ": "ㅆ", "ㅈ": "ㅉ", "ㄲ": "ㄱ", "ㅆ": "ㅅ"}


def _dict_sites(gold: str, terms) -> list[tuple[int, int, str, str]]:
    """(시작, 끝, 원래 글, 바꿀 글) 후보."""
    sites = []
    for s in surfaces_of(terms):
        if s.kind != "misrecognition":
            continue
        right = Surface(s.prefix + s.term + s.suffix, "term", s.term_id, s.term, s.prefix, s.term, s.suffix)
        for h in find_exact(gold, [right]):
            src = gold[h.core_start:h.core_end]
            sites.append((h.core_start, h.core_end, src, s.core))
    return sites


def _jamo_variant(word: str, rng: random.Random):
    idx = [i for i, ch in enumerate(word) if 0 <= ord(ch) - 0xAC00 < 11172]
    rng.shuffle(idx)
    for i in idx:
        code = ord(word[i]) - 0xAC00
        cho, jung, jong = code // 588, (code % 588) // 28, code % 28
        opts = []
        if _JUNG[jung] in _VOWEL_SWAP:
            opts.append((cho, _JUNG.index(_VOWEL_SWAP[_JUNG[jung]]), jong))
        if _CHO[cho] in _CONS_SWAP:
            opts.append((_CHO.index(_CONS_SWAP[_CHO[cho]]), jung, jong))
        if opts:
            c, v, t = rng.choice(opts)
            return word[:i] + chr(0xAC00 + c * 588 + v * 28 + t) + word[i + 1:]
    return None


def _jamo_sites(gold: str, terms, rng: random.Random) -> list[tuple[int, int, str, str]]:
    surfs = [s for s in surfaces_of(terms) if s.kind == "term"]
    sites = []
    for h in find_exact(gold, surfs):
        src = gold[h.start:h.end]
        v = _jamo_variant(src, rng)
        if v:
            sites.append((h.start, h.end, src, v))
    return sites


def inject(gold: str, terms, rng: random.Random, mode: str = "dict", rate: float = 1.0):
    """-> (stt, [(원래 글, 바꾼 글)])"""
    sites = _dict_sites(gold, terms) if mode == "dict" else _jamo_sites(gold, terms, rng)
    chosen, taken = [], []
    for s in sorted(sites, key=lambda x: (x[0], -x[1])):
        if any(s[0] < e and a < s[1] for a, e in taken):
            continue
        if rng.random() < rate:
            taken.append((s[0], s[1]))
            chosen.append(s)
    out = gold
    for a, e, _, new in sorted(chosen, reverse=True):
        out = out[:a] + new + out[e:]
    return out, [(src, new) for _, _, src, new in chosen]
