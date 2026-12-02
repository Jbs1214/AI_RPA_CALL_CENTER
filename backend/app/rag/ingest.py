"""용어사전 CSV -> DB 적재. 멱등: 다시 돌려도 중복 없이 같은 상태가 된다.

    python -m app.rag.ingest rag/glossary_seed.csv            # 적재
    python -m app.rag.ingest rag/glossary_seed.csv --dry-run  # 검사만
    python -m app.rag.ingest rag/glossary_seed.csv --embed    # 적재 + 용어 임베딩(의미 검색, RAG_EMBED_* 필요)

- 용어는 term 기준으로 넣거나 고친다(term_id 유지). 내용이 같으면 updated_at 도 바꾸지 않는다.
- CSV 에서 빠진 용어는 지우지 않고 active=false 로 둔다.
- 검색용 표기(glossary_surfaces)는 한 트랜잭션 안에서 모두 지우고 다시 만든다.
- 먼저 rag/schema_rag.sql 을 적용해야 한다. --embed 는 rag/schema_rag_vector.sql(pgvector)도 필요하다.
- 임베딩은 내용(용어·정의·별칭·예문)과 모델·차원의 해시가 바뀐 용어만 다시 만든다. 사용 중지된 용어의 임베딩은 지운다.
"""
import argparse
import sys

from .embedder import Embedder, EmbedUnavailable, content_hash, doc_text, get_embedder, to_pgvector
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


def embed_terms(conn, embedder: Embedder, terms: list[Term]) -> dict:
    """ingest() 뒤에 부른다(term_id 가 DB 값이어야 한다)."""
    if conn.execute("SELECT to_regclass('glossary_embeddings') AS t").fetchone()["t"] is None:
        raise GlossaryError("glossary_embeddings 테이블이 없습니다. rag/schema_rag_vector.sql 을 먼저 적용하세요.")
    col = conn.execute("SELECT atttypmod AS d FROM pg_attribute WHERE attrelid = 'glossary_embeddings'::regclass "
                       "AND attname = 'embedding'").fetchone()["d"]
    if col != embedder.dim:
        raise GlossaryError(f"임베딩 차원이 맞지 않습니다: 테이블 {col}, 설정 {embedder.dim}")
    have = {r["term_id"]: r["content_hash"] for r in
            conn.execute("SELECT term_id, content_hash FROM glossary_embeddings").fetchall()}
    todo = []
    for t in terms:
        if not t.active:
            continue
        text = doc_text(t.term, t.definition, t.aliases, t.example)
        h = content_hash(embedder.model, embedder.dim, text)
        if have.get(t.term_id) != h:
            todo.append((t.term_id, h, text))
    vecs = embedder.embed_documents([x[2] for x in todo]) if todo else []
    for (tid, h, _), v in zip(todo, vecs):
        conn.execute("INSERT INTO glossary_embeddings (term_id, model, content_hash, embedding) "
                     "VALUES (%s, %s, %s, %s::vector) ON CONFLICT (term_id) DO UPDATE SET model = EXCLUDED.model, "
                     "content_hash = EXCLUDED.content_hash, embedding = EXCLUDED.embedding, updated_at = now()",
                     (tid, embedder.model, h, to_pgvector(v)))
    gone = conn.execute("DELETE FROM glossary_embeddings e USING glossary_terms t "
                        "WHERE e.term_id = t.term_id AND NOT t.active RETURNING e.term_id").fetchall()
    return {"embedded": len(todo), "kept": sum(t.active for t in terms) - len(todo), "removed": len(gone)}


def trgm_supports_jamo(conn) -> bool:
    """pg_trgm 이 호환 자모를 단어 글자로 보는지(DB locale 에 따라 다르다)."""
    r = conn.execute("SELECT show_trgm(%s) AS t", ("ㄱㅕㄹㅈㅐ",)).fetchone()
    return bool(r["t"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="용어사전 CSV 를 DB 에 적재한다.")
    ap.add_argument("csv")
    ap.add_argument("--dry-run", action="store_true", help="CSV 검사만 하고 DB 에 쓰지 않는다")
    ap.add_argument("--embed", action="store_true", help="용어 임베딩도 만든다(RAG_EMBED_ENABLED, RAG_EMBED_API_KEY 필요)")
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
        if a.embed:
            emb = get_embedder()
            if emb is None:
                print("임베딩 건너뜀: RAG_EMBED_ENABLED=true 와 RAG_EMBED_API_KEY 가 필요합니다.", file=sys.stderr)
                return 1
            try:
                e = embed_terms(conn, emb, terms)
            except (GlossaryError, EmbedUnavailable) as err:
                print(f"임베딩 실패: {err}", file=sys.stderr)
                raise SystemExit(1)                     # 연결을 되돌려 용어 적재도 함께 취소한다
            print(f"임베딩 완료: 새로 만듦 {e['embedded']}개, 그대로 {e['kept']}개, 지움 {e['removed']}개 ({emb.model}, {emb.dim}차원)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
