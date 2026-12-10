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
    from dashboard.app import CallbackLog
    return TestClient(create_app(Batches(upload_dir=tmp_path / "uploads"), callback_log=CallbackLog(tmp_path / "callbacks.jsonl")))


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
    added = {"plain_reason", "next_step", "evidence", "proof"}
    shown = d["log"] | {"decisions": [{k: v for k, v in r.items() if k not in added} for r in d["log"]["decisions"]]}
    assert d["log_kind"] == "saved" and shown == saved
    s = d["log"]["summary"]
    assert (s["invoices"], s["pay"], s["hold"], s["escalate"]) == (120, 108, 6, 6)
    assert len(d["invoices"]) == 120


def test_bank_numbers_are_masked(client):
    inv = next(i for i in client.get("/api/batches/november").json()["invoices"] if i["invoice_id"] == "INV-1091")
    assert inv["remit_account"].startswith("…") and len(inv["remit_account"]) == 5
    assert "remit_bank_account" not in inv


def test_live_run_keeps_an_existing_hold_and_does_not_re_decide_it(client):
    """INV-1091 was held in the bot's saved run. A fresh live run loads that hold: no server call,
    still on hold, and nothing under output/ changes."""
    before = {p.name: _sha(p) for p in (ROOT / "output").iterdir() if p.is_file()}
    ev = _events(client.post("/api/run", json={"batch": "november", "invoice_id": "INV-1091"}))
    kinds = [e["type"] for e in ev]
    assert kinds[0] == "start" and kinds[-1] == "done" and "error" not in kinds
    assert ev[0]["already_held"] is True and "INV-1091" in ev[0]["existing_holds"]
    assert [e["node"] for e in ev if e["type"] == "node"] == ["matching", "deciding"]
    m = next(e for e in ev if e.get("node") == "matching" and e["type"] == "node")
    assert {x["rule"] for x in m["entry"]["mismatches"]} >= {"bank_change_requested", "bank_account_mismatch"}
    dec = next(e for e in ev if e.get("node") == "deciding" and e["type"] == "node")
    row = dec["row"]
    assert row["decision"] == "hold" and row["already_held"] and row["status_after"] == "on_hold"
    assert row["server_calls"] == [] and row["next_step"]["what"].startswith("Only a person can release")
    assert set(dec["summary"]["already_held"]) == {"INV-1009", "INV-1014", "INV-1047", "INV-1053", "INV-1091", "INV-1097"}
    assert dec["saved_log"]["same_decision"] is True
    assert next(e for e in ev if e["type"] == "audit")["entries"] == []
    after = {p.name: _sha(p) for p in (ROOT / "output").iterdir() if p.is_file()}
    assert after == before


def test_server_refuses_every_action_on_a_loaded_hold():
    from payables.system import PayablesSystem, load_holds
    ps = PayablesSystem(existing_holds=load_holds(LOG))
    assert ps.invoices["INV-1091"].status == "on_hold" and ps.invoices["INV-1001"].status == "open"
    assert not ps.schedule_payment("INV-1091")["ok"]
    assert not ps.send_to_approval_queue("INV-1091", "other")["ok"]
    assert not ps.place_hold("INV-1091", "other")["ok"]          # already held: nothing to change


def test_new_bank_account_invoice_never_seen_lands_on_hold(client):
    client.post("/api/upload?name=unseen", content=_copy_batch({"INV-1091"}))
    ev = _events(client.post("/api/run", json={"batch": "unseen", "invoice_id": "INV-9091", "as_of": "2026-11-30"}))
    row = next(e for e in ev if e.get("node") == "deciding" and e["type"] == "node")["row"]
    assert (row["decision"], row["reason_code"], row["already_held"]) == ("hold", "bank_change_request", False)
    assert [c["tool"] for c in row["server_calls"]] == ["place_hold"] and row["proof"]["status_after"] == "on_hold"
    assert [a["action"] for a in next(e for e in ev if e["type"] == "audit")["entries"]] == ["place_hold"]


