# Historical research methodology

Stock Radar uses the original `data/stock_radar.sqlite`; private captures,
backups and credentials are local inputs, excluded from the public package.
The ten prepared research tickers are AAPL, AMZN, CAT, COST, JPM, MSFT, NEE,
PG, SPY and UNH.
## Availability and identity

Research metadata is separate from canonical certification. Explicit research
mode accepts PIT_VERIFIED and PIT_ASSUMED only with resolved verified or
research-assumed identity and `available_at <= decision_timestamp`. Unknown,
future and conflicting evidence is rejected. Strict mode retains independently
verified canonical evidence requirements; annotations do not upgrade it.
Executions are labeled `HISTORICAL_RESEARCH_ASSUMED_PIT`.

The `academic-next-session-v1` assumption assigns the next declared research
session at 09:30 America/New_York after a price session or financial filing /
acceptance date. Weekends, the policy's enumerated holidays and IANA daylight
saving offsets apply. The policy has finite calendar coverage; it is not
publication certification or an exchange-calendar service. Historical identity
continuity from captured reference mappings is explicitly assumed where no
independent effective-date evidence exists. Original values and provenance
remain authoritative.

## Financial selection and computation

Issuer, concept, unit, reporting basis and reporting period identify comparable
facts. Availability cutoffs and half-open revision intervals select versions;
later amendments cannot appear in earlier snapshots. Instant facts may omit
period start. Different concepts sharing dates are independent observations.
Supplemental share facts preserve captured SEC source links. SPY is an ETF,
not a corporation subject to EPS requirements. Missing corporate facts remain
missing rather than synthesized.

Readback, calculations and eligibility live in ingestion persistence/policy
modules. Agent tools enforce source checks and role access. Returns and other
implemented indicators are calculated in Python from actual stored unadjusted
prices; insufficient data remains unavailable. Historical decisions are frozen
before separate evaluation accesses subsequent stored observations. Scripted
interpretation is labeled and does not represent live model inference.

## Controlled experiments and limitations

E1–E4 controlled fixtures are synthetic architectural comparisons, separate
from historical execution. Preserve their original recorded outcomes and audit
digests. `make experiments` writes new reproductions and a static report into
ignored local output. Those outputs must not overwrite original evidence.
Assumed availability, incomplete issuer histories, unadjusted prices and small
scenario samples constrain conclusions. Simulated outcomes are not investment
performance or personalized financial advice. Run-scoped workflow state is
not persistent learning.
