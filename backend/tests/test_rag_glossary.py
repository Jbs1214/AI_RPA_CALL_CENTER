"""용어사전 CSV 검사(DB 없음)와 적재 멱등성(DB 있을 때만, 되돌리므로 DB 에 남지 않는다)."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import pytest
from app.rag import glossary
from app.rag.glossary import GlossaryError, parse_rows, split_misrec, surfaces_of

SEED = pathlib.Path(__file__).resolve().parent.parent / "rag" / "glossary_seed.csv"


def row(term, aliases="", mis="", source="assumed", cats="", active="true"):
    return {"term": term, "aliases": aliases, "misrecognitions": mis, "definition": "정의",
            "related_categories": cats, "example": "", "source": source, "active": active}


def test_seed_csv_is_valid():
    terms = glossary.load_csv(SEED)
    assert 40 <= len(terms) <= 60
    assert {t.source for t in terms} == {"observed", "assumed"}
    observed = {t.term for t in terms if t.source == "observed"}
    assert {"결재선", "결재자", "기안", "잔여 연차"} <= observed     # 커밋 dc36520 에서 관측된 오류


def test_split_misrec():
    assert split_misrec("결제선") == ("", "결제선", "")
    assert split_misrec("단계 [결제자]") == ("단계 ", "결제자", "")
    assert split_misrec("[기한]할 때") == ("", "기한", "할 때")
    with pytest.raises(GlossaryError):
        split_misrec("[a] [b]")
    with pytest.raises(GlossaryError):
        split_misrec("[]x")


def test_conflict_rejected():
    # 오인식 표기가 다른 용어의 정상 표기와 같으면 거부(과교정 방지)
    with pytest.raises(GlossaryError) as e:
        parse_rows([row("결재", mis="결제 서류"), row("결제 서류")])
    assert "표기 충돌" in str(e.value)
    with pytest.raises(GlossaryError):
        parse_rows([row("결재선", aliases="결재 라인"), row("결재 라인")])
    with pytest.raises(GlossaryError):                              # 대소문자·공백만 다른 것도 같은 표기
        parse_rows([row("API"), row("api")])


def test_short_misrec_rejected():
    with pytest.raises(GlossaryError) as e:
        parse_rows([row("결재", mis="결제")])                        # 정상 단어와 겹치기 쉬운 짧은 표기
    assert "3자 이상" in str(e.value)
    parse_rows([row("결재자", mis="[결제자] 일괄")])                 # 문맥을 붙이면 된다


def test_bad_source_and_category():
    with pytest.raises(GlossaryError):
        parse_rows([row("환불", source="guess")])
    with pytest.raises(GlossaryError):
        parse_rows([row("환불", cats="불만|교육내용")])              # 띄어쓰기까지 같아야 한다
    parse_rows([row("환불", cats="불만|교육 내용")])


def test_surfaces_of():
    t = parse_rows([row("결재자", aliases="승인자", mis="단계 [결제자]"), row("끈 용어", active="false")])
    s = surfaces_of(t)
    assert [(x.surface, x.kind) for x in s] == [("결재자", "term"), ("승인자", "alias"),
                                                 ("단계 결제자", "misrecognition")]
    assert (s[2].prefix, s[2].core, s[2].suffix) == ("단계 ", "결제자", "")
    assert s[2].jamo.startswith("ㄷㅏㄴㄱㅖㄱ")                     # 퍼지 키는 공백을 뺀다


# ---------- DB(있을 때만) ----------
def _db():
    try:
        import psycopg
        from psycopg.rows import dict_row
        from app.config import DATABASE_URL
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=3)
        conn.execute("SELECT 1 FROM glossary_surfaces LIMIT 1")
        conn.rollback()
        return conn
    except Exception:
        return None


@pytest.fixture
def db():
    conn = _db()
    if conn is None:
        pytest.skip("DB 또는 용어사전 테이블 없음")
    yield conn
    conn.rollback()                                                 # 시험 중 바꾼 것은 모두 되돌린다
    conn.close()


def test_ingest_idempotent(db):
    from app.rag.ingest import ingest
    terms = glossary.load_csv(SEED)
    n1 = ingest(db, terms)
    snap = db.execute("SELECT term, term_id, updated_at FROM glossary_terms ORDER BY term").fetchall()
    n2 = ingest(db, glossary.load_csv(SEED))
    assert n1["surfaces"] == n2["surfaces"]
    assert db.execute("SELECT COUNT(*) AS n FROM glossary_surfaces").fetchone()["n"] == n1["surfaces"]
    # 두 번째 적재는 term_id 와 updated_at 을 바꾸지 않는다(내용이 같으므로)
    assert db.execute("SELECT term, term_id, updated_at FROM glossary_terms ORDER BY term").fetchall() == snap


def test_ingest_deactivates_missing(db):
    from app.rag.ingest import ingest
    terms = glossary.load_csv(SEED)
    ingest(db, terms)
    n = ingest(db, glossary.load_csv(SEED)[:-1])
    assert n["deactivated"] == 1
    gone = terms[-1].term
    assert db.execute("SELECT active FROM glossary_terms WHERE term = %s", (gone,)).fetchone()["active"] is False
    assert db.execute("SELECT COUNT(*) AS n FROM glossary_surfaces s JOIN glossary_terms t USING (term_id) "
                      "WHERE t.term = %s", (gone,)).fetchone()["n"] == 0


def test_pg_trgm_jamo_matches_python(db):
    from app.rag import text
    from app.rag.ingest import trgm_supports_jamo
    assert trgm_supports_jamo(db), "DB locale 이 한글 자모를 단어 글자로 보지 않는다"
    for a, b in [("결제선", "결재선"), ("자녀 연차", "잔여 연차"), ("UiPath", "유아이패스")]:
        ja, jb = text.jamo_key(a), text.jamo_key(b)
        got = db.execute("SELECT similarity(%s, %s) AS s", (ja, jb)).fetchone()["s"]
        assert abs(got - text.similarity(ja, jb)) < 1e-6