def test_live_run_of_a_clean_invoice_pays_on_due_date(client):
    ev = _events(client.post("/api/run", json={"batch": "november", "invoice_id": "INV-1001"}))
    row = next(e for e in ev if e.get("node") == "deciding" and e["type"] == "node")["row"]
    assert (row["decision"], row["scheduled_payment_date"]) == ("pay", "2026-12-26")
    assert row["proof"]["pay_to_account_last4"] == "5518" and row["next_step"]["who"] == "Nobody"
    assert "ending 5518" in row["next_step"]["what"] and all(e["ok"] for e in row["evidence"])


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
    assert client.post("/api/upload?name=december", content=_copy_batch({"INV-1001"})).status_code == 400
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
        f"{cdw['bank_account_on_file'][-4:]}. Call CDW using the contact already on file (vendor master: "
        f"{cdw['contact_email']}; no phone number is on file), not a number or address printed on the invoice, to confirm. Duplicate check passed: it has its own invoice number, PO and receipt, so it is "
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
    assert "Call Harbor Lane Packaging Co. using the contact already on file (vendor master: ap@harborlanepackaging.com" in r["plain_reason"]
    assert "1 digit" not in rows["INV-1047"]["plain_reason"] and "ends 9844" in rows["INV-1047"]["plain_reason"]
    assert rows["INV-1001"]["plain_reason"].startswith("Pay: no mismatch")
    assert rows["INV-1014"]["plain_reason"].startswith("Hold: Vendor V061")
    assert rows["INV-1014"]["next_step"]["who"] == "Vendor management"
    assert rows["INV-1109"]["plain_reason"].startswith("Sent for approval:")
    assert rows["INV-1109"]["next_step"]["who"] == "Approver (approval queue)"
    assert rows["INV-1091"]["next_step"]["what"].startswith("Call Harbor Lane Packaging Co. using the contact already on file")
    ev = {e["field"]: e for e in rows["INV-1091"]["evidence"]}
    assert not ev["Bank account"]["ok"] and ev["Bank account"]["records"] == "…4408" and ev["Vendor"]["ok"]
    assert r["reason"].startswith("Fixed rule:")              # the bot's own reason is still there
    assert _sha(LOG) == before and "plain_reason" not in LOG.read_text()


def test_batch_view_names_its_sources(client):
    src = client.get("/api/batches/november").json()["sources"]
    assert src["batch"]["file"] == "data/november_invoices.csv" and src["batch"]["rows"] == 120
    assert src["vendor_master"]["file"] == "data/vendor_master.csv" and len(src["vendor_master"]["sha256"]) == 12
    assert "INV-1091" in src["existing_holds"]["invoices"]


DEC_LOG = ROOT / "output" / "december" / "decision_log.json"


def test_december_log_is_the_real_graph_run_and_none_may_pay(client):
    """The December holdout batch, run through the real graph with the existing vendor master."""
    d = client.get("/api/batches/december").json()
    assert d["log_kind"] == "saved" and d["log_file"] == "output/december/decision_log.json"
    s = d["log"]["summary"]
    assert (s["invoices"], s["pay"], s["hold"], s["escalate"]) == (30, 0, 30, 0)
    assert s["not_executed"] == [] and s["amount_scheduled"] == "0.00"
    rows = {r["invoice_id"]: r for r in d["log"]["decisions"]}
    bank = {i for i, r in rows.items() if {"bank_account_mismatch", "routing_number_mismatch"} & set(r["rules"])}
    assert len(bank) == 29 and "INV-1130" not in bank
    assert rows["INV-1130"]["reason_code"] == "unknown_vendor"
    assert rows["INV-1149"]["reason_code"] == "bank_change_request"
    assert all(r["status_after"] == "on_hold" and r["executed"] for r in rows.values())
    assert {"no_po", "no_receipt"} <= set(rows["INV-1137"]["rules"]) and "over_po_amount" in rows["INV-1126"]["rules"]
    assert {i for i, r in rows.items() if "over_amount_limit" in r["rules"]} == {"INV-1124", "INV-1134", "INV-1143"}
    assert "suspected_duplicate" not in rows["INV-1150"]["rules"]


def test_december_log_is_reproducible(tmp_path):
    """Re-running the graph on the committed December CSV gives the committed decisions."""
    import asyncio
    from datetime import date
    from invoice_bot.graph import build_graph, initial_state
    state = asyncio.run(build_graph(audit_path=tmp_path / "audit.jsonl").ainvoke(
        initial_state(date(2026, 12, 10), None, ROOT / "data" / "december_invoices.csv", holds_path=LOG)))
    key = lambda log: [(r["invoice_id"], r["decision"], r["reason_code"], r["rules"]) for r in log["decisions"]]
    assert key(state["decision_log"]) == key(json.loads(DEC_LOG.read_text()))


def test_shared_accounts_are_flagged_only_for_off_file_accounts(client, tmp_path):
    rows = {r["invoice_id"]: r for r in client.get("/api/batches/december").json()["log"]["decisions"]}
    sa = rows["INV-1123"]["shared_account"]
    assert sa["invoices"] == ["INV-1148"] and not sa["cross_vendor"] and sa["account_last4"] == "7735"
    assert "shared_account" not in rows["INV-1142"]                      # one invoice on that account
    nov = {r["invoice_id"]: r for r in client.get("/api/batches/november").json()["log"]["decisions"]}
    assert not any("shared_account" in r for r in nov.values())          # paid to accounts on file
    # One account on two different vendor names is flagged as cross-vendor.
    text = _copy_batch({"INV-1091", "INV-1009"})
    rows_ = list(csv.DictReader(io.StringIO(text)))
    rows_[1]["remit_bank_account"] = rows_[0]["remit_bank_account"]
    out = io.StringIO(); w = csv.DictWriter(out, fieldnames=COLUMNS); w.writeheader(); w.writerows(rows_)
    client.post("/api/upload?name=scam", content=out.getvalue())
    from dashboard.app import shared_accounts
    b = Batches(upload_dir=tmp_path / "uploads")
    flags = shared_accounts(b.get("scam")["csv"], b)
    assert all(f["cross_vendor"] for f in flags.values()) and len(flags) == 2
    assert "one account behind several vendor names" in next(iter(flags.values()))["text"]


