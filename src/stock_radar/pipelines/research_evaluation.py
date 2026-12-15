"""Run E1–E4 or comparisons using an explicitly supplied scenario factory.

Controlled fixture factories stay in the test/reproduction layer; this module
never imports them. Historical market execution uses historical_research.
"""

from stock_radar.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
