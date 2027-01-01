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
