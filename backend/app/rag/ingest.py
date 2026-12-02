"""용어사전 CSV -> DB 적재. 멱등: 다시 돌려도 중복 없이 같은 상태가 된다.

    python -m app.rag.ingest rag/glossary_seed.csv            # 적재
    python -m app.rag.ingest rag/glossary_seed.csv --dry-run  # 검사만

- 용어는 term 기준으로 넣거나 고친다(term_id 유지). 내용이 같으면 updated_at 도 바꾸지 않는다.
- CSV 에서 빠진 용어는 지우지 않고 active=false 로 둔다.
- 검색용 표기(glossary_surfaces)는 한 트랜잭션 안에서 모두 지우고 다시 만든다.
- 먼저 rag/schema_rag.sql 을 적용해야 한다.
"""
import argparse
import sys

from .glossary import GlossaryError, Term, load_csv, surfaces_of

_UPSERT = """
INSERT INTO glossary_terms (term, aliases, misrecognitions, definition, related_categories, example, source, active)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (term) DO UPDATE SET
    aliases = EXCLUDED.aliases, misrecognitions = EXCLUDED.misrecognitions, definition = EXCLUDED.definition,
    related_categories = EXCLUDED.related_categories, example = EXCLUDED.example, source = EXCLUDED.source,
    active = EXCLUDED.active,
    updated_at = CASE WHEN (glossary_terms.aliases, glossary_terms.misrecognitions, glossary_terms.definition,
                            glossary_terms.related_categories, glossary_terms.example, glossary_terms.source,
                            glossary_terms.active)
                       IS DISTINCT FROM (EXCLUDED.aliases, EXCLUDED.misrecognitions, EXCLUDED.definition,
                            EXCLUDED.related_categories, EXCLUDED.example, EXCLUDED.source, EXCLUDED.active)
                      THEN now() ELSE glossary_terms.updated_at END
RETURNING term_id
"""

_SURFACE = """
INSERT INTO glossary_surfaces (term_id, surface, kind, prefix, core, suffix, surface_norm, surface_jamo)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
"""


def ingest(conn, terms: list[Term]) -> dict:
    """conn 은 app.db.connect() 로 연 연결(끝나면 커밋된다)."""
    conn.execute("DELETE FROM glossary_surfaces")
    for t in terms:
        row = conn.execute(_UPSERT, (t.term, t.aliases, t.misrecognitions, t.definition or None,
                                     t.related_categories, t.example or None, t.source, t.active)).fetchone()
        t.term_id = row["term_id"]
    names = [t.term for t in terms]
    gone = conn.execute("UPDATE glossary_terms SET active = FALSE, updated_at = now() "
                        "WHERE active AND NOT (term = ANY(%s)) RETURNING term_id", (names,)).fetchall()
    surfs = surfaces_of(terms)
    for s in surfs:
        conn.execute(_SURFACE, (s.term_id, s.surface, s.kind, s.prefix, s.core, s.suffix, s.norm, s.jamo))
    return {"terms": len(terms), "active": sum(t.active for t in terms), "surfaces": len(surfs),
            "deactivated": len(gone)}


def trgm_supports_jamo(conn) -> bool:
    """pg_trgm 이 호환 자모를 단어 글자로 보는지(DB locale 에 따라 다르다)."""
    r = conn.execute("SELECT show_trgm(%s) AS t", ("ㄱㅕㄹㅈㅐ",)).fetchone()
    return bool(r["t"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="용어사전 CSV 를 DB 에 적재한다.")
    ap.add_argument("csv")
    ap.add_argument("--dry-run", action="store_true", help="CSV 검사만 하고 DB 에 쓰지 않는다")
    a = ap.parse_args(argv)
    try:
        terms = load_csv(a.csv)
    except GlossaryError as e:
        print("CSV 검사 실패:\n" + str(e), file=sys.stderr)
        return 1
    if a.dry_run:
        print(f"검사 통과: 용어 {len(terms)}개, 표기 {len(surfaces_of(terms))}개")
        return 0
    from ..db import connect
    with connect() as conn:
        if not trgm_supports_jamo(conn):
            print("경고: 이 DB 의 pg_trgm 이 한글 자모를 단어 글자로 보지 않습니다. 퍼지 검색이 동작하지 않습니다"
                  "(DB locale 확인 필요).", file=sys.stderr)
        n = ingest(conn, terms)
    print(f"적재 완료: 용어 {n['terms']}개(사용 {n['active']}개), 표기 {n['surfaces']}개, 사용 중지 {n['deactivated']}개")
    return 0


if __name__ == "__main__":
    sys.exit(main())
