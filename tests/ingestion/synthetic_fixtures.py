"""Synthetic offline calendar/archive fixtures, never historical certification."""

from datetime import date, timedelta, time, datetime, timezone
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from dataclasses import replace

from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)
from stock_radar.ingestion.price_session_coverage import (
    CalendarApproval,
    CalendarArtifact,
    load_sessions,
)
from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw

_TEMP = TemporaryDirectory(prefix="stock-radar-synthetic-test-")
ROOT = Path(_TEMP.name)
HOLIDAYS = set(
    map(
        date.fromisoformat,
        """2025-12-25 2026-01-01 2026-01-19 2026-02-16 2026-04-03 2026-05-25 2026-06-19 2026-07-03 2026-09-07 2026-11-26 2026-12-25""".split(),
    )
)


def artifact(path: Path, content: str) -> CalendarArtifact:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return CalendarArtifact(path, sha256(content.encode()).hexdigest())


@lru_cache
def calendar(mic: str, start: date, end: date) -> CalendarApproval:
    folder = ROOT / f"{mic}-{start}-{end}"
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    sessions = [d for d in days if d.weekday() < 5 and d not in HOLIDAYS]
    dates = artifact(
        folder / "sessions.txt", "".join(f"{d}\n" for d in sessions)
    )
    exceptions = "session_date,status,regular_close_eastern\n"
    for day in days:
        if day in HOLIDAYS:
            exceptions += f"{day},closed,\n"
        elif day.isoformat() in (
            "2025-11-28",
            "2025-12-24",
            "2026-11-27",
            "2026-12-24",
        ):
            exceptions += f"{day},early_close,13:00:00\n"
    host = "www.nasdaqtrader.com" if mic == "XNAS" else "www.nyse.com"
    source = artifact(
        folder / "sources.tsv",
        f"source_url\tclassification\nhttps://{host}/SYNTHETIC_TEST_FIXTURE\tsynthetic_not_verified\n",
    )
    return CalendarApproval(
        mic,
        "synthetic-test-v1",
        start,
        end,
        dates,
        artifact(folder / "exceptions.csv", exceptions),
        source,
    )


@lru_cache
def archive(symbol: str) -> Path:
    path = ROOT / symbol / "raw.sqlite"
    path.parent.mkdir(exist_ok=True)
    start, end = date(2025, 12, 1), date(2026, 11, 30)
    days = [s.day for s in load_sessions(calendar("XNAS", start, end))]
    seed = validated_request()
    request = replace(
        seed.request, start_date=start, end_date=end, symbols=(symbol,)
    )
    response = json_response(
        {
            "status": "OK",
            "ticker": symbol,
            "adjusted": False,
            "results": [
                dict(
                    t=int(
                        datetime.combine(d, time(5), timezone.utc).timestamp()
                    )
                    * 1000,
                    o=1,
                    h=2,
                    l=1,
                    c=2,
                    v=10,
                )
                for d in days
            ],
        }
    )
    result = Acquirer(
        ScriptedTransport([response]),
        AcquisitionPolicy(max_pages=1),
        FakeClock(),
    ).acquire(replace(seed, request=request))
    capture_raw(result, SqliteRawStore(path))
    path.with_name("disposition.txt").write_text(
        "UNVERIFIED_IDENTITY\nSYNTHETIC TEST CAPTURE\n"
    )
    return path
