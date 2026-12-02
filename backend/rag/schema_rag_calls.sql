-- 과거 통화 임베딩(챗봇 과거 통화 검색 RAG, 선택 기능). pgvector 확장이 있는 DB 에서만 적용한다.
-- calls 표(schema.sql)를 참조한다. calls 표 자체는 고치지 않는다. 여러 번 실행해도 안전하다.
--   psql "$DATABASE_URL" -f rag/schema_rag_calls.sql
-- 채우기: python -m app.rag.call_index (완료된 통화만, 내용이 같으면 다시 부르지 않는다)
-- 차원(768)은 RAG_EMBED_DIM 과 같아야 한다.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS call_embeddings (
    call_id      TEXT PRIMARY KEY REFERENCES calls(call_id) ON DELETE CASCADE,
    model        TEXT NOT NULL,            -- 임베딩 모델 이름. 검색은 같은 모델로 만든 것만 쓴다
    content_hash TEXT NOT NULL,            -- 임베딩한 글(유형·고객 문의·조치)의 해시. 같으면 다시 부르지 않는다
    embedding    vector(768) NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 코사인 거리 색인. 통화가 수천 건 이상으로 늘어도 전부 비교하지 않고 찾는다
CREATE INDEX IF NOT EXISTS call_embeddings_hnsw ON call_embeddings USING hnsw (embedding vector_cosine_ops);
