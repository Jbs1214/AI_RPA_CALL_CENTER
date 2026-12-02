"""용어사전 검색기. 정확 일치가 먼저, 그다음 자모 trigram 유사도(퍼지), 그리고 선택으로 임베딩 의미 검색.

인터페이스: Retriever.search(text, semantic=None) -> RetrievalResult
- PgTrgmRetriever: 운영용. 표기 목록은 DB 에서 읽고, 퍼지 점수는 pg_trgm(similarity, % 연산자 + GIN 색인),
  의미 점수는 pgvector(코사인 거리 <=>)로 낸다.
- MemoryRetriever: CSV 에서 읽어 같은 규칙을 Python 으로 계산한다. DB 없는 시험·평가용.

의미 검색(semantic): 대화 조각 임베딩(SemanticQuery, DB 연결 밖에서 미리 만든다)과 용어 임베딩의 코사인 유사도.
  어휘로 이미 걸린 용어는 빼고, RAG_EMBED_MIN_SIM 이상만 RAG_EMBED_TOP_K 개 남긴다.
  결과는 분석기에 넣을 용어 정의로만 쓰고 교정에는 쓰지 않는다(교정기는 exact·fuzzy 만 본다).

정확 일치: 어절 n-gram 끼리 비교하지 않고 본문에서 표기를 찾는다(조사가 붙은 '결제선을'도 잡으려고).
  시작은 어절 경계, 끝은 경계 또는 조사·하다 활용(text.rest_is_josa)이어야 한다. 긴 표기부터 고르고 겹치는 것은 버린다.
  오인식 표기에 앞·뒤 문맥이 있으면 그쪽 경계는 검사하지 않는다(문맥 자체가 조건이다. '2단계 결제자', '회수하면').
  그래서 정상 용어 안에 오인식 표기가 들어 있어도 긴 정상 용어가 먼저 자리를 차지한다.
퍼지: 어절 1~3-gram(끝 조사 제거)을 후보로, 정확 일치 구간과 겹치지 않는 것만 비교한다.
  앞·뒤 문맥이 붙은 오인식 표기('단계 [결제자]')에 걸리면 바꿀 구간(core)을 대괄호 안에 해당하는 부분으로 좁힌다.
  '부산계 결제자' 전체가 아니라 '결제자'만 바꿔야 앞말이 지워지지 않는다.
"""
import difflib
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional

import psycopg

from .. import config
from .embedder import Embedder, EmbedUnavailable, cosine, doc_text, query_chunks, to_pgvector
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
    match_type: str          # exact | fuzzy | semantic
    score: float
    start: int               # 입력 글 기준 위치
    end: int
    kind: str                # 걸린 것: term | alias | misrecognition (어휘), definition (의미 검색)
    surface: str             # 걸린 사전 표기
    core_start: int = 0      # 바꿀 구간(오인식 표기의 대괄호 안. 퍼지는 걸린 표기의 대괄호 안에 맞춰 좁힌 곳)
    core_end: int = 0
    alternatives: list = field(default_factory=list)   # 퍼지: 같은 구간에 걸린 용어 [(term_id, term, score)] 점수순

    def public(self) -> dict:
        return {"term_id": self.term_id, "term": self.term, "matched_text": self.matched_text,
                "match_type": self.match_type, "score": round(self.score, 4), "kind": self.kind}


@dataclass
class RetrievalResult:
    exact: list = field(default_factory=list)       # 정확 일치 전체(교정기가 쓴다)
    fuzzy: list = field(default_factory=list)       # 임계값 이상 퍼지 후보
    semantic: list = field(default_factory=list)    # 의미 검색(분석기용, 교정에는 쓰지 않는다)
    semantic_status: str = "off"                    # off | ok | failed(임베딩 호출 실패) | not_ready(테이블 없음)
    terms: dict = field(default_factory=dict)       # term_id -> {term, definition, related_categories}

    def top(self, k: int) -> list[Hit]:
        """정확 일치(점수 1.0) -> 퍼지(점수순) -> 의미 검색(점수순). 같은 용어·같은 글자는 한 번만.
        퍼지(자모 trigram)와 의미(코사인) 점수는 척도가 달라 섞어 정렬하지 않는다."""
        seen, out = set(), []
        for h in (sorted(self.exact, key=lambda h: h.start) + sorted(self.fuzzy, key=lambda h: (-h.score, h.start))
                  + sorted(self.semantic, key=lambda h: (-h.score, h.start))):
            key = (h.term_id, normalize(h.matched_text))
            if key in seen:
                continue
            seen.add(key)
            out.append(h)
        return out[:k]


@dataclass
class SemanticQuery:
    """대화 조각과 그 임베딩. vectors 가 None 이면 임베딩 호출이 실패한 것이다."""
    chunks: list                                   # [(시작, 끝, 글)]
    vectors: Optional[list] = None


