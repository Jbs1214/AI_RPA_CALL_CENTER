"""용어사전 CSV 읽기와 검사(순수 함수).

CSV 열: term, aliases, misrecognitions, definition, related_categories, example, source, active
- 배열 칸(aliases, misrecognitions, related_categories)은 '|' 로 나눈다.
- 오인식 표기에 대괄호를 쓰면 괄호 안만 바꾼다. 괄호 밖 글자는 일치 조건(문맥)이다.
    "단계 [결제자]"  -> "단계 결제자" 가 있을 때 "결제자" 만 표준 용어로 바꾼다.
    "결제선"         -> 괄호가 없으면 표기 전체를 바꾼다.
  '결제', '기한' 처럼 그 자체로 정상 단어인 말은 단독 오인식 표기로 넣지 않고 문맥과 함께 넣는다.

검사(과교정 방지):
- 한 표기(정규화 기준)는 한 용어에만 속한다. 오인식 표기가 다른 용어의 표준 표기·별칭과 같으면 거부한다.
- 공백 없는 오인식 표기는 3자 이상이어야 한다(짧은 표기는 정상 단어와 겹치기 쉽다).
- source 는 observed(실제 관측) 또는 assumed(추정), related_categories 는 유형 5개 안에서만.
"""
import csv
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..services.chat_parser import CATEGORIES
from .text import hangul_len, jamo_key, normalize

SOURCES = ("observed", "assumed")
COLUMNS = ["term", "aliases", "misrecognitions", "definition", "related_categories", "example", "source", "active"]
MIN_MISREC_LEN = 3


class GlossaryError(ValueError):
    """CSV 검사 실패. 메시지에는 줄 번호와 이유만 넣는다."""


@dataclass
class Surface:
    """검색에 쓰는 표기 하나. fix_* 는 오인식 표기에서 바꿀 구간(prefix + core + suffix)."""
    surface: str           # 괄호를 뺀 표기
    kind: str              # term | alias | misrecognition
    term_id: int
    term: str
    prefix: str = ""
    core: str = ""
    suffix: str = ""

    @property
    def norm(self) -> str:
        return normalize(self.surface)

    @property
    def jamo(self) -> str:
        return jamo_key(self.surface)


@dataclass
class Term:
    term_id: int
    term: str
    aliases: list = field(default_factory=list)
    misrecognitions: list = field(default_factory=list)   # 괄호 포함 원문
    definition: str = ""
    related_categories: list = field(default_factory=list)
    example: str = ""
    source: str = "assumed"
    active: bool = True


_BRACKET = re.compile(r"^([^\[\]]*)\[([^\[\]]+)\]([^\[\]]*)$")


def split_misrec(raw: str) -> tuple[str, str, str]:
    """'단계 [결제자]' -> ('단계 ', '결제자', ''). 괄호가 없으면 ('', 전체, '')."""
    raw = raw.strip()
    if "[" not in raw and "]" not in raw:
        return "", raw, ""
    m = _BRACKET.match(raw)
    if not m or not m.group(2).strip():
        raise GlossaryError(f"오인식 표기의 대괄호 형식이 올바르지 않습니다: {raw}")
    return m.group(1), m.group(2), m.group(3)


def _arr(v: Optional[str]) -> list:
    return [x.strip() for x in (v or "").split("|") if x.strip()]


def _bool(v: Optional[str]) -> bool:
    return (v or "").strip().lower() not in ("false", "0", "no", "n", "off")


def parse_rows(rows: list[dict]) -> list[Term]:
    """CSV 행(dict) -> Term 목록. term_id 는 행 순서(1부터)로 임시로 붙인다(DB 적재 때는 DB 값을 쓴다)."""
    terms, errors, seen = [], [], set()
    for i, r in enumerate(rows, start=2):           # 1행은 머리글
        t = Term(
            term_id=len(terms) + 1,
            term=(r.get("term") or "").strip(),
            aliases=_arr(r.get("aliases")),
            misrecognitions=_arr(r.get("misrecognitions")),
            definition=(r.get("definition") or "").strip(),
            related_categories=_arr(r.get("related_categories")),
            example=(r.get("example") or "").strip(),
            source=(r.get("source") or "").strip(),
            active=_bool(r.get("active")),
        )
        if not t.term:
            errors.append(f"{i}행: term 이 비어 있습니다.")
            continue
        if normalize(t.term) in seen:
            errors.append(f"{i}행: term 이 중복됩니다: {t.term}")
        seen.add(normalize(t.term))
        if t.source not in SOURCES:
            errors.append(f"{i}행: source 는 observed 또는 assumed 여야 합니다.")
        bad = [c for c in t.related_categories if c not in CATEGORIES]
        if bad:
            errors.append(f"{i}행: related_categories 는 {', '.join(CATEGORIES)} 중에서만 씁니다: {bad}")
        for m in t.misrecognitions:
            try:
                p, c, s = split_misrec(m)
            except GlossaryError as e:
                errors.append(f"{i}행: {e}")
                continue
            full = p + c + s
            if " " not in full.strip() and hangul_len(full) < MIN_MISREC_LEN:
                errors.append(f"{i}행: 공백 없는 오인식 표기는 {MIN_MISREC_LEN}자 이상이어야 합니다(문맥을 붙이세요): {m}")
        terms.append(t)
    errors += check_conflicts(terms)
    if errors:
        raise GlossaryError("\n".join(errors))
    return terms


def surfaces_of(terms: list[Term], active_only: bool = True) -> list[Surface]:
    out = []
    for t in terms:
        if active_only and not t.active:
            continue
        out.append(Surface(t.term, "term", t.term_id, t.term, core=t.term))
        out += [Surface(a, "alias", t.term_id, t.term, core=a) for a in t.aliases]
        for m in t.misrecognitions:
            p, c, s = split_misrec(m)
            out.append(Surface(p + c + s, "misrecognition", t.term_id, t.term, prefix=p, core=c, suffix=s))
    return out


def check_conflicts(terms: list[Term]) -> list[str]:
    """한 표기가 두 번 이상 나오면(다른 용어든 같은 용어든) 오류."""
    owner: dict[str, tuple[str, str]] = {}
    errors = []
    for t in terms:
        try:
            surfs = surfaces_of([t], active_only=False)
        except GlossaryError:
            continue                                   # 형식 오류는 parse_rows 가 이미 적었다
        for s in surfs:
            key = s.norm
            if key in owner:
                errors.append(f"표기 충돌: '{s.surface}'({t.term}, {s.kind}) 가 "
                              f"'{owner[key][0]}'({owner[key][1]}) 와 겹칩니다.")
            else:
                owner[key] = (t.term, s.kind)
    return errors


def load_csv(path) -> list[Term]:
    p = Path(path)
    with p.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise GlossaryError(f"CSV 열이 없습니다: {missing}")
        return parse_rows(list(reader))
