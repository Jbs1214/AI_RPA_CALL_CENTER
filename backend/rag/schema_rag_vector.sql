-- 용어사전 임베딩(의미 검색, 선택 기능). pgvector 확장이 있는 DB 에서만 적용한다.
-- 먼저 rag/schema_rag.sql 을 적용해야 한다(glossary_terms 를 참조한다). 여러 번 실행해도 안전하다.
--   psql "$DATABASE_URL" -f rag/schema_rag_vector.sql
-- docker: compose 의 db 이미지를 pgvector/pgvector:pg16 으로 두면 새 DB 에서 04_schema_rag_vector.sql 로 처음 한 번 실행된다.
-- 차원(768)은 RAG_EMBED_DIM 과 같아야 한다. 바꾸려면 이 표를 지우고 다시 만든 뒤 --embed 로 다시 적재한다.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS glossary_embeddings (
    term_id      INT PRIMARY KEY REFERENCES glossary_terms(term_id) ON DELETE CASCADE,
    model        TEXT NOT NULL,            -- 임베딩 모델 이름. 모델이 바뀌면 다시 임베딩한다
    content_hash TEXT NOT NULL,            -- 임베딩한 글(용어·정의·별칭·예문)의 해시. 같으면 다시 부르지 않는다
    embedding    vector(768) NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 코사인 거리 색인. 지금 규모(수십 개)에서는 순차 검색과 차이가 없지만 용어가 늘어날 때를 위해 둔다
CREATE INDEX IF NOT EXISTS glossary_embeddings_hnsw ON glossary_embeddings USING hnsw (embedding vector_cosine_ops);
