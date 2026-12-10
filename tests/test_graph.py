import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import date

import pytest
from mcp import Client

from deciding.agent import DEFAULT_AS_OF, McpActions, run
from invoice_bot.graph import build_graph, initial_state
from matching.matcher import ROOT, Matcher
from payables.system import PayablesSystem
from server import build_server


def in_process(systems):
    """Actions factory: a fresh in-process payments server per run, kept in `systems` for checks."""
    @asynccontextmanager
    async def factory(as_of):
        ps = PayablesSystem(today=as_of)
        systems.append(ps)
        async with Client(build_server(ps)) as client:
            yield McpActions(client)
    return factory


@pytest.fixture(scope="module")
def result():
    systems = []
    state = asyncio.run(build_graph(in_process(systems)).ainvoke(initial_state()))
    return state, systems[0]


def test_graph_has_exactly_two_nodes_in_order():
    g = build_graph(in_process([])).get_graph()
    nodes = set(g.nodes) - {"__start__", "__end__"}
    assert nodes == {"matching", "deciding"}
    edges = {(e.source, e.target) for e in g.edges}
    assert edges == {("__start__", "matching"), ("matching", "deciding"), ("deciding", "__end__")}


def test_matching_node_hands_full_list_to_deciding_node(result):
    state, _ = result
    m = state["mismatch_list"]
    assert m["as_of_date"] == "2026-11-30" and m["summary"]["invoices"] == 120
    assert m["summary"]["with_mismatch"] == 12
    assert state["decision_log"]["mismatch_list"]["generated_at"] == m["generated_at"]


def test_graph_gives_108_pay_6_hold_6_escalate(result):
    state, ps = result
    s = state["decision_log"]["summary"]
    assert (s["invoices"], s["pay"], s["hold"], s["escalate"]) == (120, 108, 6, 6)
    assert s["hold_invoices"] == ["INV-1009", "INV-1014", "INV-1047", "INV-1053", "INV-1091", "INV-1097"]
    assert s["escalate_invoices"] == ["INV-1022", "INV-1031", "INV-1066", "INV-1075", "INV-1102", "INV-1109"]
    assert s["not_executed"] == [] and len(ps.audit) == 120 and all(e["ok"] for e in ps.audit)


def test_graph_decisions_identical_to_deciding_agent_alone(result):
    state, _ = result

    async def direct():
        async with Client(build_server(PayablesSystem(today=DEFAULT_AS_OF))) as client:
            return await run(McpActions(client), DEFAULT_AS_OF, mismatch_list=Matcher(as_of=DEFAULT_AS_OF).run())
    alone = asyncio.run(direct())
    key = lambda log: [(r["invoice_id"], r["decision"], r["reason_code"], r["reason"],
                        r["scheduled_payment_date"]) for r in log["decisions"]]
    assert key(state["decision_log"]) == key(alone)


def test_inv_1091_end_to_end(result):
    state, ps = result
    entry = next(e for e in state["mismatch_list"]["invoices"] if e["invoice_id"] == "INV-1091")
    assert {m["rule"] for m in entry["mismatches"]} == {
        "bank_change_requested", "bank_account_mismatch", "routing_number_mismatch"}
    row = next(r for r in state["decision_log"]["decisions"] if r["invoice_id"] == "INV-1091")
    assert row["decision"] == "hold" and row["reason_code"] == "bank_change_request"
    assert [c["tool"] for c in row["server_calls"]] == ["place_hold"]
    assert ps.invoices["INV-1091"].status == "on_hold"


def test_graph_as_of_is_configurable():
    systems = []
    state = asyncio.run(build_graph(in_process(systems)).ainvoke(initial_state(date(2026, 12, 10))))
    s = state["decision_log"]["summary"]
    assert state["mismatch_list"]["as_of_date"] == "2026-12-10" and systems[0].today == date(2026, 12, 10)
    assert (s["pay"], s["hold"], s["escalate"], s["not_executed"]) == (108, 6, 6, [])


def test_cli_runs_graph_with_server_over_stdio(tmp_path):
    out = subprocess.run([sys.executable, "-m", "invoice_bot", "--out", str(tmp_path)],
                         cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert "108 pay, 6 hold, 6 escalate" in out.stdout
    for f in ("mismatch_list.json", "mismatch_list.csv", "decision_log.json", "decision_log.csv"):
        assert (tmp_path / f).exists()
    audit = [json.loads(l) for l in (tmp_path / "audit_log.jsonl").read_text().splitlines()]
    assert len(audit) == 120 and all(a["ok"] for a in audit)
