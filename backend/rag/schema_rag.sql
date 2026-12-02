-- 용어사전 기반 RAG 테이블(추가 기능). 기존 schema.sql 은 건드리지 않는다.
-- 여러 번 실행해도 안전하다(IF NOT EXISTS).
--   psql "$DATABASE_URL" -f rag/schema_rag.sql
-- 새 DB 는 docker-compose 의 03_schema_rag.sql 마운트로 처음 한 번 실행된다.

CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 용어 원본(사람이 읽고 고치는 단위). 배열은 CSV 와 같은 모양으로 둔다.
CREATE TABLE IF NOT EXISTS glossary_terms (
    term_id            SERIAL PRIMARY KEY,
    term               TEXT UNIQUE NOT NULL,
    aliases            TEXT[] NOT NULL DEFAULT '{}',
    misrecognitions    TEXT[] NOT NULL DEFAULT '{}',   -- '단계 [결제자]' 처럼 바꿀 구간을 대괄호로 표시할 수 있다
    definition         TEXT,
    related_categories TEXT[] NOT NULL DEFAULT '{}',
    example            TEXT,
    source             TEXT NOT NULL DEFAULT 'assumed' CHECK (source IN ('observed', 'assumed')),
    active             BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 검색용 표기 목록(정규화 테이블). ingest 가 glossary_terms 에서 다시 만든다.
-- 배열에 바로 trigram 색인을 걸 수 없고, 배열을 이어 붙인 보조 컬럼은 어느 표기가 걸렸는지 알 수 없어서 표기마다 한 행으로 둔다.
-- surface_norm 이 UNIQUE 라서 한 표기가 두 용어에 걸리는 충돌을 DB 가 막는다.
CREATE TABLE IF NOT EXISTS glossary_surfaces (
    surface_id    SERIAL PRIMARY KEY,
    term_id       INT NOT NULL REFERENCES glossary_terms(term_id) ON DELETE CASCADE,
    surface       TEXT NOT NULL,                 -- 대괄호를 뺀 표기
    kind          TEXT NOT NULL CHECK (kind IN ('term', 'alias', 'misrecognition')),
    prefix        TEXT NOT NULL DEFAULT '',      -- 오인식 표기에서 바꾸지 않는 앞 문맥
    core          TEXT NOT NULL,                 -- 바꿀 구간
    suffix        TEXT NOT NULL DEFAULT '',      -- 바꾸지 않는 뒤 문맥
    surface_norm  TEXT NOT NULL UNIQUE,          -- 소문자·공백 정리
    surface_jamo  TEXT NOT NULL                  -- 자모로 풀고 공백을 뺀 값(퍼지 검색용, text.jamo_key)
);

CREATE INDEX IF NOT EXISTS glossary_surfaces_jamo_trgm ON glossary_surfaces USING GIN (surface_jamo gin_trgm_ops);
CREATE INDEX IF NOT EXISTS glossary_surfaces_norm_trgm ON glossary_surfaces USING GIN (surface_norm gin_trgm_ops);
CREATE INDEX IF NOT EXISTS glossary_surfaces_term ON glossary_surfaces (term_id);
CREATE INDEX IF NOT EXISTS glossary_terms_term_trgm ON glossary_terms USING GIN (term gin_trgm_ops);
