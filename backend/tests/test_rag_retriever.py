"""검색기 시험. 메모리 검색기(DB 없음)를 먼저 보고, DB 가 있으면 pg_trgm 검색기와 결과가 같은지 본다."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import pytest
from app.rag.glossary import parse_rows
from app.rag.retriever import MemoryRetriever, candidates, find_exact
from app.rag.glossary import surfaces_of

SEED = pathlib.Path(__file__).resolve().parent.parent / "rag" / "glossary_seed.csv"


def row(term, aliases="", mis=""):
    return {"term": term, "aliases": aliases, "misrecognitions": mis, "definition": term + " 정의",
            "related_categories": "", "example": "", "source": "assumed", "active": "true"}


TERMS = parse_rows([row("결재선", "결재 라인", "결제선"), row("결재자", "", "단계 [결제자]|[결제자] 일괄"),
                    row("기안", "", "[기한]할 때"), row("API", "에이피아이"), row("잔여 연차", "", "자녀 연차")])


def mem(**kw):
    return MemoryRetriever(TERMS, threshold=kw.pop("threshold", 0.5), top_k=kw.pop("top_k", 10))


def test_exact_with_josa_and_boundary():
    r = mem().search("결제선을 바꾸고 싶어요. 결제선금은 몰라요")
    assert [(h.matched_text, h.kind, h.start) for h in r.exact] == [("결제선", "misrecognition", 0)]  # '결제선금'은 다른 단어


def test_exact_start_boundary():
    assert mem().search("미결제선을").exact == []                      # 어절 중간에서 시작하면 일치로 보지 않는다


def test_exact_context_core_span():
    t = "2 단계 결제자 일괄 변경"
    hits = find_exact(t, surfaces_of(TERMS))
    h = [x for x in hits if x.kind == "misrecognition"]
    assert len(h) == 1                                                # 긴 표기 하나만(겹치는 짧은 것은 버림)
    assert t[h[0].core_start:h[0].core_end] == "결제자"


def test_exact_context_required():
    assert mem().search("결제자 정보를 확인").exact == []              # 문맥 없는 '결제자'는 사전 근거가 없다
    assert mem().search("기한할 때 첨부").exact[0].term == "기안"
    assert mem().search("기한 안에 처리").exact == []                  # 정상 단어 '기한'


def test_exact_ascii_case_and_boundary():
    r = mem().search("api를 쓰는데 rapid 는 아니고 APIs 도 아님")
    assert [h.matched_text for h in r.exact] == ["api"]


def test_exact_multiword_flexible_space():
    r = mem().search("자녀  연차가 며칠")
    assert r.exact[0].term == "잔여 연차" and r.exact[0].matched_text == "자녀  연차"


def test_fuzzy_jamo():
    r = mem().search("결재썬 설정이 안 돼요")                            # 사전에 없는 변형
    assert [(h.term, h.match_type) for h in r.fuzzy] == [("결재선", "fuzzy")]
    assert 0.5 <= r.fuzzy[0].score < 1


def test_fuzzy_threshold_and_unrelated():
    assert mem(threshold=0.95).search("결재썬 설정").fuzzy == []
    assert mem().search("오늘 날씨가 좋네요 환불해 주세요").fuzzy == []   # 사전과 먼 말은 후보가 없다


def test_fuzzy_skips_exact_span():
    r = mem().search("결제선을 결재썬으로")
    assert [h.match_type for h in r.top(10)] == ["exact", "fuzzy"]


def test_candidates_strip_josa_and_punct():
    c = [x[2] for x in candidates("결재썬을 바꿔요, 지금", [])]
    assert "결재썬" in c and "결재썬을" not in c
    assert not any("," in x for x in c)                                # 문장부호를 넘어 잇지 않는다


def test_top_k_and_order():
    r = mem(top_k=2).search("API 연동과 결제선 그리고 결재썬")
    top = r.top(2)
    assert len(top) == 2 and all(h.match_type == "exact" for h in top)
    assert set(r.terms) == {h.term_id for h in r.exact + r.fuzzy}
    assert r.terms[top[0].term_id]["definition"].endswith("정의")


def test_seed_observed_errors_found():
    r = MemoryRetriever.from_csv(SEED, threshold=0.5).search(
        "결제선을 바꾸려면 2 단계 결제자를 먼저 지정하고 기한 올릴 때 확인. 자녀 연차는 다운테크와 가란 물류")
    terms = {h.term for h in r.exact if h.kind == "misrecognition"}
    assert terms == {"결재선", "결재자", "기안", "잔여 연차", "다온테크", "가람물류"}


# ---------- DB(있을 때만): pg_trgm 결과가 메모리 검색기와 같은지 ----------
def _db():
    try:
        import psycopg
        from psycopg.rows import dict_row
        from app.config import DATABASE_URL
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=3)
        if conn.execute("SELECT COUNT(*) AS n FROM glossary_surfaces").fetchone()["n"] == 0:
            return None
        return conn
    except Exception:
        return None


@pytest.fixture
def db():
    conn = _db()
    if conn is None:
        pytest.skip("DB 또는 적재된 용어사전 없음")
    yield conn
    conn.rollback()
    conn.close()


TEXTS = ["결제선을 결재썬으로 바꾸고 단계 결제자 확인",
         "세금 계산써 발행이 안 되고 유아이 페스 설치도 안 돼요",
         "수강 연짱 신청하고 교육 짜료 요청합니다. 챗 지피티 쓰나요"]


@pytest.mark.parametrize("t", TEXTS)
def test_pg_matches_memory(db, t):
    from app.rag.retriever import PgTrgmRetriever
    m = MemoryRetriever.from_csv(SEED, threshold=0.5).search(t)
    p = PgTrgmRetriever(db, threshold=0.5).search(t)
    key = lambda hs: [(h.term, h.matched_text, h.match_type, round(h.score, 4)) for h in hs]
    assert key(p.exact) == key(m.exact)
    assert key(p.fuzzy) == key(m.fuzzy)


def test_fuzzy_ignores_spacing():
    r = MemoryRetriever.from_csv(SEED, threshold=0.5).search("세금 계산써 발행이 안 돼요")
    assert [h.term for h in r.fuzzy] == ["세금계산서"]                # STT 띄어쓰기 차이는 비교하지 않는다


def test_fuzzy_skips_correct_surface_plus_suffix():
    r = MemoryRetriever.from_csv(SEED, threshold=0.3).search("결제자 정보는 어디서 바꾸나요")
    assert all(h.term != "결제" for h in r.fuzzy)                    # '결제' + '자' 는 오인식이 아니다


def test_speaker_tags_ignored():
    r = MemoryRetriever.from_csv(SEED, threshold=0.5).search("[상담원] 안녕하세요 [고객] 상담원 연결해 주세요")
    hits = [(h.term, h.start) for h in r.exact + r.fuzzy]
    assert hits == [("상담원", 17)]                                    # 화자 표시 [상담원]은 용어가 아니다


def test_fuzzy_skips_prefix_of_surface():
    r = MemoryRetriever.from_csv(SEED, threshold=0.5).search("요금이 두 번 빠져나갔어요")
    assert all(h.term != "요금표" for h in r.fuzzy)                  # '요금'은 '요금표'의 오인식이 아니다


def test_fuzzy_core_maps_bracket_part():
    from app.rag.glossary import Surface
    from app.rag.retriever import fuzzy_core
    s = Surface("단계 결제자", "misrecognition", 1, "결재자", "단계 ", "결제자", "")
    assert fuzzy_core("부산계 결제자", s) == (4, 7)
    s2 = Surface("결제자를 일괄", "misrecognition", 1, "결재자", "", "결제자", "를 일괄")
    assert fuzzy_core("결제자를 일발", s2) == (0, 3)
    s3 = Surface("월별 비괴", "misrecognition", 2, "월별 비교", "", "월별 비괴", "")
    assert fuzzy_core("월별 비교부", s3) == (0, 6)                       # 대괄호가 없으면 후보 전체


def test_fuzzy_core_keeps_word_boundary():
    from app.rag.glossary import Surface
    from app.rag.retriever import fuzzy_core
    s = Surface("인증기 갱신", "misrecognition", 1, "인증 키", "", "인증기", " 갱신")
    assert fuzzy_core("인증 기관", s) == (0, 5)                         # 어절 중간에서 자르지 않는다