class SemanticNotReady(Exception):
    """임베딩 테이블(pgvector)이 없다. 의미 검색만 건너뛴다."""


def semantic_query(text: str, embedder: Optional[Embedder]) -> Optional[SemanticQuery]:
    """DB 연결 밖에서 부른다. embedder 가 없으면 None(의미 검색 꺼짐), 호출 실패면 vectors=None."""
    if embedder is None:
        return None
    chunks = query_chunks(text)
    if not chunks:
        return SemanticQuery(chunks=[], vectors=[])
    try:
        return SemanticQuery(chunks=chunks, vectors=embedder.embed_queries([c[2] for c in chunks]))
    except EmbedUnavailable:
        return SemanticQuery(chunks=chunks, vectors=None)


def _part_re(s: str) -> str:
    return "".join(r"\s+" if ch == " " else re.escape(ch) for ch in normalize(s).replace("\n", " "))


def _overlaps(a: tuple, spans: list) -> bool:
    return any(a[0] < e and s < a[1] for s, e in spans)


_SPEAKER_TAG = re.compile(r"\[(?:고객|상담원)\]")


def speaker_tag_spans(text: str) -> list[tuple]:
    """[고객]/[상담원] 화자 표시 구간. 대화 내용이 아니므로 검색·교정·합성 주입에서 뺀다."""
    return [m.span() for m in _SPEAKER_TAG.finditer(text)]


def find_exact(text: str, surfaces: list[Surface]) -> list[Hit]:
    low = lower_same_len(text)
    found: list[Hit] = []
    taken: list[tuple] = speaker_tag_spans(text)          # 화자 표시는 미리 차지해 둔다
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


def fuzzy_core(cand: str, s: Surface) -> tuple[int, int]:
    """퍼지 후보 cand 안에서 표기 s 의 바꿀 구간(대괄호 안)에 해당하는 위치 (시작, 끝). 표기에 앞·뒤 문맥이
    없거나 맞춰 볼 수 없으면 후보 전체."""
    if not (s.prefix or s.suffix) or not s.core or s.prefix + s.core + s.suffix != s.surface:
        return 0, len(cand)
    ops = difflib.SequenceMatcher(None, lower_same_len(s.surface), lower_same_len(cand), autojunk=False).get_opcodes()

    def to_cand(p, is_end=False):
        for tag, i1, i2, j1, j2 in ops:
            if i1 <= p < i2 or (is_end and p == i2 and i2 > i1):
                if tag == "equal":
                    return j1 + (p - i1)
                return j2 if is_end else j1
        return len(cand)
    a, b = to_cand(len(s.prefix)), to_cand(len(s.prefix) + len(s.core), is_end=True)
    while a < b and cand[a].isspace():
        a += 1
    while b > a and cand[b - 1].isspace():
        b -= 1
    if a >= b or (a > 0 and not cand[a - 1].isspace()):
        return 0, len(cand)
    rest = _REST.match(cand, b).group()            # 좁힌 끝 뒤에 같은 어절로 붙은 글자
    if not rest_is_josa(rest):
        return 0, len(cand)                        # '인증 기관'을 '인증 기'로 자르지 않는다
    return a, b


