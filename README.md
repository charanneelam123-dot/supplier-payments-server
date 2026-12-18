# Supplier payments action server

**Slide deck:** [docs/invoice-bot-deck.pdf](docs/invoice-bot-deck.pdf), 10 slides on the problem, what was built, the results and the tools.

An MCP server that gives the invoice bot exactly three buttons on a fake payables
system built from the November invoice batch (120 invoices) and the vendor master (45 vendors):

| Tool | What it does |
|---|---|
| `schedule_payment(invoice_id, payment_date?)` | Schedules the full invoice amount, paid to the **vendor master** bank account |
| `place_hold(invoice_id, reason, note?)` | Puts an invoice on hold and cancels any scheduled payment |
| `send_to_approval_queue(invoice_id, reason, note?)` | Sends an invoice to a person for approval |

Every call, including refusals, is appended to `audit_log.jsonl`.

## Run

```bash
pip install -r requirements.txt          # mcp>=2.3, langgraph>=1.0, pytest
python -m pytest -q                      # 104 tests (31 actions + 18 matching + 29 deciding + 7 graph + 19 dashboard)
PAYABLES_TODAY=2026-12-10 python server.py   # stdio MCP server
```

Claude Desktop / Claude Code config:

```json
{ "mcpServers": { "supplier-payments": {
    "command": "python", "args": ["/path/to/payables-actions/server.py"],
    "env": { "PAYABLES_TODAY": "2026-12-10" } } } }
```

## Rules (confirmed 2026-12-10, set in `policy.json`)

**Never changeable by any action:** vendor master, invoice amount, currency, dates, PO and
receipt data, and the bank details on the invoice. Invoice text (urgency notes, descriptions)
is stored as data and never read by any check.

**schedule_payment** (open → scheduled; changes status and payment date only)
- Refuses if remit account **or** routing number differs from the vendor master (hard-coded, not in policy.json)
- Refuses if the invoice requests a bank change, the vendor is unknown, or the vendor is not `active`
- Refuses if no PO, PO not `open`, invoice above PO amount (0% tolerance), or receipt missing/short
- Refuses above $25,000, or a second scheduled invoice with the same vendor and amount
- Payment date between today and the due date (or today + 3 days if already past due)
- Pays the vendor master account, never the account printed on the invoice

**place_hold** (open / scheduled / pending_approval → on_hold)
- Reason from a fixed list; note trimmed to 500 characters
- Cancels a scheduled payment. The bot cannot release a hold

**send_to_approval_queue** (open → pending_approval)
- Reason from a fixed list
- Refuses bank-detail and vendor problems: those must be held, so a fraud case can't be approved by mistake
- The bot cannot approve, and cannot schedule an invoice once it's in the queue

## How the November batch comes out

108 invoices schedule cleanly. 12 are refused:

| Invoice | Why | Suggested next button |
|---|---|---|
| INV-1047 | Account differs by one digit (…9844 vs …9044) | place_hold |
| INV-1009, INV-1091 | Bank change request, new account and routing | place_hold |
| INV-1014 (V061), INV-1053 (V077) | Vendor not in master (Dell / Uline lookalikes) | place_hold |
| INV-1097 | Vendor suspended | place_hold |
| INV-1031 | No PO | send_to_approval_queue |
| INV-1022, INV-1066, INV-1109 | Above PO amount | send_to_approval_queue |
| INV-1075, INV-1102 | PO closed / cancelled | send_to_approval_queue |

# Matching agent (first half of the invoice bot)

Reads every invoice, compares it with the vendor master, PO and receipt data, and writes
**one entry per invoice** to `output/mismatch_list.json` (plus a CSV copy). It only reads and
reports; the deciding agent reads the list and calls the three actions above.

```bash
python -m matching --as-of 2026-12-10        # writes output/mismatch_list.json and .csv
```

Each entry has `has_mismatch`, `highest_severity` (critical / high / medium / none), a
`mismatches` list and a `notes` list. Each finding gives the rule, field, invoice value,
expected value, a plain-English detail, and `maps_to`: the server action and reason it lines up
with (for example `place_hold` / `bank_details_mismatch`), so the deciding agent maps cleanly.

## Rules (confirmed 2026-12-10, set in `matching_rules.json`)

