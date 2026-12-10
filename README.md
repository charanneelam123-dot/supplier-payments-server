# Supplier payments action server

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
pip install -r requirements.txt          # mcp>=2, pytest
python -m pytest -q                      # 31 tests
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
