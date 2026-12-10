"""python -m deciding [--as-of YYYY-MM-DD] [--mismatch-list JSON] [--out DIR]

Runs the matching agent (or reads a saved mismatch list), decides every invoice, carries out
each decision through the payments server (server.py, started over MCP stdio) and writes
output/decision_log.json, output/decision_log.csv and output/audit_log.jsonl.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import date
from pathlib import Path

from mcp import Client

from matching.matcher import DEFAULT_INVOICES, DEFAULT_RULES, DEFAULT_VENDORS, ROOT, write_outputs, Matcher
from .agent import DEFAULT_AS_OF, McpActions, load_mismatch_list, run, stdio_server_params, write_log


async def amain(a: argparse.Namespace) -> dict:
    if a.mismatch_list:
        mlist = load_mismatch_list(a.mismatch_list, a.as_of, a.invoices, a.vendors)
    else:
        mlist = Matcher(a.invoices, a.vendors, a.rules, a.as_of).run()
        write_outputs(mlist, a.out)
    audit = a.out / "audit_log.jsonl"
    a.out.mkdir(parents=True, exist_ok=True)
    audit.write_text("")   # one fresh audit trail per run, matching the fresh payables state
    async with Client(stdio_server_params(a.as_of, audit.resolve())) as client:
        return await run(McpActions(client), a.as_of, a.invoices, a.vendors, a.rules, mlist)


def main() -> None:
    ap = argparse.ArgumentParser(description="Decide pay / hold / escalate for every invoice.")
    ap.add_argument("--as-of", type=date.fromisoformat, default=DEFAULT_AS_OF,
                    help=f"Run date for the batch (default {DEFAULT_AS_OF}, the sample batch's run date)")
    ap.add_argument("--mismatch-list", type=Path, default=None, help="Use a saved mismatch list instead of re-running the matcher")
    ap.add_argument("--invoices", type=Path, default=DEFAULT_INVOICES)
    ap.add_argument("--vendors", type=Path, default=DEFAULT_VENDORS)
    ap.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    ap.add_argument("--out", type=Path, default=ROOT / "output")
    a = ap.parse_args()
    log = asyncio.run(amain(a))
    j, c = write_log(log, a.out)
    s = log["summary"]
    print(f"{s['invoices']} invoices as of {log['as_of_date']}: {s['pay']} pay, {s['hold']} hold, {s['escalate']} escalate")
    print(f"  scheduled  {s['amount_scheduled']} USD")
    print(f"  hold       {', '.join(s['hold_invoices'])}")
    print(f"  escalate   {', '.join(s['escalate_invoices'])}")
    if s["not_executed"]:
        print(f"  NOT EXECUTED: {', '.join(s['not_executed'])}")
    if s["changed_by_server"]:
        print(f"  changed after server refusal: {', '.join(s['changed_by_server'])}")
    print(f"Wrote {j}, {c} and {a.out / 'audit_log.jsonl'}")


if __name__ == "__main__":
    main()
