"""용어사전 검색기. 정확 일치가 먼저, 그다음 자모 trigram 유사도(퍼지).

인터페이스: Retriever.search(text) -> RetrievalResult
- PgTrgmRetriever: 운영용. 표기 목록은 DB 에서 읽고, 퍼지 점수는 pg_trgm(similarity, % 연산자 + GIN 색인)으로 낸다.
- MemoryRetriever: CSV 에서 읽어 같은 규칙을 Python 으로 계산한다. DB 없는 시험·평가용.
나중에 임베딩 검색기를 붙일 때는 _fuzzy_scores 만 바꾼 새 구현을 만들면 된다.

정확 일치: 어절 n-gram 끼리 비교하지 않고 본문에서 표기를 찾는다(조사가 붙은 '결제선을'도 잡으려고).
  시작은 어절 경계, 끝은 경계 또는 조사·하다 활용(text.rest_is_josa)이어야 한다. 긴 표기부터 고르고 겹치는 것은 버린다.
  오인식 표기에 앞·뒤 문맥이 있으면 그쪽 경계는 검사하지 않는다(문맥 자체가 조건이다. '2단계 결제자', '회수하면').
  그래서 정상 용어 안에 오인식 표기가 들어 있어도 긴 정상 용어가 먼저 자리를 차지한다.
퍼지: 어절 1~3-gram(끝 조사 제거)을 후보로, 정확 일치 구간과 겹치지 않는 것만 비교한다.
"""
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional

from .. import config
from .glossary import Surface, Term, load_csv, surfaces_of
from .text import (WORD_CHARS, WORD_RE, hangul_len, jamo_key, lower_same_len, normalize, rest_is_josa,
                   strip_josa, trigrams)

MAX_NGRAM = 3
LEN_RATIO = (0.67, 1.5)                 # 후보와 표기의 자모 길이 비가 이 밖이면 비교하지 않는다
_REST = re.compile(f"[{WORD_CHARS}]*")


@dataclass
class Hit:
    term_id: int
    term: str
    matched_text: str
    match_type: str          # exact | fuzzy
    score: float
    start: int               # 입력 글 기준 위치
    end: int
    kind: str                # 걸린 표기의 종류: term | alias | misrecognition
    surface: str             # 걸린 사전 표기
    core_start: int = 0      # 바꿀 구간(오인식 표기의 대괄호 안, 퍼지는 전체)
    core_end: int = 0
    alternatives: list = field(default_factory=list)   # 퍼지: 같은 구간에 걸린 용어 [(term_id, term, score)] 점수순

    def public(self) -> dict:
        return {"term_id": self.term_id, "term": self.term, "matched_text": self.matched_text,
                "match_type": self.match_type, "score": round(self.score, 4), "kind": self.kind}


@dataclass
class RetrievalResult:
    exact: list = field(default_factory=list)       # 정확 일치 전체(교정기가 쓴다)
    fuzzy: list = field(default_factory=list)       # 임계값 이상 퍼지 후보
    terms: dict = field(default_factory=dict)       # term_id -> {term, definition, related_categories}

    def top(self, k: int) -> list[Hit]:
        """정확 일치(점수 1.0)를 먼저, 그다음 점수순. 같은 용어·같은 글자는 한 번만."""
        seen, out = set(), []
        for h in sorted(self.exact, key=lambda h: h.start) + sorted(self.fuzzy, key=lambda h: (-h.score, h.start)):
            key = (h.term_id, normalize(h.matched_text))
            if key in seen:
                continue
            seen.add(key)
            out.append(h)
        return out[:k]


def _part_re(s: str) -> str:
    return "".join(r"\s+" if ch == " " else re.escape(ch) for ch in normalize(s).replace("\n", " "))


def _overlaps(a: tuple, spans: list) -> bool:
    return any(a[0] < e and s < a[1] for s, e in spans)


