-- Review store (PostgreSQL 14+). Apply with `python -m app.stock_review migrate`.
-- Everything lives in its own schema, so it can share a server without touching other tables.
-- Three kinds of records stay apart:
--   observed facts (documents, candidates, candidate_details)
--   rule output    (predictions)
--   human answers  (reviews, document_reviews), appended and never edited

CREATE SCHEMA IF NOT EXISTS stock_review;
SET LOCAL search_path TO stock_review;

CREATE TABLE IF NOT EXISTS documents (
    normalized_id text PRIMARY KEY,
    source text NOT NULL,
    document_id text NOT NULL,
    document_version integer NOT NULL CHECK (document_version > 0),
    normalizer_version text NOT NULL,
    body_hash text NOT NULL,
    dictionary_version text,
    event_group text,
    permitted boolean,
    publisher text NOT NULL,
    title text NOT NULL,
    published_at text NOT NULL,  -- as received, because datasets and review files repeat it
    blocks jsonb NOT NULL,       -- array of normalized block texts
    digest text NOT NULL,        -- detects a different document under the same normalized_id
    collected_at timestamptz NOT NULL,
    UNIQUE (source, document_id, document_version, normalizer_version)
);

CREATE TABLE IF NOT EXISTS candidates (
    normalized_id text NOT NULL REFERENCES documents,
    candidate_index integer NOT NULL CHECK (candidate_index >= 0),
    surface text NOT NULL,
    block_index integer NOT NULL CHECK (block_index >= 0),
    PRIMARY KEY (normalized_id, candidate_index)
);

-- No foreign key: details and predictions may arrive before their document.
CREATE TABLE IF NOT EXISTS candidate_details (
    normalized_id text NOT NULL,
    candidate_index integer NOT NULL CHECK (candidate_index >= 0),
    digest text NOT NULL,
    detail jsonb NOT NULL,
    received_at timestamptz NOT NULL,
    PRIMARY KEY (normalized_id, candidate_index, digest)
);

-- Two different values for one rule version are both kept and reported as a conflict.
CREATE TABLE IF NOT EXISTS predictions (
    normalized_id text NOT NULL,
    candidate_index integer NOT NULL CHECK (candidate_index >= 0),
    rule_version text NOT NULL,
    predicted text NOT NULL CHECK (predicted IN ('DIRECT', 'INDIRECT', 'MENTION', 'UNRELATED', 'DEFERRED')),
    reason text,
    predicted_at text,
    received_at timestamptz NOT NULL,
    PRIMARY KEY (normalized_id, candidate_index, rule_version, predicted)
);

-- A correction points at the review it replaces. UNIQUE(supersedes) and the partial index
-- keep one straight history per target.
CREATE TABLE IF NOT EXISTS reviews (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_id text NOT NULL UNIQUE,
    normalized_id text NOT NULL REFERENCES documents,
    target text NOT NULL,      -- 'auto:<candidate_index>' or 'manual:<manual_candidate_id>'
    decision text NOT NULL CHECK (decision IN ('CONFIRMED', 'DEFERRED', 'RETRACTED')),
    label text CHECK (label IN ('DIRECT', 'INDIRECT', 'MENTION', 'UNRELATED')),
    reason text NOT NULL,
    reviewer text,
    stock jsonb,               -- snapshot of the stock the reviewer judged
    evidence jsonb NOT NULL,   -- snapshot of the mention the reviewer judged
    supersedes text UNIQUE REFERENCES reviews (review_id),
    digest text NOT NULL,
    recorded_at timestamptz NOT NULL,
    CHECK ((decision = 'CONFIRMED') = (label IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS reviews_one_root ON reviews (normalized_id, target) WHERE supersedes IS NULL;
CREATE INDEX IF NOT EXISTS reviews_by_document ON reviews (normalized_id, target);

CREATE TABLE IF NOT EXISTS document_reviews (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_id text NOT NULL UNIQUE,
    normalized_id text NOT NULL REFERENCES documents,
    complete boolean NOT NULL,
    event_group text,
    note text,
    reviewer text,
    supersedes text UNIQUE REFERENCES document_reviews (review_id),
    digest text NOT NULL,
    recorded_at timestamptz NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS document_reviews_one_root
    ON document_reviews (normalized_id) WHERE supersedes IS NULL;
CREATE INDEX IF NOT EXISTS document_reviews_by_document ON document_reviews (normalized_id);

CREATE TABLE IF NOT EXISTS permissions (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope text NOT NULL CHECK (scope IN ('document', 'publisher', 'source')),
    value text NOT NULL,
    allowed boolean NOT NULL,
    basis text NOT NULL,
    recorded_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    source_name text PRIMARY KEY,
    created_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS retries (
    normalized_id text PRIMARY KEY,
    reason text NOT NULL,
    recorded_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS samples (
    sample_id text PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('RANDOM', 'TARGETED')),
    size integer NOT NULL,
    seed bigint NOT NULL,
    population integer NOT NULL,
    created_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS sample_members (
    sample_id text NOT NULL REFERENCES samples,
    position integer NOT NULL,
    normalized_id text NOT NULL REFERENCES documents,
    stratum text NOT NULL,
    PRIMARY KEY (sample_id, position),
    UNIQUE (sample_id, normalized_id)
);

-- A dataset version is a stored snapshot, so later corrections do not change it.
CREATE TABLE IF NOT EXISTS datasets (
    version text PRIMARY KEY,
    params jsonb NOT NULL,
    manifest jsonb NOT NULL,
    created_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS dataset_rows (
    version text NOT NULL REFERENCES datasets,
    split text NOT NULL CHECK (split IN ('train', 'validation', 'test')),
    position integer NOT NULL,
    normalized_id text NOT NULL REFERENCES documents,
    record jsonb NOT NULL,
    PRIMARY KEY (version, split, position)
);

CREATE OR REPLACE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'restrict_violation';
END
$$;

CREATE OR REPLACE TRIGGER reviews_append_only BEFORE UPDATE OR DELETE ON reviews
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE OR REPLACE TRIGGER reviews_no_truncate BEFORE TRUNCATE ON reviews
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();
CREATE OR REPLACE TRIGGER document_reviews_append_only BEFORE UPDATE OR DELETE ON document_reviews
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE OR REPLACE TRIGGER document_reviews_no_truncate BEFORE TRUNCATE ON document_reviews
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();
CREATE OR REPLACE TRIGGER predictions_append_only BEFORE UPDATE OR DELETE ON predictions
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE OR REPLACE TRIGGER predictions_no_truncate BEFORE TRUNCATE ON predictions
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();