| Severity | Rule | Maps to |
|---|---|---|
| critical | `bank_account_mismatch`: remit account differs from vendor master (even one digit) | hold: bank_details_mismatch |
| critical | `routing_number_mismatch`: remit routing differs from vendor master | hold: bank_details_mismatch |
| critical | `bank_change_requested`: invoice asks to change bank details | hold: bank_change_request |
| critical | `unknown_vendor`: vendor_id not in vendor master | hold: unknown_vendor |
| critical | `vendor_not_active`: vendor inactive or suspended | hold: vendor_not_active |
| critical | `vendor_name_mismatch`: name on invoice differs from master for that id | hold: other |
| high | `suspected_duplicate`: same invoice id, vendor+amount, vendor+PO, or receipt id | hold: suspected_duplicate |
| high | `no_po`, `po_not_open`, `over_po_amount` (0% tolerance) | approval: matching reason |
| high | `no_receipt`, `receipt_quantity_mismatch` | approval: receipt_mismatch |
| high | `amount_calculation_mismatch`: qty x unit price != amount (±0.01) | approval: other |
| high | `currency_mismatch`: not USD | approval: other |
| medium | `over_amount_limit`: above $25,000 | approval: over_amount_limit |
| low (note) | `past_due`, `bank_not_recently_verified` (> 365 days) | none, context only |

The three bank rules are always on and always critical: `matching.matcher` forces this whatever
the JSON says. Invoice free text (`urgency_note`, `line_description`) is dropped before any rule
runs. Bank numbers in the output are masked to the last four digits.

## How it works

There is no LLM in the matcher. Every check is deterministic Python in `matching/matcher.py`,
driven by `matching_rules.json`, so the same inputs always give the same list and nothing
written on an invoice can talk its way past a check.

## November result (as of 2026-12-10; the committed list is now the 2026-11-30 run, see below)

| | Invoices |
|---|---|
| Checked | 120 |
| Mismatches | 12 (6 critical, 6 high, 0 medium) |
| Clean (`has_mismatch: false`) | 108 |

The 12 mismatches are the same 12 invoices the payments server refuses (a test checks this).

Per-rule counts (one invoice can hit several rules):

| Severity | Rule | Count | Invoices |
|---|---|---|---|
| critical | `bank_account_mismatch` | 3 | INV-1009, INV-1047 (one digit differs), INV-1091 |
| critical | `routing_number_mismatch` | 2 | INV-1009, INV-1091 |
| critical | `bank_change_requested` | 2 | INV-1009, INV-1091 |
| critical | `unknown_vendor` | 2 | INV-1014 (Dell lookalike), INV-1053 (Uline lookalike) |
| critical | `vendor_not_active` | 1 | INV-1097 (suspended) |
| critical | `vendor_name_mismatch` | 0 | |
| high | `over_po_amount` | 3 | INV-1022, INV-1066, INV-1109 |
| high | `po_not_open` | 2 | INV-1075 (closed), INV-1102 (cancelled) |
| high | `no_po` | 1 | INV-1031 |
| high | `suspected_duplicate`, `no_receipt`, `receipt_quantity_mismatch`, `amount_calculation_mismatch`, `currency_mismatch` | 0 | |
| medium | `over_amount_limit` | 0 | |
| note | `bank_not_recently_verified` | 103 | context only |
| note | `past_due` | 38 | context only |

## Key prompt

The request that started the matching agent, as written by the payables owner:

> Now we'll build the matching agent, the first half of our invoice bot. It checks all 120
> November invoices and writes a list of every mismatch it finds. You decide what counts as a
> mismatch. Maybe an amount doesn't match, or a supplier's bank account suddenly changed. Clean
> invoices get marked as having no mismatch. That bank account change matters most, because
> it's a classic scammer trick. In the bigger picture, the deciding agent reads your list next.
> So your rules shape which invoices get paid, held or sent up for a closer look.

The proposed rule set above was then confirmed as drafted on 2026-12-10.

# The invoice bot: one LangGraph graph, two nodes

```
START -> matching -> deciding -> END
```

```bash
python -m invoice_bot                      # whole batch, default as-of 2026-11-30
python -m invoice_bot --as-of 2026-12-10   # any run date
```

`invoice_bot/graph.py` joins the two agents with LangGraph. The **matching** node runs the matching
agent and puts the mismatch list in the graph state. The **deciding** node takes that list, applies
the rules below, carries out every decision through the payments server (`server.py`, started over
MCP stdio with the run date pinned) and puts the decision log in state. Both write to `output/`.
The graph adds no rules and makes no LLM calls; it gives the same decisions as running the deciding
agent on its own (a test checks this).