def find_exact(text: str, surfaces: list[Surface]) -> list[Hit]:
    low = lower_same_len(text)
    found: list[Hit] = []
    taken: list[tuple] = []
    # 바깥 괄호 안 문맥(prefix/suffix)은 normalize 로 앞뒤 공백이 사라지면 안 되므로 직접 이어 붙인다
    for s in sorted(surfaces, key=lambda x: (-len(x.norm), x.kind != "term")):
        pre = _part_re(s.prefix) + (r"\s+" if s.prefix.endswith(" ") else "")
        suf = (r"\s+" if s.suffix.startswith(" ") else "") + _part_re(s.suffix)
        start_guard = "" if s.prefix else f"(?<![{WORD_CHARS}])"
        pat = re.compile(f"{start_guard}{pre}({_part_re(s.core)}){suf}")
        for m in pat.finditer(low):
            if not s.suffix and not rest_is_josa(_REST.match(low, m.end()).group()):
                continue
            span = (m.start(), m.end())
            if _overlaps(span, taken):
                continue
            taken.append(span)
            found.append(Hit(s.term_id, s.term, text[m.start():m.end()], "exact", 1.0, m.start(), m.end(),
                             s.kind, s.surface, m.start(1), m.end(1)))
    return sorted(found, key=lambda h: h.start)


def candidates(text: str, blocked: list[tuple]) -> list[tuple[int, int, str]]:
    """어절 1~3-gram 후보 (시작, 끝, 글자). 마지막 어절의 조사는 뗀다."""
    toks = [(m.start(), m.end(), m.group()) for m in WORD_RE.finditer(text)]
    out = []
    for i in range(len(toks)):
        for n in range(1, MAX_NGRAM + 1):
            j = i + n - 1
            if j >= len(toks):
                break
            if j > i and text[toks[j - 1][1]:toks[j][0]].strip():      # 어절 사이에 문장부호가 있으면 잇지 않는다
                break
            start = toks[i][0]
            end = toks[j][0] + len(strip_josa(toks[j][2]))
            cand = text[start:end]
            if hangul_len(cand) < 2 or _overlaps((start, end), blocked):
                continue
            out.append((start, end, cand))
    return out


class Retriever(ABC):
    def __init__(self, threshold: Optional[float] = None, top_k: Optional[int] = None):
        self.threshold = config.RAG_SIM_THRESHOLD if threshold is None else threshold
        self.top_k = config.RAG_TOP_K if top_k is None else top_k

    @abstractmethod
    def _surfaces(self) -> list[Surface]: ...

    @abstractmethod
    def _fuzzy_scores(self, jamos: list[str], surfaces: list[Surface]) -> list[tuple[int, int, float]]:
        """(후보 번호, 표기 번호, 점수) 중 점수가 threshold 이상인 것."""

    @abstractmethod
    def _term_info(self, term_ids: list[int]) -> dict: ...

    def search(self, text: str) -> RetrievalResult:
        surfaces = self._surfaces()
        exact = find_exact(text, surfaces)
        norms = {s.norm for s in surfaces}
        cands = [c for c in candidates(text, [(h.start, h.end) for h in exact]) if normalize(c[2]) not in norms]
        uniq: dict[str, int] = {}
        for c in cands:
            uniq.setdefault(jamo_key(c[2]), len(uniq))
        jamos = list(uniq)
        scored: dict[int, list] = {}
        if jamos and surfaces:
            for ci, si, sc in self._fuzzy_scores(jamos, surfaces):
                cl, sl = len(jamos[ci]), len(surfaces[si].jamo)
                if sc >= self.threshold and LEN_RATIO[0] <= sl / max(cl, 1) <= LEN_RATIO[1]:
                    scored.setdefault(ci, []).append((sc, si))
        hits = []
        for start, end, cand in cands:
            flat = normalize(cand).replace(" ", "")
            for sc, si in scored.get(uniq[jamo_key(cand)], []):
                s = surfaces[si]
                if flat.startswith(s.norm.replace(" ", "")):
                    continue                    # '결제자' 처럼 맞는 표기 뒤에 글자가 붙은 말: 오인식 근거가 없다
                hits.append(Hit(s.term_id, s.term, cand, "fuzzy", sc, start, end, s.kind, s.surface, start, end))
        fuzzy, taken = [], []
        for h in sorted(hits, key=lambda h: (-h.score, -(h.end - h.start), h.start)):
            if not _overlaps((h.start, h.end), taken):
                taken.append((h.start, h.end))
                fuzzy.append(h)
        for h in fuzzy:                                 # 같은 구간에 걸린 다른 용어도 후보로 남긴다(교정 2단계용)
            best: dict[int, tuple] = {}
            for o in hits:
                if (o.start, o.end) == (h.start, h.end) and o.score > best.get(o.term_id, (0, "", -1))[2]:
                    best[o.term_id] = (o.term_id, o.term, o.score)
            h.alternatives = sorted(best.values(), key=lambda x: -x[2])
        ids = sorted({h.term_id for h in exact + fuzzy})
        return RetrievalResult(exact=exact, fuzzy=sorted(fuzzy, key=lambda h: h.start),
                               terms=self._term_info(ids) if ids else {})


