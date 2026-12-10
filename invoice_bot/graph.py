"""The invoice bot as a two-node LangGraph graph.

    START -> matching -> deciding -> END

matching  runs the matching agent (matching.matcher.Matcher) and puts the mismatch list in state.
deciding  runs the deciding agent (deciding.agent.run) on that list: the fixed bank guard, the
          pay / hold / escalate rules, every action through the payments server over MCP, and
          the server-refusal fallback. It puts the invoice decision log in state.

The graph adds no rules of its own. Both nodes are deterministic Python; there is no LLM call,
so nothing written on an invoice can steer a decision.
"""
from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from datetime import date
from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph

from deciding.agent import DEFAULT_AS_OF, McpActions, run, stdio_server_params, write_log
from matching.matcher import DEFAULT_INVOICES, DEFAULT_RULES, DEFAULT_VENDORS, Matcher, write_outputs
from payables.system import load_holds

# Opens a connection to the payments server and yields an object with async call(tool, args).
ActionsFactory = Callable[[date], AbstractAsyncContextManager[Any]]


class BotState(TypedDict, total=False):
    as_of: str                       # YYYY-MM-DD run date
    invoices_csv: str
    vendors_csv: str
    rules_path: str
    out_dir: str | None              # where to write the list and the log; None = keep in state only
    holds_path: str | None           # invoices already on hold (decision log or holds file); never re-decided
    mismatch_list: dict[str, Any]    # set by the matching node
    decision_log: dict[str, Any]     # set by the deciding node


class _StdioActions:
    """Default: start server.py as an MCP stdio server with the run date pinned."""

    def __init__(self, as_of: date, audit_path: Path, invoices_csv: Path = DEFAULT_INVOICES,
                 vendors_csv: Path = DEFAULT_VENDORS, holds_path: Path | None = None) -> None:
        self.as_of, self.audit_path = as_of, audit_path
        self.invoices_csv, self.vendors_csv, self.holds_path = invoices_csv, vendors_csv, holds_path

    async def __aenter__(self) -> McpActions:
        from mcp import Client
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        self.audit_path.write_text("")   # one fresh audit trail per run
        self._client = Client(stdio_server_params(self.as_of, self.audit_path.resolve(),
                                                 self.invoices_csv, self.vendors_csv, self.holds_path))
        return McpActions(await self._client.__aenter__())

    async def __aexit__(self, *exc: Any) -> None:
        await self._client.__aexit__(*exc)


def build_graph(actions_factory: ActionsFactory | None = None, audit_path: Path | None = None):
    """Compile the two-node graph. actions_factory lets tests use an in-process server."""

    def factory(as_of: date, state: BotState) -> AbstractAsyncContextManager[Any]:
        if actions_factory is not None:
            return actions_factory(as_of)
        audit = audit_path or Path(state.get("out_dir") or ".") / "audit_log.jsonl"
        holds = state.get("holds_path")
        return _StdioActions(as_of, Path(audit), Path(state["invoices_csv"]), Path(state["vendors_csv"]),
                             Path(holds) if holds else None)

    def matching(state: BotState) -> BotState:
        as_of = date.fromisoformat(state["as_of"])
        mlist = Matcher(Path(state["invoices_csv"]), Path(state["vendors_csv"]), Path(state["rules_path"]), as_of).run()
        if state.get("out_dir"):
            write_outputs(mlist, Path(state["out_dir"]))
        return {"mismatch_list": mlist}

    async def deciding(state: BotState) -> BotState:
        as_of = date.fromisoformat(state["as_of"])
        async with factory(as_of, state) as actions:
            log = await run(actions, as_of, Path(state["invoices_csv"]), Path(state["vendors_csv"]),
                            Path(state["rules_path"]), state["mismatch_list"],
                            existing_holds=load_holds(state.get("holds_path")))
        if state.get("out_dir"):
            write_log(log, Path(state["out_dir"]))
        return {"decision_log": log}

    g = StateGraph(BotState)
    g.add_node("matching", matching)
    g.add_node("deciding", deciding)
    g.add_edge(START, "matching")
    g.add_edge("matching", "deciding")
    g.add_edge("deciding", END)
    return g.compile()


def initial_state(as_of: date = DEFAULT_AS_OF, out_dir: Path | None = None,
                  invoices_csv: Path = DEFAULT_INVOICES, vendors_csv: Path = DEFAULT_VENDORS,
                  rules_path: Path = DEFAULT_RULES, holds_path: Path | None = None) -> BotState:
    return {"as_of": as_of.isoformat(), "invoices_csv": str(invoices_csv), "vendors_csv": str(vendors_csv),
            "rules_path": str(rules_path), "out_dir": str(out_dir) if out_dir else None,
            "holds_path": str(holds_path) if holds_path else None}