class Retriever(ABC):
    def __init__(self, threshold: Optional[float] = None, top_k: Optional[int] = None,
                 min_sim: Optional[float] = None, embed_top_k: Optional[int] = None):
        self.threshold = config.RAG_SIM_THRESHOLD if threshold is None else threshold
        self.top_k = config.RAG_TOP_K if top_k is None else top_k
        self.min_sim = config.RAG_EMBED_MIN_SIM if min_sim is None else min_sim
        self.embed_top_k = config.RAG_EMBED_TOP_K if embed_top_k is None else embed_top_k

    def _semantic_scores(self, vectors: list) -> list[tuple[int, int, str, float]]:
        """(조각 번호, term_id, term, 코사인 유사도). 의미 검색을 지원하지 않으면 빈 목록."""
        return []

    def _semantic(self, sq: Optional[SemanticQuery], lexical_ids: set) -> tuple[list, str]:
        if sq is None:
            return [], "off"
        if sq.vectors is None:
            return [], "failed"
        if not sq.chunks:
            return [], "ok"
        try:
            rows = self._semantic_scores(sq.vectors)
        except SemanticNotReady:
            return [], "not_ready"
        best: dict[int, tuple] = {}
        for ci, tid, term, sc in rows:
            if tid in lexical_ids or sc < self.min_sim:
                continue                               # 어휘로 이미 걸린 용어는 다시 넣지 않는다
            if sc > best.get(tid, (None, None, -1.0))[2]:
                best[tid] = (ci, term, sc)
        hits = []
        for tid, (ci, term, sc) in sorted(best.items(), key=lambda x: -x[1][2])[: self.embed_top_k]:
            a, b, chunk = sq.chunks[ci]
            shown = chunk if len(chunk) <= 80 else chunk[:80] + "…"
            hits.append(Hit(tid, term, shown, "semantic", sc, a, b, "definition", term, a, b))
        return hits, "ok"

    @abstractmethod
    def _surfaces(self) -> list[Surface]: ...

    @abstractmethod
    def _fuzzy_scores(self, jamos: list[str], surfaces: list[Surface]) -> list[tuple[int, int, float]]:
        """(후보 번호, 표기 번호, 점수) 중 점수가 threshold 이상인 것."""

    @abstractmethod
    def _term_info(self, term_ids: list[int]) -> dict: ...

    def search(self, text: str, semantic: Optional[SemanticQuery] = None) -> RetrievalResult:
        surfaces = self._surfaces()
        exact = find_exact(text, surfaces)
        norms = {s.norm for s in surfaces}
        blocked = [(h.start, h.end) for h in exact] + speaker_tag_spans(text)
        cands = [c for c in candidates(text, blocked) if normalize(c[2]) not in norms]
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
                sflat = s.norm.replace(" ", "")
                if flat.startswith(sflat) or sflat.startswith(flat):
                    continue                    # '결제자'(결제+자), '요금'(요금표의 앞부분): 글자가 틀린 게 아니라 다른 말이다
                a, b = fuzzy_core(cand, s)
                hits.append(Hit(s.term_id, s.term, cand, "fuzzy", sc, start, end, s.kind, s.surface,
                                start + a, start + b))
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
        sem, status = self._semantic(semantic, {h.term_id for h in exact + fuzzy})
        ids = sorted({h.term_id for h in exact + fuzzy + sem})
        return RetrievalResult(exact=exact, fuzzy=sorted(fuzzy, key=lambda h: h.start), semantic=sem,
                               semantic_status=status, terms=self._term_info(ids) if ids else {})


class MemoryRetriever(Retriever):
    def __init__(self, terms: list[Term], embedder: Optional[Embedder] = None, **kw):
        super().__init__(**kw)
        self.terms = {t.term_id: t for t in terms if t.active}
        self.embedder = embedder
        self._doc_vecs: Optional[list] = None          # 처음 의미 검색할 때 한 번 만든다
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

    def _semantic_scores(self, vectors):
        if self.embedder is None:
            return []
        ids = list(self.terms)
        if self._doc_vecs is None:
            t = self.terms
            self._doc_vecs = self.embedder.embed_documents(
                [doc_text(t[i].term, t[i].definition, t[i].aliases, t[i].example) for i in ids])
        return [(ci, tid, self.terms[tid].term, cosine(q, d))
                for ci, q in enumerate(vectors) for tid, d in zip(ids, self._doc_vecs)]

    def _term_info(self, term_ids):
        return {i: {"term": self.terms[i].term, "definition": self.terms[i].definition,
                    "related_categories": self.terms[i].related_categories,
                    "aliases": list(self.terms[i].aliases)} for i in term_ids if i in self.terms}


class PgTrgmRetriever(Retriever):
    """conn: app.db.connect() 로 연 연결. 읽기만 한다."""

    def __init__(self, conn, embed_model: Optional[str] = None, **kw):
        super().__init__(**kw)
        self.conn = conn
        self.embed_model = embed_model or config.RAG_EMBED_MODEL
        self._ids: list[int] = []

    def _semantic_scores(self, vectors):
        # 테이블·확장이 없으면 savepoint 만 되돌리고 의미 검색을 건너뛴다(같은 연결의 다른 조회는 계속 쓴다)
        try:
            with self.conn.transaction():
                rows = self.conn.execute(
                    "SELECT c.i, x.term_id, x.term, x.sim FROM unnest(%s::text[]) WITH ORDINALITY AS c(v, i) "
                    "CROSS JOIN LATERAL (SELECT e.term_id, t.term, 1 - (e.embedding <=> c.v::vector) AS sim "
                    "  FROM glossary_embeddings e JOIN glossary_terms t ON t.term_id = e.term_id "
                    "  WHERE t.active AND e.model = %s ORDER BY e.embedding <=> c.v::vector LIMIT %s) x",
                    ([to_pgvector(v) for v in vectors], self.embed_model,
                     max(self.embed_top_k * 2, 10))).fetchall()
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedObject, psycopg.errors.UndefinedFunction):
            raise SemanticNotReady() from None
        return [(r["i"] - 1, r["term_id"], r["term"], float(r["sim"])) for r in rows]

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
        rows = self.conn.execute("SELECT term_id, term, definition, related_categories, aliases FROM glossary_terms "
                                 "WHERE term_id = ANY(%s)", (term_ids,)).fetchall()
        return {r["term_id"]: {"term": r["term"], "definition": r["definition"] or "",
                               "related_categories": list(r["related_categories"] or []),
                               "aliases": list(r["aliases"] or [])} for r in rows}