def test_callback_sheet_lists_every_bank_hold_with_contact_from_vendor_master(client):
    d = client.get("/api/batches/december").json()
    cb = d["callbacks"]
    held = sorted(i for g in cb for i in g["invoices"])
    assert len(held) == 29 and "INV-1130" not in held                     # unknown vendor: nobody to call back
    assert [g["earliest_due"] for g in cb] == sorted(g["earliest_due"] for g in cb)
    cdw = next(g for g in cb if g["vendor_id"] == "V003")
    assert cdw["invoices"] == ["INV-1136", "INV-1150"] and cdw["contact_email"]
    assert (cdw["invoice_account_last4"], cdw["account_on_file_last4"]) == ("3746", "8317")
    assert all(g["phone_on_file"] is None for g in cb)                    # the master has no phone column
    r = client.get("/api/batches/december/callbacks.csv")
    assert r.status_code == 200 and r.text.splitlines()[0].startswith("earliest_due,vendor_id")
    assert r.text == (ROOT / "output" / "december" / "callback_sheet.csv").read_text()


def test_mass_mismatch_banner_fires_for_december_not_november(client, tmp_path):
    from dashboard.app import DEFAULT_MASS_MISMATCH_SHARE
    assert DEFAULT_MASS_MISMATCH_SHARE == 0.25
    dec = client.get("/api/batches/december").json()["mass_mismatch"]
    assert (dec["count"], dec["invoices"], dec["triggered"]) == (29, 30, True)
    assert "confirm the vendor master is current" in dec["message"]
    nov = client.get("/api/batches/november").json()["mass_mismatch"]
    assert (nov["count"], nov["invoices"], nov["triggered"]) == (3, 120, False) and "message" not in nov
    # The limit is configurable.
    strict = TestClient(create_app(Batches(upload_dir=tmp_path / "u2"), mass_mismatch_share=0.02))
    assert strict.get("/api/batches/november").json()["mass_mismatch"]["triggered"] is True


def test_callback_answers_are_logged_separately_and_change_no_hold(client, tmp_path):
    before = {p: _sha(p) for p in (ROOT / "output").rglob("*") if p.is_file()}
    vendors_before = _sha(ROOT / "data" / "vendor_master.csv")
    cb = client.get("/api/batches/december").json()["callbacks"]
    cdw = next(g for g in cb if g["vendor_id"] == "V003")
    assert cdw["key"] == "V003:3746" and cdw["answer"] is None
    r = client.post("/api/callbacks", json={"batch": "december", "key": "V003:3746", "answer": "confirm", "person": "Pat Lead"})
    assert r.status_code == 200 and r.json()["invoices"] == ["INV-1136", "INV-1150"]
    client.post("/api/callbacks", json={"batch": "december", "key": "V003:3746", "answer": "reject", "person": "Pat Lead",
                                        "note": "vendor says they never changed banks"})
    d = client.get("/api/batches/december").json()
    a = next(g for g in d["callbacks"] if g["key"] == "V003:3746")["answer"]
    assert (a["answer"], a["person"], a["answers"]) == ("reject", "Pat Lead", 2) and a["at"]
    lines = [json.loads(x) for x in (tmp_path / "callbacks.jsonl").read_text().splitlines()]
    assert [x["answer"] for x in lines] == ["confirm", "reject"] and lines[0]["effect"].startswith("recorded only")
    # Nothing the bot wrote, and no hold, changed.
    rows = {r["invoice_id"]: r for r in d["log"]["decisions"]}
    assert rows["INV-1150"]["decision"] == "hold" and rows["INV-1150"]["status_after"] == "on_hold"
    assert {p: _sha(p) for p in (ROOT / "output").rglob("*") if p.is_file()} == before
    assert _sha(ROOT / "data" / "vendor_master.csv") == vendors_before
    # A live run still treats it as held.
    ev = _events(client.post("/api/run", json={"batch": "december", "invoice_id": "INV-1150"}))
    assert next(e for e in ev if e.get("node") == "deciding" and e["type"] == "node")["row"]["already_held"] is True


def test_callback_answers_are_validated(client):
    ok = {"batch": "december", "key": "V003:3746", "answer": "confirm", "person": "Pat"}
    assert client.post("/api/callbacks", json=ok | {"answer": "release"}).status_code == 400
    assert client.post("/api/callbacks", json=ok | {"person": "  "}).status_code == 400
    assert client.post("/api/callbacks", json=ok | {"key": "V999:0000"}).status_code == 404
    assert client.post("/api/callbacks", json=ok | {"key": "V068:4417"}).status_code == 404   # unknown vendor: not on the sheet
    assert client.post("/api/callbacks", json=ok | {"batch": "nope"}).status_code == 404
