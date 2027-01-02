-- 문서 한 버전의 분석 결과. document_worker의 표가 있어야 만든다. 백엔드는 이 표를 읽지 않는다.
CREATE TABLE IF NOT EXISTS ai.document_analysis (
    source text NOT NULL,
    document_id text NOT NULL,
    document_version integer NOT NULL CHECK (document_version > 0),
    -- 정제 규칙이 바뀌면 같은 본문에도 정제본 행이 새로 생긴다. 본문이 같으면 다시 분석하지 않는다.
    body_hash char(64) NOT NULL,
    -- 분석 규칙·지시문·모델이 바뀌면 올린다.
    analyzer_version text NOT NULL,
    normalized_id uuid NOT NULL REFERENCES ai.normalized_documents,
    status text NOT NULL CHECK (status IN ('RUNNING', 'DONE', 'FAILED')),
    events jsonb NOT NULL DEFAULT '[]',
    rejected jsonb NOT NULL DEFAULT '[]',
    summary text,
    model text,
    input_tokens integer,
    output_tokens integer,
    error_code text,
    attempts integer NOT NULL DEFAULT 1,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    PRIMARY KEY (source, document_id, document_version, body_hash, analyzer_version)
);
