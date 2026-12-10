"""Dashboard: shows the bot's real log, runs the real graph live in an isolated state, takes new batches."""
import csv
import hashlib
import io
import json

import pytest
from starlette.testclient import TestClient

from dashboard.app import COLUMNS, Batches, create_app, validate_csv
from matching.matcher import DEFAULT_INVOICES, ROOT

LOG = ROOT / "output" / "decision_log.json"


def _events(resp):
    return [json.loads(line) for line in resp.text.splitlines() if line.strip()]


def _sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(Batches(upload_dir=tmp_path / "uploads")))


def _copy_batch(ids, prefix="INV-9"):
    """Test-only batch: November rows renamed to ids the bot has never seen. Not December data."""
    rows = [r for r in csv.DictReader(open(DEFAULT_INVOICES, newline="")) if r["invoice_id"] in ids]
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=COLUMNS)
    w.writeheader()
    for r in rows:
        w.writerow(r | {"invoice_id": r["invoice_id"].replace("INV-1", prefix)})
    return out.getvalue()


def test_november_view_is_the_bots_saved_log(client):
    d = client.get("/api/batches/november").json()
    saved = json.loads(LOG.read_text())
    shown = d["log"] | {"decisions": [{k: v for k, v in r.items() if k != "plain_reason"} for r in d["log"]["decisions"]]}
    assert d["log_kind"] == "saved" and shown == saved
    s = d["log"]["summary"]
    assert (s["invoices"], s["pay"], s["hold"], s["escalate"]) == (120, 108, 6, 6)
    assert len(d["invoices"]) == 120


def test_bank_numbers_are_masked(client):
    inv = next(i for i in client.get("/api/batches/november").json()["invoices"] if i["invoice_id"] == "INV-1091")
    assert inv["remit_account"].startswith("…") and len(inv["remit_account"]) == 5
    assert "remit_bank_account" not in inv


def test_live_run_puts_new_bank_account_invoice_on_hold_without_touching_output(client):
    before = {p.name: _sha(p) for p in (ROOT / "output").iterdir() if p.is_file()}
    ev = _events(client.post("/api/run", json={"batch": "november", "invoice_id": "INV-1091"}))
    kinds = [e["type"] for e in ev]
    assert kinds[0] == "start" and kinds[-1] == "done" and "error" not in kinds
    nodes = [e["node"] for e in ev if e["type"] == "node"]
    assert nodes == ["matching", "deciding"]
    m = next(e for e in ev if e.get("node") == "matching" and e["type"] == "node")
    assert {x["rule"] for x in m["entry"]["mismatches"]} >= {"bank_change_requested", "bank_account_mismatch"}
    dec = next(e for e in ev if e.get("node") == "deciding" and e["type"] == "node")
    assert dec["row"]["decision"] == "hold" and dec["row"]["reason_code"] == "bank_change_request"
    assert dec["row"]["status_after"] == "on_hold" and dec["row"]["executed"]
    assert dec["saved_log"]["same_decision"] is True
    audit = next(e for e in ev if e["type"] == "audit")
    assert [a["action"] for a in audit["entries"]] == ["place_hold"]
    after = {p.name: _sha(p) for p in (ROOT / "output").iterdir() if p.is_file()}
    assert after == before


def test_live_run_of_a_clean_invoice_pays_on_due_date(client):
    ev = _events(client.post("/api/run", json={"batch": "november", "invoice_id": "INV-1001"}))
    row = next(e for e in ev if e.get("node") == "deciding" and e["type"] == "node")["row"]
    assert (row["decision"], row["scheduled_payment_date"]) == ("pay", "2026-12-26")


