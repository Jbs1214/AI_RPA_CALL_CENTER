"""문자열 도구(순수 함수). DB·웹과 상관없어 따로 시험한다.

- normalize: 비교용 정규화(NFC, 소문자, 공백 하나로)
- to_jamo: 한글 음절을 호환 자모로 푼다. 음절 단위 trigram 은 짧은 한국어 단어에서 한 글자만 틀려도
  유사도가 0.1~0.2 로 떨어진다. 자모로 풀면 한 글자 오류가 자모 하나 차이가 되어 유사도가 높게 남는다.
- trigrams / similarity: pg_trgm 과 같은 규칙(단어마다 앞 공백 2개·뒤 공백 1개, 합집합 대비 교집합 비율)
- rest_is_josa: 표기 뒤에 붙은 글자가 조사(또는 조사+보조사)인지 본다. 정확 일치의 끝 경계 판단에 쓴다.
- trim_sentence: 줄바꿈 제거, 200자 초과 시 문장 단위로 자르기(FR-S07)
"""
import re
import unicodedata

_CHO = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
_JUNG = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
_JONG = ["", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ", "ㄻ", "ㄼ", "ㄽ", "ㄾ", "ㄿ", "ㅀ",
         "ㅁ", "ㅂ", "ㅄ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"]

# 어절을 이루는 글자(영문·숫자·한글 음절·호환 자모). 이 밖의 글자는 경계로 본다.
WORD_CHARS = "0-9A-Za-z가-힣ㄱ-ㅎㅏ-ㅣ"
WORD_RE = re.compile(f"[{WORD_CHARS}]+")

# 조사(휴리스틱). 정확 일치 뒤에 이것만 붙어 있으면 같은 단어로 본다. 목록에 없는 어미가 붙으면 바꾸지 않는다(과교정 방지).
_BASE_JOSA = ["이", "가", "은", "는", "을", "를", "에", "에서", "에게", "께", "께서", "의", "도", "만", "으로", "로",
              "와", "과", "랑", "이랑", "하고", "까지", "부터", "보다", "처럼", "마다", "이나", "나", "이든", "든",
              "에는", "에도", "으로는", "로는", "에서는", "에서도", "까지는", "부터는", "이라도", "라도"]
_COPULA = ["이다", "이에요", "예요", "이야", "야", "인데", "인데요", "이고", "이라서", "라서", "이라", "라",
           "입니다", "이죠", "죠", "이요", "요", "인가요", "인지", "이었", "였"]
_TAIL = ["", "요", "은", "는", "도", "만"]
JOSA = frozenset({b + t for b in _BASE_JOSA for t in _TAIL} | set(_COPULA)) - {""}
# 명사 + 하다/되다 활용(수정발행하면, 연동됐는데). 이것도 같은 단어로 본다(휴리스틱)
_VERB_TAIL = re.compile(r"^(하|해|했|할|함|합|한|되|돼|됐|될|됨|됩|된)[가-힣]*$")


def normalize(s: str) -> str:
    """비교용: NFC, 소문자, 공백 하나로, 앞뒤 공백 제거."""
    s = unicodedata.normalize("NFC", s or "")
    return re.sub(r"\s+", " ", s).strip().lower()


def lower_same_len(s: str) -> str:
    """길이를 바꾸지 않는 소문자화(위치 계산이 어긋나지 않게)."""
    return "".join(c.lower() if len(c.lower()) == 1 else c for c in s)


def to_jamo(s: str) -> str:
    out = []
    for ch in s:
        code = ord(ch) - 0xAC00
        if 0 <= code < 11172:
            out.append(_CHO[code // 588])
            out.append(_JUNG[(code % 588) // 28])
            out.append(_JONG[code % 28])
        else:
            out.append(ch)
    return "".join(out)


def jamo_key(s: str) -> str:
    """퍼지 비교 키: 정규화 -> 자모 분해 -> 공백 제거. STT 띄어쓰기가 들쭉날쭉해서 공백은 비교하지 않는다."""
    return to_jamo(normalize(s)).replace(" ", "")


def trigrams(s: str) -> set:
    """pg_trgm show_trgm 과 같은 규칙(가정: DB 의 locale 이 한글·자모를 단어 글자로 본다)."""
    out = set()
    for w in WORD_RE.findall(s.lower()):
        p = "  " + w + " "
        out.update(p[i:i + 3] for i in range(len(p) - 2))
    return out


def similarity(a: str, b: str) -> float:
    ta, tb = trigrams(a), trigrams(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def jamo_similarity(a: str, b: str) -> float:
    return similarity(jamo_key(a), jamo_key(b))


def rest_is_josa(rest: str) -> bool:
    """표기 바로 뒤(같은 어절)에 붙은 글자가 조사이거나 하다/되다 활용이면 True."""
    return rest == "" or rest in JOSA or bool(_VERB_TAIL.match(rest))


def strip_josa(word: str) -> str:
    """어절 끝 조사를 하나 뗀다(가장 긴 것부터). 남는 글자가 2자 미만이면 떼지 않는다."""
    for j in sorted(JOSA, key=len, reverse=True):
        if word.endswith(j) and len(word) - len(j) >= 2:
            return word[: -len(j)]
    return word


def hangul_len(s: str) -> int:
    """공백·문장부호를 뺀 글자 수."""
    return sum(len(w) for w in WORD_RE.findall(s))


_SENT_END = re.compile(r"(다\.|[.?!。])")


def trim_sentence(s, limit: int = 200):
    """줄바꿈을 지우고 공백을 하나로. limit 을 넘으면 limit 안의 마지막 문장 끝에서 자른다.
    문장 끝이 없으면 limit 글자에서 자른다(FR-S07 해석, 가정)."""
    if s is None:
        return None
    s = re.sub(r"\s+", " ", str(s)).strip()
    if len(s) <= limit:
        return s
    head = s[:limit]
    ends = [m.end() for m in _SENT_END.finditer(head)]
    return head[: ends[-1]].strip() if ends else head.strip()


def edit_distance(a: str, b: str) -> int:
    """레벤슈타인 편집 거리."""
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def sound_close(src: str, form: str, max_edit: int) -> bool:
    """STT 가 form 을 잘못 듣고 src 로 적었을 만큼 소리가 가까운지: 공백을 뺀 글자 수가 같고 자모 편집 거리가
    max_edit 이하. STT 오인식은 소리가 비슷한 다른 글자로 적는 것이라 글자 수가 늘거나 줄지 않는다
    ('결제자'/'결재자'). 글자를 덧붙이거나 다른 낱말로 바꾸는 것('청구'/'청구서', '자격'/'자료')은 거른다."""
    if max_edit < 0:
        return True
    a, b = normalize(src).replace(" ", ""), normalize(form).replace(" ", "")
    return len(a) == len(b) and edit_distance(jamo_key(a), jamo_key(b)) <= max_edit