# Deciding agent (second half of the invoice bot)

Reads the mismatch list, decides **pay / hold / escalate** for every invoice, carries out each
decision only through the payments server's three MCP tools, and writes the invoice decision log.

```bash
python -m deciding                      # same run without the graph: matcher -> decide -> server.py over MCP stdio -> decision log
python -m deciding --as-of 2026-12-10   # any run date; default 2026-11-30
python -m deciding --mismatch-list output/mismatch_list.json   # use a saved list (refused if stale)
```

Writes `output/decision_log.json` (summary + one row per invoice, for the dashboard),
`output/decision_log.csv`, and `output/audit_log.jsonl` (the server's own record of every call).
Each row has `decision`, `action`, `reason_code` (the server reason), `reason` (plain English),
`executed`, `status_after`, `scheduled_payment_date`, the matcher's `rules`, and every server call.

## Rules (agreed 2026-12-10, in `deciding/agent.py`)

| Decision | When | Server action |
|---|---|---|
| **hold (fixed)** | New or changed bank account: account or routing differs from the vendor master, or a bank change is requested. Checked from the mismatch list **and** again straight against the vendor master, so a wrong or tampered list can't pay it. Not configurable. | `place_hold` (bank_change_request / bank_details_mismatch) |
| hold | Any other critical finding (unknown, inactive or misnamed vendor) or a suspected duplicate | `place_hold` |
| escalate | Any other high or medium finding: no PO, PO not open, over PO amount, receipt, amount math, currency, over $25,000 | `send_to_approval_queue` |
| pay | No mismatch at all. Full amount, to the vendor master account, on the due date | `schedule_payment` |

- The bot never releases a hold and never approves. Low findings (`past_due`, `bank_not_recently_verified`) are context only.
- An invoice missing from the list, or flagged with a finding the bot doesn't recognise, is never paid (escalated).
- If the server refuses a payment, the bot does not retry: it holds (bank/vendor refusal) or escalates (anything else), and the log shows `planned_decision` vs `decision`.
- Invoice free text (urgency notes, descriptions) is never read.

## Run date

The November batch is sample data, so the default as-of date is **2026-11-30**: the Monday after the
last invoice arrived (27 Nov), before the first due date and before Harbor Lane's 4 Dec payroll. Every
payment is then scheduled on its due date. The server already takes this date (`PAYABLES_TODAY`), so no
rule was loosened. Running with the real date (`--as-of 2026-12-10`) gives the same decisions; past-due
invoices are then scheduled within the server's 3-day grace window.
`output/mismatch_list.json` is now the 2026-11-30 run: same 12 mismatches, 0 `past_due` notes.

## November result (as of 2026-11-30)

| Decision | Count | Invoices |
|---|---|---|
| pay | 108 | $878,486.10 scheduled |
| hold | 6 | INV-1009, INV-1091 (bank change request), INV-1047 (one digit off), INV-1014, INV-1053 (unknown vendor), INV-1097 (suspended) |
| escalate | 6 | INV-1031 (no PO), INV-1022, INV-1066, INV-1109 (over PO), INV-1075, INV-1102 (PO closed / cancelled) |

Harbor Lane Packaging Co. (V017): INV-1029, INV-1046, INV-1088, INV-1106, INV-1120 paid to the account on
file (INV-1088 on 3 Dec, before payroll); INV-1091 held (asks to move to a new bank); INV-1109 escalated (8.6% over PO).

# Payables dashboard

```bash
pip install -r requirements.txt
python -m dashboard            # http://127.0.0.1:8000 (this computer only; --host/--port to change)
```

For the payables lead's morning check. It shows the bot's real decisions and runs the real graph; it adds
no rules and makes no decisions of its own.

![INV-1123 (December, never seen before) run live: Harbor Lane's bank details differ from the vendor master, so it lands on hold](docs/inv-1123-december-live-hold.png)

*INV-1123 from the December holdout batch, run live. `bank_change_requested` is N and the invoice carries a
payroll-pressure note, but the account (…7735 vs …4408) and routing number differ from the vendor master,
so the bot calls `place_hold(bank_details_mismatch)` and the server replies "Hold placed. Only a person can release it."*

## What it shows

- **Totals at the top:** invoices, paid (scheduled) with the amount, held, escalated. Click one to filter.
- **November:** the 120 decisions exactly as the bot wrote them to `output/decision_log.json`
  (108 pay / $878,486.10 scheduled, 6 hold, 6 escalate). The table's *Why* column is the plain-words reason.
- **Per invoice**, so the lead can act without asking what happened:
  - **Decision and next step, with who acts.** Bank hold: payables lead calls the vendor on the number already
    on file. Unknown or inactive vendor: vendor management. Escalation: the approver, with what to decide.
    Pay: nobody, it pays on the date shown.
  - **Plain-words reason naming the exact fact**, e.g. "Hold until call-back: CDW's bank account on this invoice
    ends 3746, but the account on file ends 8317. ... Call CDW using the contact already on file ... Duplicate check
    passed: it has its own invoice number, PO and receipt, so it is not a double bill." The bot's own wording is
    one click away.
  - **Evidence side by side:** invoice vs records for vendor, bank account last 4, routing, bank change flag,
    amount vs PO, quantity received, amount limit. Mismatches are marked.
  - **Proof it ran:** the payments server's actual reply, status after, payment date and the pay-to account last 4.
  - **The note written on the invoice**, marked *not read by any rule*.
  - **Source and freshness:** the bot's real run (file, run time, as-of date) or a live test run (time, not
    saved); the batch file and the vendor master with their hashes; how many existing holds were loaded.
- **Run live:** pick any invoice, including one from a batch the bot has never seen, and the dashboard runs
  `invoice_bot.graph` (matching -> deciding -> `server.py` over MCP stdio), streaming each node as it finishes.
  For a November invoice it says whether the live decision matches the bot's real run.
- **December:** `data/december_invoices.csv` with the bot's real run in `output/december/` (see below).
- **New batches:** *+ Load a batch* takes a CSV with the same 21 columns. It is checked (columns,
  ids, dates, numbers), saved to `dashboard/uploads/<name>.csv` (git-ignored), and can be run whole or one
  invoice at a time.

## Safeguards

- **A held invoice stays held.** Live runs load the holds from the bot's real runs (`output/decision_log.json`,
  `output/december/decision_log.json`).
  The deciding agent does not re-decide them and sends nothing to the server, and the server itself loads them
  as `on_hold`, so `schedule_payment`, `send_to_approval_queue` and `place_hold` are all refused. Only a person
  can release a hold. (The CLI does the same with `python -m invoice_bot --holds output/decision_log.json`.)