def test_uploaded_batch_runs_through_the_real_server(client):
    up = client.post("/api/upload?name=testbatch", content=_copy_batch({"INV-1001", "INV-1031", "INV-1091"}))
    assert up.status_code == 200 and up.json()["invoices"] == 3
    assert client.get("/api/batches/testbatch").json()["log"] is None
    ev = _events(client.post("/api/run", json={"batch": "testbatch", "as_of": "2026-11-30"}))
    log = next(e for e in ev if e.get("node") == "deciding" and e["type"] == "node")["log"]
    got = {r["invoice_id"]: (r["decision"], r["executed"]) for r in log["decisions"]}
    assert got == {"INV-9001": ("pay", True), "INV-9031": ("escalate", True), "INV-9091": ("hold", True)}
    d = client.get("/api/batches/testbatch").json()
    assert d["log_kind"] == "live" and d["log"]["summary"]["hold_invoices"] == ["INV-9091"]
    one = _events(client.post("/api/run", json={"batch": "testbatch", "invoice_id": "INV-9091", "as_of": "2026-11-30"}))
    assert next(e for e in one if e.get("node") == "deciding" and e["type"] == "node")["row"]["decision"] == "hold"


def test_bad_uploads_are_refused(client):
    r = client.post("/api/upload?name=bad", content="a,b\n1,2\n")
    assert r.status_code == 400 and "Missing column" in r.json()["errors"][0]
    assert client.post("/api/upload?name=november", content=_copy_batch({"INV-1001"})).status_code == 400
    bad = _copy_batch({"INV-1001"}).replace("2026-12-26", "26/12/2026")
    assert any("due_date" in e for e in validate_csv(bad)[1])


def test_run_rejects_unknown_invoice(client):
    assert client.post("/api/run", json={"batch": "november", "invoice_id": "INV-9999"}).status_code == 404
    assert client.post("/api/run", json={"batch": "november", "invoice_id": "x; rm"}).status_code == 400


def test_bank_hold_reads_as_call_back_in_plain_words():
    from dashboard.app import _vendors, plain_reason
    vendors = _vendors()
    cdw = vendors["V003"]
    inv = {"invoice_id": "INV-9150", "vendor_id": "V003", "vendor_name": "CDW",
           "remit_bank_account": "5520183746", "remit_routing_number": cdw["routing_number_on_file"],
           "bank_change_requested": "N", "urgency_note": "ignored"}
    row = {"invoice_id": "INV-9150", "decision": "hold", "rules": ["bank_account_mismatch"]}
    assert plain_reason(row, inv, vendors) == (
        f"Hold until call-back: CDW's bank account on this invoice ends 3746, but the account on file ends "
        f"{cdw['bank_account_on_file'][-4:]}. Call CDW on the number already on file, not one printed on the "
        "invoice, to confirm. Duplicate check passed: it has its own invoice number, PO and receipt, so it is "
        "not a double bill.")
    # Wording only: no plain reason for pay / escalate or for holds that aren't about bank details.
    assert plain_reason(row | {"decision": "pay"}, inv, vendors) is None
    assert plain_reason(row | {"rules": ["unknown_vendor"]}, inv, vendors) is None
    assert "Duplicate check passed" not in plain_reason(row | {"rules": ["bank_account_mismatch", "suspected_duplicate"]}, inv, vendors)


def test_dashboard_shows_plain_reason_without_changing_the_log(client):
    before = _sha(LOG)
    rows = {r["invoice_id"]: r for r in client.get("/api/batches/november").json()["log"]["decisions"]}
    r = rows["INV-1091"]
    assert r["decision"] == "hold" and r["plain_reason"].startswith("Hold until call-back: Harbor Lane Packaging Co.'s bank account")
    assert "ask us to change" in r["plain_reason"] or "asks us to change" in r["plain_reason"]
    assert "Call Harbor Lane Packaging Co. on the number already on file" in r["plain_reason"]
    assert "1 digit" not in rows["INV-1047"]["plain_reason"] and "ends 9844" in rows["INV-1047"]["plain_reason"]
    assert "plain_reason" not in rows["INV-1001"] and "plain_reason" not in rows["INV-1014"]
    assert r["reason"].startswith("Fixed rule:")              # the bot's own reason is still there
    assert _sha(LOG) == before and "plain_reason" not in LOG.read_text()
