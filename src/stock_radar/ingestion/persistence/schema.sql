CREATE TABLE IF NOT EXISTS canonical_revisions (
    revision_id TEXT PRIMARY KEY NOT NULL,
    record_type TEXT NOT NULL CHECK (record_type IN
        ('price_bar', 'financial_fact', 'filing_record', 'security_master')),
    source_namespace TEXT NOT NULL,
    source_record_key TEXT NOT NULL,
    source_revision_fingerprint TEXT NOT NULL,
    schema_version INTEGER NOT NULL CHECK (schema_version > 0),
    UNIQUE (record_type, source_namespace, source_record_key,
            source_revision_fingerprint, schema_version)
);

CREATE TABLE IF NOT EXISTS canonical_observations (
    observation_id TEXT PRIMARY KEY NOT NULL,
    revision_id TEXT NOT NULL REFERENCES canonical_revisions,
    observation_key TEXT NOT NULL,
    raw_payload_id TEXT REFERENCES raw_payloads,
    observation_json TEXT NOT NULL,
    UNIQUE (revision_id, observation_key)
);

CREATE TABLE IF NOT EXISTS canonical_write_audit (
    write_id TEXT PRIMARY KEY NOT NULL,
    input_digest TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    assessment_ids_json TEXT NOT NULL,
    quarantine_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canonical_assessments (
    assessment_id TEXT PRIMARY KEY NOT NULL,
    observation_id TEXT NOT NULL REFERENCES canonical_observations,
    first_write_id TEXT NOT NULL REFERENCES canonical_write_audit
        DEFERRABLE INITIALLY DEFERRED,
    assessment_key TEXT NOT NULL,
    quality_classification TEXT NOT NULL CHECK (quality_classification = 'pit_unknown'),
    pit_classification TEXT NOT NULL CHECK (pit_classification = 'pit_unknown'),
    available_at TEXT CHECK (available_at IS NULL),
    assessment_json TEXT NOT NULL,
    UNIQUE (observation_id, assessment_key)
);

CREATE TRIGGER IF NOT EXISTS canonical_observations_require_capture
BEFORE INSERT ON canonical_observations
WHEN (SELECT record_type FROM canonical_revisions
      WHERE revision_id = NEW.revision_id) <> 'security_master'
 AND NEW.raw_payload_id IS NULL
BEGIN SELECT RAISE(ABORT, 'canonical raw payload required'); END;

CREATE TRIGGER IF NOT EXISTS canonical_revisions_no_update
BEFORE UPDATE ON canonical_revisions
BEGIN SELECT RAISE(ABORT, 'canonical history is immutable'); END;
CREATE TRIGGER IF NOT EXISTS canonical_revisions_no_delete
BEFORE DELETE ON canonical_revisions
BEGIN SELECT RAISE(ABORT, 'canonical history is immutable'); END;

CREATE TRIGGER IF NOT EXISTS canonical_observations_no_update
BEFORE UPDATE ON canonical_observations
BEGIN SELECT RAISE(ABORT, 'canonical history is immutable'); END;
CREATE TRIGGER IF NOT EXISTS canonical_observations_no_delete
BEFORE DELETE ON canonical_observations
BEGIN SELECT RAISE(ABORT, 'canonical history is immutable'); END;

CREATE TRIGGER IF NOT EXISTS canonical_assessments_no_update
BEFORE UPDATE ON canonical_assessments
BEGIN SELECT RAISE(ABORT, 'canonical history is immutable'); END;
CREATE TRIGGER IF NOT EXISTS canonical_assessments_no_delete
BEFORE DELETE ON canonical_assessments
BEGIN SELECT RAISE(ABORT, 'canonical history is immutable'); END;

CREATE TRIGGER IF NOT EXISTS canonical_write_audit_no_update
BEFORE UPDATE ON canonical_write_audit
BEGIN SELECT RAISE(ABORT, 'canonical history is immutable'); END;
CREATE TRIGGER IF NOT EXISTS canonical_write_audit_no_delete
BEFORE DELETE ON canonical_write_audit
BEGIN SELECT RAISE(ABORT, 'canonical history is immutable'); END;

-- Guard replacement even if a different connection disables recursive triggers.
CREATE TRIGGER IF NOT EXISTS canonical_revisions_no_replace
BEFORE INSERT ON canonical_revisions WHEN EXISTS (
    SELECT 1 FROM canonical_revisions WHERE revision_id = NEW.revision_id
    OR (record_type, source_namespace, source_record_key,
        source_revision_fingerprint, schema_version) =
       (NEW.record_type, NEW.source_namespace, NEW.source_record_key,
        NEW.source_revision_fingerprint, NEW.schema_version)
)
BEGIN SELECT RAISE(ABORT, 'canonical revision already exists'); END;
CREATE TRIGGER IF NOT EXISTS canonical_observations_no_replace
BEFORE INSERT ON canonical_observations WHEN EXISTS (
    SELECT 1 FROM canonical_observations WHERE observation_id = NEW.observation_id
    OR (revision_id, observation_key) = (NEW.revision_id, NEW.observation_key)
)
BEGIN SELECT RAISE(ABORT, 'canonical observation already exists'); END;
CREATE TRIGGER IF NOT EXISTS canonical_assessments_no_replace
BEFORE INSERT ON canonical_assessments WHEN EXISTS (
    SELECT 1 FROM canonical_assessments WHERE assessment_id = NEW.assessment_id
    OR (observation_id, assessment_key) = (NEW.observation_id, NEW.assessment_key)
)
BEGIN SELECT RAISE(ABORT, 'canonical assessment already exists'); END;
CREATE TRIGGER IF NOT EXISTS canonical_write_audit_no_replace
BEFORE INSERT ON canonical_write_audit WHEN EXISTS (
    SELECT 1 FROM canonical_write_audit WHERE write_id = NEW.write_id
)
BEGIN SELECT RAISE(ABORT, 'canonical write already exists'); END;

CREATE TABLE IF NOT EXISTS sec_filings (
    observation_id TEXT PRIMARY KEY NOT NULL REFERENCES canonical_observations(observation_id),
    revision_id TEXT NOT NULL REFERENCES canonical_revisions(revision_id),
    raw_payload_id TEXT NOT NULL REFERENCES raw_payloads(raw_payload_id),
    source_record_key TEXT NOT NULL,
    source_revision_fingerprint TEXT NOT NULL,
    pit_status TEXT NOT NULL CHECK (pit_status = 'pit_unknown'),
    available_at TEXT CHECK (available_at IS NULL),
    issuer_cik TEXT NOT NULL CHECK (length(issuer_cik) = 10 AND issuer_cik NOT GLOB '*[^0-9]*' AND issuer_cik <> '0000000000'),
    accession_number TEXT NOT NULL CHECK (accession_number GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9]'),
    form_type TEXT NOT NULL,
    filing_date TEXT NOT NULL CHECK (date(filing_date, '+0 days') IS filing_date),
    report_date TEXT CHECK (date(report_date, '+0 days') IS report_date),
    primary_document TEXT,
    document_url TEXT,
    UNIQUE (observation_id, issuer_cik, accession_number, form_type, filing_date)
);

CREATE TABLE IF NOT EXISTS financial_facts (
    observation_id TEXT PRIMARY KEY NOT NULL REFERENCES canonical_observations(observation_id),
    revision_id TEXT NOT NULL REFERENCES canonical_revisions(revision_id),
    raw_payload_id TEXT NOT NULL REFERENCES raw_payloads(raw_payload_id),
    source_record_key TEXT NOT NULL,
    source_revision_fingerprint TEXT NOT NULL,
    pit_status TEXT NOT NULL CHECK (pit_status = 'pit_unknown'),
    available_at TEXT CHECK (available_at IS NULL),
    issuer_cik TEXT NOT NULL CHECK (length(issuer_cik) = 10 AND issuer_cik NOT GLOB '*[^0-9]*' AND issuer_cik <> '0000000000'),
    accession_number TEXT NOT NULL CHECK (accession_number GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9]'),
    form_type TEXT NOT NULL,
    filing_date TEXT NOT NULL CHECK (date(filing_date, '+0 days') IS filing_date),
    security_id TEXT,
    taxonomy TEXT NOT NULL,
    concept TEXT NOT NULL,
    canonical_metric TEXT,
    value TEXT NOT NULL CHECK (typeof(value) = 'text' AND length(value) > 0),
    unit TEXT NOT NULL,
    fiscal_year INTEGER,
    fiscal_period TEXT,
    period_kind TEXT NOT NULL CHECK (period_kind IN ('instant', 'duration')),
    period_start TEXT CHECK (date(period_start, '+0 days') IS period_start),
    period_end TEXT NOT NULL CHECK (date(period_end, '+0 days') IS period_end),
    source_frame TEXT,
    filing_observation_id TEXT,
    CHECK ((period_kind = 'instant' AND period_start IS NULL) OR
           (period_kind = 'duration' AND period_start IS NOT NULL AND period_start <= period_end)),
    FOREIGN KEY (filing_observation_id, issuer_cik, accession_number, form_type, filing_date)
        REFERENCES sec_filings(observation_id, issuer_cik, accession_number, form_type, filing_date)
);

CREATE INDEX IF NOT EXISTS sec_filings_issuer_date
    ON sec_filings(issuer_cik, filing_date);
CREATE INDEX IF NOT EXISTS sec_filings_issuer_accession
    ON sec_filings(issuer_cik, accession_number);
CREATE INDEX IF NOT EXISTS financial_facts_issuer_concept_period
    ON financial_facts(issuer_cik, concept, period_end);
CREATE INDEX IF NOT EXISTS financial_facts_issuer_metric_period
    ON financial_facts(issuer_cik, canonical_metric, period_end);
CREATE INDEX IF NOT EXISTS financial_facts_issuer_fiscal_period
    ON financial_facts(issuer_cik, fiscal_year, fiscal_period);
CREATE INDEX IF NOT EXISTS financial_facts_issuer_accession
    ON financial_facts(issuer_cik, accession_number);