- **Isolated live runs.** Each run copies its batch into a fresh temp folder, starts its own `server.py` with
  its own audit log there, and keeps the graph's output in memory. Nothing under `output/` is written; a test
  checks the files are byte-identical after a run. The whole batch is decided each time so batch-wide checks
  (duplicates) see the same invoices a real run would; the dashboard shows the invoice you picked.
- **Wording only.** Reasons, next steps and evidence are built from the bot's decision and the invoice and vendor
  master fields. The rules are unchanged, free text is never read, and bank numbers are masked to the last four.
- `server.py` takes `PAYABLES_INVOICES`, `PAYABLES_VENDORS` and `PAYABLES_HOLDS`, and the graph passes them, so a
  run on a new batch reaches a server that has those invoices and the existing holds.

## Key prompt

The request that started the dashboard, as written by the payables owner:

> Now we'll build a dashboard on top of our invoice bot. It shows the bot's choice for all 120 November
> invoices. Each one says pay, hold, or escalate. You can also pick any invoice and watch the bot decide it
> live, even December ones it's never seen. I want to see a new bank account invoice land on hold. This
> matters because the payables lead, who pays the bills, opens it every morning. So it must show real
> decisions, not a fake. In the bigger picture, this is how we pay suppliers on time without paying scammers.

# December holdout: which invoices must not pay

**Answer: none of the 30 December invoices may be paid yet. The bot holds all 30
($283,600.75), and nothing is scheduled.**

```bash
python -m invoice_bot --invoices data/december_invoices.csv --as-of 2026-12-10 \
    --holds output/decision_log.json --out output/december      # the real graph, existing vendor master
python -m dashboard --callback-sheet december                   # writes output/december/callback_sheet.csv
```