class MemoryRetriever(Retriever):
    def __init__(self, terms: list[Term], **kw):
        super().__init__(**kw)
        self.terms = {t.term_id: t for t in terms if t.active}
        self.surfaces = surfaces_of(terms)
        self._index: dict[str, set] = {}
        self._tg = []
        for i, s in enumerate(self.surfaces):
            tg = trigrams(s.jamo)
            self._tg.append(tg)
            for g in tg:
                self._index.setdefault(g, set()).add(i)

    @classmethod
    def from_csv(cls, path, **kw) -> "MemoryRetriever":
        return cls(load_csv(path), **kw)

    def _surfaces(self):
        return self.surfaces

    def _fuzzy_scores(self, jamos, surfaces):
        out = []
        for ci, j in enumerate(jamos):
            tg = trigrams(j)
            shared: dict[int, int] = {}
            for g in tg:
                for si in self._index.get(g, ()):
                    shared[si] = shared.get(si, 0) + 1
            for si, n in shared.items():
                sc = n / (len(tg) + len(self._tg[si]) - n)
                if sc >= self.threshold:
                    out.append((ci, si, sc))
        return out

    def _term_info(self, term_ids):
        return {i: {"term": self.terms[i].term, "definition": self.terms[i].definition,
                    "related_categories": self.terms[i].related_categories} for i in term_ids if i in self.terms}


class PgTrgmRetriever(Retriever):
    """conn: app.db.connect() 로 연 연결. 읽기만 한다."""

    def __init__(self, conn, **kw):
        super().__init__(**kw)
        self.conn = conn
        self._ids: list[int] = []

    def _surfaces(self):
        rows = self.conn.execute(
            "SELECT s.surface_id, s.term_id, t.term, s.surface, s.kind, s.prefix, s.core, s.suffix "
            "FROM glossary_surfaces s JOIN glossary_terms t ON t.term_id = s.term_id WHERE t.active "
            "ORDER BY s.surface_id").fetchall()
        self._ids = [r["surface_id"] for r in rows]
        return [Surface(r["surface"], r["kind"], r["term_id"], r["term"], r["prefix"], r["core"], r["suffix"])
                for r in rows]

    def _fuzzy_scores(self, jamos, surfaces):
        pos = {sid: i for i, sid in enumerate(self._ids)}
        # 임계값은 바인딩 값으로 넣는다(트랜잭션 안에서만 적용)
        self.conn.execute("SELECT set_config('pg_trgm.similarity_threshold', %s, true)", (str(self.threshold),))
        rows = self.conn.execute(
            "SELECT c.i, s.surface_id, similarity(s.surface_jamo, c.j) AS score "
            "FROM unnest(%s::text[]) WITH ORDINALITY AS c(j, i) "
            "JOIN glossary_surfaces s ON s.surface_jamo %% c.j "
            "JOIN glossary_terms t ON t.term_id = s.term_id AND t.active", (jamos,)).fetchall()
        return [(r["i"] - 1, pos[r["surface_id"]], float(r["score"])) for r in rows if r["surface_id"] in pos]

    def _term_info(self, term_ids):
        rows = self.conn.execute("SELECT term_id, term, definition, related_categories FROM glossary_terms "
                                 "WHERE term_id = ANY(%s)", (term_ids,)).fetchall()
        return {r["term_id"]: {"term": r["term"], "definition": r["definition"] or "",
                               "related_categories": list(r["related_categories"] or [])} for r in rows}
