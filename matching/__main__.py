"""python -m matching [--as-of YYYY-MM-DD] [--out DIR] [--invoices CSV] [--vendors CSV] [--rules JSON]"""
from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

from .matcher import DEFAULT_INVOICES, DEFAULT_RULES, DEFAULT_VENDORS, ROOT, Matcher, write_outputs


def main() -> None:
    ap = argparse.ArgumentParser(description="Write the invoice mismatch list.")
    ap.add_argument("--as-of", type=date.fromisoformat, default=None, help="Run date for past-due and bank-age checks")
    ap.add_argument("--invoices", type=Path, default=DEFAULT_INVOICES)
    ap.add_argument("--vendors", type=Path, default=DEFAULT_VENDORS)
    ap.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    ap.add_argument("--out", type=Path, default=ROOT / "output")
    a = ap.parse_args()
    result = Matcher(a.invoices, a.vendors, a.rules, a.as_of).run()
    j, c = write_outputs(result, a.out)
    s = result["summary"]
    print(f"{s['invoices']} invoices: {s['with_mismatch']} with mismatches, {s['no_mismatch']} clean")
    for sev, n in s["by_highest_severity"].items():
        print(f"  {sev:8} {n}")
    print(f"Wrote {j} and {c}")


if __name__ == "__main__":
    main()