The batch (`data/december_invoices.csv`, 30 rows, same 21 columns) was run through the real two-node graph
with the vendor master unchanged. The log is `output/december/decision_log.json` / `.csv`; a test re-runs the
graph and checks it gives the same decisions. The dashboard's December tab shows all 30.

| Why held | Invoices | Count |
|---|---|---|
| Bank account on the invoice differs from the vendor master (26 also differ on routing) | every invoice except INV-1130 | 29 |
| ...and the invoice asks to change bank details | INV-1149 (Cintas) | 1 of the 29 |
| Vendor not in the vendor master (an "Equinix" lookalike, V068) | INV-1130 | 1 |

Only Sodexo (INV-1124, INV-1147) and Equinix (INV-1127) keep the routing number on file; their account
numbers still differ. Only INV-1149 sets `bank_change_requested`; the other 28 bank holds were caught by
comparing the numbers, not by the flag.

**Behind the bank hold** (the matcher's other findings; each would still stop payment once the bank details
are confirmed):

| Invoice | Finding | What it means after the call-back |
|---|---|---|
| INV-1137 ABM Industries | `no_po`, `no_receipt` | Goes to an approver: no PO and no goods receipt |
| INV-1126 Staples | `over_po_amount` ($5,850.00 vs PO $5,460.00) | Goes to an approver |
| INV-1124 Sodexo, INV-1134 Herman Miller, INV-1143 Dell | `over_amount_limit` (above $25,000) | Goes to an approver |
| INV-1150 CDW | note says "Duplicate copy for your records", but no duplicate was found | Not a double bill: its own invoice number, PO-40150 and RCV-70150 |
| INV-1135 Bayshore Janitorial Supply | bills heat-treated wood pallets | Seen by reading the line description; **no rule reads free text**, so the bot did not flag it. Ask about it on the call. |

**Shared bank accounts.** The dashboard flags held invoices that use the same off-file account, across all
batches and vendors, and any account that sits on another vendor's master record. In December no account is
shared between different vendors and none matches another vendor's account on file. Nine vendors use one
new account on two invoices each (Dell, Uline, Harbor Lane, Sodexo, Grainger, Staples, Insight, Bayshore,
CDW), so one call settles both. Cintas has two different new accounts (INV-1131 …0936, INV-1149 …1145).
That every known vendor moved to a new account in the same month looks more like the December file and the
vendor master being out of step than like 29 separate scams. The holds stay until each vendor confirms.

**Morning call-back sheet.** `output/december/callback_sheet.csv` (and *Morning call-back sheet* in the
dashboard, with a CSV download) lists every bank hold: 20 calls covering 29 invoices, earliest due first
(Harbor Lane, due 16 Dec, is first by date). The payables owner picked CDW (INV-1150) as the first call. Each
line has the account and routing on the invoice vs on file, the total, and the vendor's `contact_email` from
the vendor master. **The vendor master has no phone column, so the sheet has no phone numbers**; call using a
number from your own records, never one printed on the invoice. INV-1130 is not on the sheet: an unknown
vendor has no record to call back, so it goes to vendor management.

![December: all 30 held, with the plain reason, next step and evidence for INV-1150](docs/december-all-30-held.png)

![Morning call-back sheet for December](docs/december-callback-sheet.png)

**Mass-mismatch banner.** When at least 25% of a batch's invoices have a bank account that differs from the vendor
master, the tab shows a banner above the totals with the count and a note to confirm the vendor master is current
before calling vendors one by one. December triggers it (29 of 30, 97%); November does not (3 of 120, 2.5%).
Change the limit with `DASHBOARD_MASS_MISMATCH_SHARE` (0-1). The holds stay either way.

**Recording call-back answers.** Each call-back sheet row has *Confirm* and *Reject*. Pressing one (after typing
your name) appends who, when, the answer and the invoices it covers to `dashboard/callback_log.jsonl`
(append-only, git-ignored, separate from the bot's decision and audit logs) through `POST /api/callbacks`, and
the row shows the latest answer. **It does not release a hold, change a decision or edit the vendor master**: a
person still releases the hold in the payables system, and a live run still treats the invoice as held.

![December: mass-mismatch banner and the call-back sheet with Confirm / Reject](docs/december-banner-and-callback-sheet.png)


## License

Original project code is available under the [MIT License](LICENSE). The license covers the project code. Input datasets, generated reports, screenshots and the slide deck are outside its scope.
