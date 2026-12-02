"""완료된 통화의 요약을 임베딩해 call_embeddings 에 넣는다(챗봇 과거 통화 검색용). 멱등.

    python -m app.rag.call_index             # 바뀐 통화만 임베딩
    python -m app.rag.call_index --dry-run   # 할 일만 센다(임베딩 API 를 부르지 않는다)

- 대상: status='DONE' 이고 고객 문의 요지(customer_question)가 있는 통화.
- 임베딩하는 글: 유형, 고객 문의 요지, 조치 내용(call_search.call_doc). 대화 원문, 고객사, 전화번호, 담당자는 넣지 않는다.
  저장 때 이미 마스킹된 칸이지만 한 번 더 mask_text 를 거친다.
- 글·모델·차원의 해시가 같으면 다시 부르지 않는다. 완료 상태가 아니게 된 통화의 임베딩은 지운다
  (통화가 지워지면 외래 키로 같이 지워진다).
- 쓰는 표는 call_embeddings 하나뿐이다. calls 는 읽기만 한다.
"""
import argparse
import sys

from .call_search import call_doc
from .embedder import Embedder, EmbedUnavailable, content_hash, get_embedder, to_pgvector


class CallIndexError(Exception):
    pass


def _check_table(conn, dim: int) -> None:
    if conn.execute("SELECT to_regclass('call_embeddings') AS t").fetchone()["t"] is None:
        raise CallIndexError("call_embeddings 테이블이 없습니다. rag/schema_rag_calls.sql 을 먼저 적용하세요.")
    col = conn.execute("SELECT atttypmod AS d FROM pg_attribute WHERE attrelid = 'call_embeddings'::regclass "
                       "AND attname = 'embedding'").fetchone()["d"]
    if col != dim:
        raise CallIndexError(f"임베딩 차원이 맞지 않습니다: 테이블 {col}, 설정 {dim}")


def plan(conn, model: str, dim: int) -> tuple[list[tuple[str, str, str]], int]:
    """([(call_id, 해시, 글)] 새로 만들 것, 그대로 둘 수)."""
    have = {r["call_id"]: r["content_hash"] for r in
            conn.execute("SELECT call_id, content_hash FROM call_embeddings").fetchall()}
    rows = conn.execute("SELECT call_id, category, customer_question, action_taken FROM calls "
                        "WHERE status = 'DONE' AND customer_question IS NOT NULL ORDER BY call_id").fetchall()
    todo, kept = [], 0
    for r in rows:
        text = call_doc(r["category"], r["customer_question"], r["action_taken"])
        h = content_hash(model, dim, text)
        if have.get(r["call_id"]) == h:
            kept += 1
        else:
            todo.append((r["call_id"], h, text))
    return todo, kept


def index_calls(conn, embedder: Embedder) -> dict:
    """conn 은 app.db.connect() 로 연 연결(끝나면 커밋된다)."""
    _check_table(conn, embedder.dim)
    todo, kept = plan(conn, embedder.model, embedder.dim)
    vecs = embedder.embed_documents([x[2] for x in todo]) if todo else []
    for (cid, h, _), v in zip(todo, vecs):
        conn.execute("INSERT INTO call_embeddings (call_id, model, content_hash, embedding) "
                     "VALUES (%s, %s, %s, %s::vector) ON CONFLICT (call_id) DO UPDATE SET model = EXCLUDED.model, "
                     "content_hash = EXCLUDED.content_hash, embedding = EXCLUDED.embedding, updated_at = now()",
                     (cid, embedder.model, h, to_pgvector(v)))
    gone = conn.execute("DELETE FROM call_embeddings e USING calls c WHERE e.call_id = c.call_id "
                        "AND (c.status <> 'DONE' OR c.customer_question IS NULL) RETURNING e.call_id").fetchall()
    return {"embedded": len(todo), "kept": kept, "removed": len(gone)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="완료된 통화 요약을 임베딩한다(챗봇 과거 통화 검색).")
    ap.add_argument("--dry-run", action="store_true", help="새로 임베딩할 통화 수만 센다")
    a = ap.parse_args(argv)
    from .. import config
    from ..db import connect
    with connect() as conn:
        if a.dry_run:
            _check_table(conn, config.RAG_EMBED_DIM)
            todo, kept = plan(conn, config.RAG_EMBED_MODEL, config.RAG_EMBED_DIM)
            print(f"새로 임베딩할 통화 {len(todo)}건, 그대로 {kept}건 ({config.RAG_EMBED_MODEL})")
            return 0
        emb = get_embedder()
        if emb is None:
            print("임베딩 건너뜀: RAG_EMBED_ENABLED=true 와 RAG_EMBED_API_KEY 가 필요합니다.", file=sys.stderr)
            return 1
        try:
            n = index_calls(conn, emb)
        except (CallIndexError, EmbedUnavailable) as err:
            print(f"색인 실패: {err}", file=sys.stderr)
            raise SystemExit(1)
        print(f"색인 완료: 새로 만듦 {n['embedded']}건, 그대로 {n['kept']}건, 지움 {n['removed']}건 "
              f"({emb.model}, {emb.dim}차원)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
