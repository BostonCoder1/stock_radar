-- SqliteRawStore commits after verifying the raw capture schema.
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS raw_ingestion_runs (
    run_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    source TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    request_json TEXT NOT NULL,
    attempt_count INTEGER NOT NULL CHECK (attempt_count >= 0),
    page_count INTEGER NOT NULL CHECK (page_count >= 0),
    status TEXT NOT NULL CHECK (status IN ('complete', 'incomplete', 'failed')),
    traversal_complete INTEGER NOT NULL CHECK (traversal_complete IN (0, 1)),
    window_verified INTEGER NOT NULL CHECK (window_verified IN (0, 1)),
    error_code TEXT,
    pending_json TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    PRIMARY KEY (run_id, request_id),
    CHECK (status <> 'complete' OR
           (traversal_complete = 1 AND window_verified = 1 AND error_code IS NULL))
);

CREATE TABLE IF NOT EXISTS raw_attempts (
    run_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
    page_json TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    inspection_json TEXT,
    response_received INTEGER NOT NULL CHECK (response_received IN (0, 1)),
    PRIMARY KEY (run_id, request_id, ordinal),
    FOREIGN KEY (run_id, request_id) REFERENCES raw_ingestion_runs
        DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE IF NOT EXISTS raw_payloads (
    raw_payload_id TEXT NOT NULL PRIMARY KEY,
    run_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    http_status INTEGER NOT NULL CHECK (http_status BETWEEN 100 AND 599),
    headers_json TEXT NOT NULL,
    body_complete INTEGER NOT NULL CHECK (body_complete IN (0, 1)),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    byte_count INTEGER NOT NULL CHECK (byte_count >= 0),
    body BLOB NOT NULL CHECK (typeof(body) = 'blob' AND length(body) = byte_count),
    UNIQUE (run_id, request_id, ordinal),
    FOREIGN KEY (run_id, request_id, ordinal) REFERENCES raw_attempts
) WITHOUT ROWID;

-- A ledger row seals its attempts and payloads at the end of the write.
CREATE TRIGGER IF NOT EXISTS raw_run_response_links BEFORE INSERT ON raw_ingestion_runs
WHEN EXISTS (
    SELECT 1 FROM raw_attempts AS attempt
    LEFT JOIN raw_payloads AS payload USING (run_id, request_id, ordinal)
    WHERE attempt.run_id = NEW.run_id AND attempt.request_id = NEW.request_id
      AND attempt.response_received <> (payload.raw_payload_id IS NOT NULL)
)
BEGIN SELECT RAISE(ABORT, 'raw attempt response linkage differs'); END;

CREATE TRIGGER IF NOT EXISTS raw_attempts_sealed BEFORE INSERT ON raw_attempts
WHEN EXISTS (SELECT 1 FROM raw_ingestion_runs
             WHERE run_id = NEW.run_id AND request_id = NEW.request_id)
BEGIN SELECT RAISE(ABORT, 'raw run is sealed'); END;
CREATE TRIGGER IF NOT EXISTS raw_payloads_sealed BEFORE INSERT ON raw_payloads
WHEN EXISTS (SELECT 1 FROM raw_ingestion_runs
             WHERE run_id = NEW.run_id AND request_id = NEW.request_id)
  OR EXISTS (SELECT 1 FROM raw_payloads WHERE raw_payload_id = NEW.raw_payload_id)
BEGIN SELECT RAISE(ABORT, 'raw run is sealed'); END;

CREATE TRIGGER IF NOT EXISTS raw_ingestion_runs_no_replace
BEFORE INSERT ON raw_ingestion_runs
WHEN EXISTS (SELECT 1 FROM raw_ingestion_runs
             WHERE run_id = NEW.run_id AND request_id = NEW.request_id)
BEGIN SELECT RAISE(ABORT, 'raw run already exists'); END;

CREATE TRIGGER IF NOT EXISTS raw_ingestion_runs_no_update
BEFORE UPDATE ON raw_ingestion_runs
BEGIN SELECT RAISE(ABORT, 'raw evidence is immutable'); END;

CREATE TRIGGER IF NOT EXISTS raw_ingestion_runs_no_delete
BEFORE DELETE ON raw_ingestion_runs
BEGIN SELECT RAISE(ABORT, 'raw evidence is immutable'); END;

CREATE TRIGGER IF NOT EXISTS raw_attempts_no_update
BEFORE UPDATE ON raw_attempts
BEGIN SELECT RAISE(ABORT, 'raw evidence is immutable'); END;

CREATE TRIGGER IF NOT EXISTS raw_attempts_no_delete
BEFORE DELETE ON raw_attempts
BEGIN SELECT RAISE(ABORT, 'raw evidence is immutable'); END;

CREATE TRIGGER IF NOT EXISTS raw_payloads_no_update
BEFORE UPDATE ON raw_payloads
BEGIN SELECT RAISE(ABORT, 'raw evidence is immutable'); END;

CREATE TRIGGER IF NOT EXISTS raw_payloads_no_delete
BEFORE DELETE ON raw_payloads
BEGIN SELECT RAISE(ABORT, 'raw evidence is immutable'); END;
