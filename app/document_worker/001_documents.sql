-- 백엔드와 같은 DB를 쓴다. public을 비워 둬야 백엔드 Flyway의 첫 실행이 거절되지 않는다.
CREATE SCHEMA IF NOT EXISTS ai;
-- 스키마 없이 만들던 때의 표는 자료째 옮긴다. ai에 같은 표가 이미 있으면 여기서 실패한다.
ALTER TABLE IF EXISTS public.normalized_documents SET SCHEMA ai;
ALTER TABLE IF EXISTS public.document_company_matches SET SCHEMA ai;
ALTER TABLE IF EXISTS public.document_work SET SCHEMA ai;
ALTER TABLE IF EXISTS public.document_outbox SET SCHEMA ai;
SET search_path TO ai;

CREATE TABLE IF NOT EXISTS normalized_documents (
    normalized_id uuid PRIMARY KEY,
    source text NOT NULL,
    document_id text NOT NULL,
    document_version integer NOT NULL CHECK (document_version > 0),
    document_type text NOT NULL,
    collection_mode text CHECK (collection_mode IN ('REALTIME', 'BACKFILL')),
    processing_mode text NOT NULL CHECK (processing_mode IN ('REALTIME', 'BACKFILL')),
    normalizer_version text NOT NULL,
    body_hash char(64) NOT NULL CHECK (body_hash ~ '^[0-9a-f]{64}$'),
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, document_id, document_version, normalizer_version)
);

-- 목록과 상세에 보일 원문 정보. 이 컬럼이 생기기 전에 저장한 행은 비어 있다.
ALTER TABLE normalized_documents
    ADD COLUMN IF NOT EXISTS title text,
    ADD COLUMN IF NOT EXISTS publisher text,
    ADD COLUMN IF NOT EXISTS original_url text,
    ADD COLUMN IF NOT EXISTS published_date date,
    ADD COLUMN IF NOT EXISTS published_at timestamptz,
    ADD COLUMN IF NOT EXISTS body_text text;

-- 뉴스 기업 후보를 찾은 사전 버전과 규칙. 둘 중 하나가 바뀌면 재처리할 문서를 여기서 고른다. 공시는 비운다.
ALTER TABLE normalized_documents
    ADD COLUMN IF NOT EXISTS dictionary_version text,
    ADD COLUMN IF NOT EXISTS match_rule text;

CREATE TABLE IF NOT EXISTS document_company_matches (
    normalized_id uuid NOT NULL REFERENCES normalized_documents,
    candidate_index integer NOT NULL CHECK (candidate_index >= 0),
    status text NOT NULL CHECK (status IN ('MATCHED', 'AMBIGUOUS', 'NOT_FOUND')),
    checked_at timestamptz NOT NULL DEFAULT now(),
    stock_id bigint,
    symbol text,
    market text,
    PRIMARY KEY (normalized_id, candidate_index),
    CHECK (CASE WHEN status = 'MATCHED'
        THEN stock_id IS NOT NULL AND symbol IS NOT NULL AND market IS NOT NULL
        ELSE stock_id IS NULL AND symbol IS NULL AND market IS NULL
    END)
);

CREATE TABLE IF NOT EXISTS document_work (
    source text NOT NULL,
    document_id text NOT NULL,
    document_version integer NOT NULL CHECK (document_version > 0),
    document_type text NOT NULL,
    stage text NOT NULL,
    processor_version text NOT NULL,
    completed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source, document_id, document_version, stage, processor_version)
);

CREATE TABLE IF NOT EXISTS document_outbox (
    event_id uuid PRIMARY KEY,
    normalized_id uuid NOT NULL REFERENCES normalized_documents,
    source text NOT NULL,
    document_id text NOT NULL,
    document_version integer NOT NULL CHECK (document_version > 0),
    document_type text NOT NULL,
    event_type text NOT NULL,
    collection_mode text CHECK (collection_mode IN ('REALTIME', 'BACKFILL')),
    processing_mode text NOT NULL CHECK (processing_mode IN ('REALTIME', 'BACKFILL')),
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    UNIQUE (normalized_id, event_type)
);

CREATE INDEX IF NOT EXISTS document_outbox_pending
    ON document_outbox (processing_mode, created_at, event_id)
    WHERE published_at IS NULL;

-- 백엔드가 읽는 유일한 창구(backend docs/briefing-news.md). 컬럼을 바꾸거나 빼려면 새 이름(v2)으로 만든다.
-- 문서마다 최신 원문 버전의 가장 최근 정제본 1행. 그 행에 제목이 없으면(컬럼이 생기기 전 저장) 문서를 뺀다.
-- symbols는 식별한 종목 전부다. 직접 관련성 판정(#50) 전이라 언급만 된 종목도 들어간다.
CREATE OR REPLACE VIEW briefing_documents_v1 AS
SELECT d.normalized_id, d.source, d.document_id, d.document_version, d.document_type,
       d.publisher, d.title, d.original_url, d.published_date, d.published_at, d.body_text,
       d.result -> 'disclosure' ->> 'original_filing_id' AS original_filing_id,
       ARRAY(
           SELECT DISTINCT m.symbol FROM document_company_matches m
           WHERE m.normalized_id = d.normalized_id AND m.status = 'MATCHED'
           ORDER BY m.symbol
       ) AS symbols
FROM normalized_documents d
WHERE d.title IS NOT NULL
  -- DISTINCT ON과 달리 백엔드의 날짜·종류 조건이 표까지 내려간다.
  AND NOT EXISTS (
      SELECT 1 FROM normalized_documents newer
      WHERE newer.source = d.source AND newer.document_id = d.document_id
        AND (newer.document_version, newer.created_at, newer.normalized_id)
          > (d.document_version, d.created_at, d.normalized_id)
  );
