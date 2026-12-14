-- Deterministic write-time fiscal derivations for canonical SEC projections.
WITH focus_candidates AS (
    SELECT s.issuer_cik, s.report_date, f.fiscal_year, f.fiscal_period,
           ((s.form_type IN ('10-K', '10-K/A') AND f.fiscal_period = 'FY')
            OR (s.form_type IN ('10-Q', '10-Q/A') AND f.fiscal_period IN ('Q1', 'Q2', 'Q3'))) AS compatible
    FROM sec_filings AS s
    JOIN financial_facts AS f ON f.filing_observation_id = s.observation_id
    WHERE (:issuer IS NULL OR f.issuer_cik = :issuer)
      AND f.period_end = s.report_date
      AND f.fiscal_year IS NOT NULL AND f.fiscal_period IS NOT NULL
), focus_dates AS (
    SELECT issuer_cik, report_date, min(fiscal_year) AS fy, min(fiscal_period) AS fp
    FROM focus_candidates
    GROUP BY issuer_cik, report_date
    HAVING count(DISTINCT fiscal_year || ':' || fiscal_period) = 1 AND min(compatible) = 1
), fiscal_ends AS (
    SELECT issuer_cik, fy, fp, min(report_date) AS report_date
    FROM focus_dates
    GROUP BY issuer_cik, fy, fp
    HAVING count(DISTINCT report_date) = 1
), annual_starts AS (
    -- Current annual disclosures supply an exact start for 52/53-week and
    -- month-end filers. Short periods and conflicting starts confer no anchor.
    SELECT e.issuer_cik, e.fy, min(f.period_start) AS period_start,
           count(DISTINCT f.period_start) AS starts
    FROM fiscal_ends AS e
    JOIN sec_filings AS s ON s.issuer_cik = e.issuer_cik AND s.report_date = e.report_date
    JOIN financial_facts AS f ON f.filing_observation_id = s.observation_id
    WHERE e.fp = 'FY' AND s.form_type IN ('10-K', '10-K/A')
      AND f.period_end = e.report_date AND f.fiscal_year = e.fy AND f.fiscal_period = 'FY'
      AND julianday(f.period_end) - julianday(f.period_start) BETWEEN 350 AND 380
    GROUP BY e.issuer_cik, e.fy
), period_bounds AS (
    SELECT e.issuer_cik, e.fy, e.fp, e.report_date,
           CASE WHEN a.starts > 1 THEN NULL
                WHEN a.period_start IS NOT NULL AND p.report_date IS NOT NULL
                     AND a.period_start <> date(p.report_date, '+1 day') THEN NULL
                ELSE coalesce(a.period_start, date(p.report_date, '+1 day')) END AS fy_start,
           date(q.report_date, '+1 day') AS quarter_start
    FROM fiscal_ends AS e
    LEFT JOIN annual_starts AS a ON a.issuer_cik = e.issuer_cik AND a.fy = e.fy
    LEFT JOIN fiscal_ends AS p ON p.issuer_cik = e.issuer_cik AND p.fy = e.fy - 1 AND p.fp = 'FY'
    LEFT JOIN fiscal_ends AS q ON q.issuer_cik = e.issuer_cik AND q.fy = e.fy
      AND q.fp = CASE e.fp WHEN 'Q2' THEN 'Q1' WHEN 'Q3' THEN 'Q2' END
), classified AS (
    SELECT f.observation_id, f.period_end, b.fy, b.fp,
           s.report_date AS source_report_date,
           CASE WHEN f.period_kind = 'instant' THEN 'instant'
                WHEN b.fp = 'FY' AND f.period_start = b.fy_start THEN 'annual'
                WHEN b.fp = 'Q1' AND f.period_start = b.fy_start THEN 'quarter'
                WHEN b.fp IN ('Q2', 'Q3') AND f.period_start = b.quarter_start
                     AND (b.fy_start IS NULL OR b.fy_start < b.quarter_start) THEN 'quarter'
                WHEN b.fp IN ('Q2', 'Q3') AND f.period_start = b.fy_start
                     AND (b.quarter_start IS NULL OR b.fy_start < b.quarter_start) THEN 'ytd'
                ELSE 'unresolved' END AS period_type
    FROM financial_facts AS f
    LEFT JOIN period_bounds AS b ON b.issuer_cik = f.issuer_cik AND b.report_date = f.period_end
    LEFT JOIN sec_filings AS s ON s.observation_id = f.filing_observation_id
), derived AS (
    SELECT observation_id, period_type, source_report_date,
           CASE WHEN period_type <> 'unresolved' THEN fy END AS observation_fy,
           CASE WHEN period_type <> 'unresolved' THEN fp END AS observation_fp,
           CASE WHEN fy IS NOT NULL AND period_type <> 'unresolved' THEN 'verified'
                ELSE 'unresolved' END AS fiscal_status,
           CASE WHEN source_report_date = period_end THEN 'current'
                WHEN source_report_date > period_end THEN 'comparative'
                ELSE 'unresolved' END AS filing_relation
    FROM classified
)
UPDATE financial_facts AS f
SET (observation_fy, observation_fp, fiscal_status, period_type, filing_relation, source_report_date) =
    (d.observation_fy, d.observation_fp, d.fiscal_status, d.period_type, d.filing_relation, d.source_report_date)
FROM derived AS d
WHERE f.observation_id = d.observation_id
  AND (:issuer IS NULL OR f.issuer_cik = :issuer)
  AND (f.observation_fy, f.observation_fp, f.fiscal_status, f.period_type, f.filing_relation, f.source_report_date)
     IS NOT
      (d.observation_fy, d.observation_fp, d.fiscal_status, d.period_type, d.filing_relation, d.source_report_date);
