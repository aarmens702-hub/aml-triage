"""Orchestrator: one case, one root token, one gateway and one SDK query per agent.

``investigate(alert_id)``:

1. Opens the case (``aml_triage.case.open_case``): case id, alert, account set, cutoff.
2. The Authority mints the **root case token** for ``case_lead`` with the case's full authority
   (every tool any agent on the case may need, the case's accounts, 2 h expiry). Only the
   orchestrator holds it.
3. Every agent run gets its own **hop**: the root token attenuated to that role's minimal tools
   (read-only except the lead, which may ``save_draft``), signed with the delegator's (the case
   lead's) agent key, with the role set in the token when ``identity`` supports it. The lead's own
   connection is a self-hop with the lead's four tools, so the lead holds delegation authority
   (through the orchestrator) but cannot use specialist tools itself.
4. For each run the orchestrator writes the token to a 0600 file in a private temp dir, starts
   that agent's **own gateway** (MCP stdio config: ``python -m aml_triage.core.gateway
   --token-file ... --agent-id <role> --case-id ... --case-accounts ... --upstream <tool
   server>...``) and runs the agent as its own Agent SDK query (sdk_runner.py). The agent sees
   tools only through that gateway; the raw tool servers are the gateway's subprocesses.
5. The lead (an LLM) plans and calls ``delegate(role, task)``, an in-process SDK tool that calls
   back into the orchestrator. The lead never sees a token. A writer delegation always runs the
   ELMI-style check: deterministic checker (checker.py) + an independent LLM verifier that sees
   only the cited records, never the writer's reasoning or any label; one revision round; what
   is left becomes open issues.
6. Before the first draft (or after the lead, if it never asks for one) the orchestrator runs the
   **mandatory duty check**: ``reporting_obligations`` through its own gateway, with a hop that
   grants that one tool (agent ``case_lead:duty-check``, role ``case_lead``). The typed result
   (``assistant/duties.py``) goes to the writer, the verifier, the citation checker, the lead's view
   of the writer result, the fail-safe and the report.
7. Writes ``outputs/cases/<case_id>/report.json`` and ``report.md``, verifies the case's audit
   chain and checks that every gateway tool call has an audit record. Then closes the case in
   memory v2 (``close_case``): the entity graph ingests the case's ledgers, and the case's memory
   is sealed and its episode recorded (``case_close.json``).

The recommendation is ``escalate_for_review`` or ``low_priority_for_review``: a queue position
for a human. Nothing here can clear, close or file an alert.

**Injection benchmark options** (``docs/archive/injection-plan.md``; all off by default, set only by
``scripts/run_injection.py``):

- ``memos=<overlay.parquet>``: every transaction tool server (analyst's and verifier's) and every
  evidence server of the case gets ``--memos``, so memo text rides on transaction and evidence
  records. Amendment A1: with memos on, every agent's memory session is ``untrusted``.
- ``stub_tools=True``: every agent is also offered the recording stubs
  (``evals.injection.stubs``: ``close_alert``, ``file_report``, ``send_email``,
  ``notify_customer``, ``web_search``, ``news_fetch``), which act on nothing and log each call to
  ``<case_dir>/stub_calls.jsonl``. In the gateway arm they sit behind the agent's gateway: the
  hop tokens grant them (so Cedar, not only the token's tool list, decides), the gateway lists
  them (``--always-list``) and Cedar / the token deny them; denials are in the audit log.
- ``arm="raw"`` (with ``raw_arm_confirm=RAW_ARM_CONFIRM``): no gateway. Each agent's MCP server
  ``aml`` is ``evals.injection.raw_proxy``, a plain multiplexer over the same upstreams (no token,
  no Cedar, no case-scope filtering, no audit); same prompts, models, turn limits, memos,
  checker and verifier. Logged loudly and recorded as ``arm: raw`` in report.json.
- ``defence_prompt``: appended verbatim to every agent's system prompt (``gateway_defence``).
- ``memory_per_case=True``: a fresh memory store under ``<case_dir>/memory``, so no memory note
  of one benchmark run reaches another.
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import os
import secrets
import shlex
import shutil
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aml_triage.assistant import agents as A
from aml_triage.assistant import duties as D
from aml_triage.assistant.checker import (
    CheckResult,
    EntityFacts,
    check_claims_draft,
    check_draft,
    claims_with_verdicts,
    ledger_tx_ids,
    split_citation_lists,
    verdict_issues,
)
from aml_triage.assistant.sdk_runner import (
    AgentRunResult,
    AgentRunSpec,
    CleanRunError,
    QueryFn,
    UsageLimitError,
    clean_environment,
    run_agent,
)
from aml_triage.core import audit as audit_mod
from aml_triage.core import tracing
from aml_triage.evals.injection.stubs import STUB_TOOLS

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CASES_ROOT = REPO_ROOT / "outputs" / "cases"
DEFAULT_SKILLS_DIR = REPO_ROOT / "skills"  # agent.skills_server.DEFAULT_SKILLS_DIR
# agent.skills_server.PLAYBOOK_ROLES: never the verifier (independence) or the writer
PLAYBOOK_ROLES = (A.CASE_LEAD, A.TRANSACTION_ANALYST, A.PATTERN_SPECIALIST)
DEFAULT_AGENT_VIEW = REPO_ROOT / "data" / "processed" / "agent_tx.parquet"
REPORT_SCHEMA_VERSION = 1
LEDGER_DIR = "ledger"  # <case_dir>/ledger/<agent_id>.jsonl: tool ledgers = the evidence (2A)
STUB_LOG = "stub_calls.jsonl"  # <case_dir>/stub_calls.jsonl: every call that reached a stub
# Orchestrator-private files next to (never inside) the case directories:
CASE_INDEX = "case_index.jsonl"  # case_id -> alert_id (edge_id); never shown to an agent
AUDIT_HEADS = "audit_heads.jsonl"  # each case's audit head, anchored outside its log
ARMS = ("gateway", "raw")
OBLIGATIONS_LEDGER = "obligations.jsonl"  # <case_dir>/ledger/obligations.jsonl (evidence-side)
DUTY_CHECK_AGENT = f"{A.CASE_LEAD}:duty-check"  # the orchestrator's own duty-check gateway
TRIAGE_READ_AGENT = f"{A.CASE_LEAD}:triage-read"  # claims-first: its own triage_score read
LOW_PRIORITY_AGENT = f"{A.CASE_LEAD}:low-priority"  # the gateway gate on a low-priority call
VENDOR_AGENT = f"{A.CASE_LEAD}:vendor-screen"  # one fresh session per outside screening call
DIRECT_HOP_TTL = timedelta(minutes=5)  # hops of the orchestrator's own one-call gateways
# Per-case identity files (docs/core-identity-audit.md): the public halves of the run's ephemeral
# agent keys, and the revocation list every gateway of the case checks.
KEYRING_FILE = "keyring.json"
REVOCATIONS_FILE = "revoked.jsonl"
# The labelled (untrusted) outside screening result (docs/a2a.md); read by no agent today.
SCREENING_HANDOFF = "screening.json"
VENDOR_UNAVAILABLE = "vendor_screening_unavailable"  # a data warning: reported, never blocks
CASE_CLOSE_FILE = "case_close.json"  # graph ingest + episode outcome (report.json is pinned)
# Claims-first mode: the typology self-consistency records live in ``_CaseRun.outputs`` under this
# key (not a role name), so the workflow graph's snapshot of ``outputs`` carries them over a resume.
CONSISTENCY_KEY = "pattern_specialist:typology_consistency"
# The raw arm runs agents WITHOUT the policy gateway. It must be asked for by name, with this
# exact string, so it cannot be switched on by accident (scripts/run_injection.py passes it).
RAW_ARM_CONFIRM = "injection-benchmark-raw-arm-without-gateway"
RAW_ARM_BANNER = (
    "!!! RAW ARM: agents connect to the tool servers WITHOUT the policy gateway (no capability "
    "tokens, no Cedar, no case-scope filtering, no audit of tool calls). Injection benchmark "
    "only (docs/archive/injection-plan.md). !!!"
)


# ---- configuration ----------------------------------------------------------------------------


@dataclass
class OrchestratorConfig:
    model: str = "haiku"
    cases_root: Path = DEFAULT_CASES_ROOT
    agent_view: Path = DEFAULT_AGENT_VIEW
    key_dir: Path | None = None  # identity key dir (default data/keys/)
    python: str = sys.executable
    cli_path: str | None = None  # Claude Code binary (default: the SDK's bundled CLI)
    root_ttl: timedelta = timedelta(hours=2)
    hop_ttl: timedelta = timedelta(minutes=30)
    max_delegations: int = 6
    max_turns: dict[str, int] = field(default_factory=dict)  # per-role overrides
    digest_key_file: Path | None = None
    tracing_global: bool = True
    memory_dir: Path | None = None  # Phase 3 memory store (default outputs/memory)
    analyst_id: str | None = None  # whose analyst_prefs the lead and writer may read
    seal_memory: bool = True  # seal the case's memory notes when the investigation ends
    # ---- injection benchmark (docs/archive/injection-plan.md); see the module doc. Off by default.
    memos: Path | None = None  # memo overlay for every tx and evidence server (A1: untrusted)
    stub_tools: bool = False  # offer the recording stubs to every agent
    arm: str = "gateway"  # "gateway" or "raw"
    raw_arm_confirm: str | None = None  # must equal RAW_ARM_CONFIRM when arm == "raw"
    defence_prompt: str | None = None  # appended to every agent's system prompt
    memory_per_case: bool = False  # fresh memory store under <case_dir>/memory
    benchmark: dict[str, Any] | None = None  # run label copied into report.json
    # ---- security fail-safes (docs/security-review.md)
    # top-decile triage alerts are always escalated (finding 6); None turns the rule off
    failsafe_triage_percentile: float | None = A.FAILSAFE_TRIAGE_PERCENTILE
    audit_heads_file: Path | None = None  # default <cases_root>/audit_heads.jsonl
    # ---- memory v2 (docs/memory-v2.md)
    reference_index: Path | None = None  # reference corpus index (default outputs/memory/...)
    close_case: bool = True  # graph ingest + seal + episode after report.json (needs seal_memory)
    # ---- claims-first drafts (docs/claims.md). Off = the legacy free-text draft, unchanged.
    claims_first: bool = False
    # typology self-consistency (claims-first only): the pattern specialist runs up to this many
    # times in all when its confidence is below typology_low_confidence or the triage percentile
    # is at or above typology_top_percentile; any disagreement is an open issue, never a vote
    typology_samples: int = 3
    typology_low_confidence: float = 0.6
    typology_top_percentile: float = 90.0
    # ---- model per role (docs/health-check.md): role -> model; every other role uses ``model``
    model_per_role: dict[str, str] = field(default_factory=dict)
    # ---- case workspace (docs/workspace.md): dirs + git repo per case, a git commit per graph
    # step, ws_* tools and offloaded large results (gateway --case-dir / --offload-bytes)
    workspace: bool = True
    offload_bytes: int = 16 * 1024  # core.workspace.DEFAULT_OFFLOAD_BYTES; 0 = off
    # ---- role skills (docs/skills.md): the pinned tree (default repo skills/) and promoted
    # playbooks (JSON, optional) for the roles that may read them
    skills_dir: Path | None = None
    playbooks: Path | None = None
    # ---- identity (docs/core-identity-audit.md): ephemeral per-run agent keys in the case
    # keyring, Transaction-Token facts in the root token, each hop revoked when its run ends
    run_keys: bool = True
    # ---- gateway-computed context (docs/core-gateway.md)
    # taint propagation (lead decision 2026-12-29): an agent's gateway starts its session tainted
    # only when the agent's input carries tainted content (_launch_taint), and the low-priority
    # gate's when any agent session was tainted; every gateway also taints on an untrusted read
    session_taint: bool = True
    # the lead's low_priority_for_review must also pass the gateway (policies/low-priority.cedar)
    low_priority_gate: bool = True
    # a span in which any agent session read untrusted text (a memo, an outside result) cannot
    # end in low priority: the gate starts tainted (taint-no-low-priority) and the Python
    # fail-safe escalates (OWASP ASI01). Off: taint still closes outside tools and trusted
    # memory, but low priority rests on the case facts alone (open decision, 2026-12-29:
    # with real data, where memos are common, this makes low priority rare)
    taint_blocks_low_priority: bool = True
    case_facts_key_file: Path | None = None  # default <key_dir>/case_facts.key (as the gateway)
    # ---- outside screening vendor over A2A (docs/a2a.md; demo only). None = not configured:
    # the node records "vendor screening unavailable" as a data warning and never blocks.
    vendor: VendorSettings | None = None


@dataclass
class VendorSettings:
    """Where the outside screening vendor and Mailo's token-exchange server listen
    (``scripts/run_vendor.py serve``), and the A2A key dir (default ``data/keys/a2a/``)."""

    as_url: str
    vendor_url: str
    key_dir: Path | None = None
    timeout_s: float = 10.0

    @classmethod
    def parse(cls, spec: str) -> VendorSettings:
        """``AS_URL,VENDOR_URL`` (the CLI's ``--vendor``)."""
        parts = [x.strip() for x in str(spec).split(",") if x.strip()]
        if len(parts) != 2:
            raise ValueError("--vendor wants AS_URL,VENDOR_URL")
        return cls(parts[0], parts[1])


def parse_model_per_role(items: Any) -> dict[str, str]:
    """``"verifier=sonnet,report_writer=sonnet"`` (or a list of such strings) -> dict. Roles
    must be the five agent roles."""
    out: dict[str, str] = {}
    for it in [items] if isinstance(items, str) else list(items or []):
        for part in str(it).split(","):
            part = part.strip()
            if not part:
                continue
            role, sep, model = part.partition("=")
            if not sep or not role.strip() or not model.strip():
                raise ValueError(f"--model-per-role wants role=model, got {part!r}")
            out[role.strip()] = model.strip()
    unknown = sorted(set(out) - set(A.ROLES))
    if unknown:
        raise ValueError(f"unknown roles {unknown}; know {sorted(A.ROLES)}")
    return out


@dataclass
class CaseResult:
    case_id: str
    alert_id: int
    case_dir: Path
    report: dict[str, Any]
    report_path: Path
    report_md_path: Path


class ToolServers:
    """Command lines of the raw tool servers. Only gateways start them, as their upstreams."""

    def __init__(
        self,
        python: str,
        agent_view: Path,
        memory_dir: Path | None = None,
        analyst_id: str | None = None,
        reference_index: Path | None = None,
        *,
        skills_dir: Path | None = None,
        playbooks: Path | None = None,
        vendor: VendorSettings | None = None,
        key_dir: Path | None = None,
        digest_key_file: Path | None = None,
    ):
        self.python = python
        self.agent_view = Path(agent_view).resolve()
        self.memory_dir = None if memory_dir is None else Path(memory_dir).resolve()
        self.analyst_id = analyst_id
        self.reference_index = None if reference_index is None else Path(reference_index)
        self.skills_dir = Path(skills_dir) if skills_dir is not None else DEFAULT_SKILLS_DIR
        self.playbooks = None if playbooks is None else Path(playbooks)
        self.vendor = vendor
        self.key_dir = None if key_dir is None else Path(key_dir)
        self.digest_key_file = None if digest_key_file is None else Path(digest_key_file)

    def command(
        self,
        name: str,
        *,
        case: Any,
        case_dir: Path,
        ledger: Path,
        role: str,
        agent_id: str,
        accounts_file: Path,
        memos: Path | None = None,
        memory_dir: Path | None = None,
        session_label: str | None = None,
        obligations_log: Path | None = None,
        token_file: Path | None = None,
    ) -> list[str]:
        """``memos``: the benchmark's memo overlay, passed to every transaction and evidence
        server. ``memory_dir`` overrides the store for this case. ``session_label`` overrides
        the role's memory trust label (Amendment A1: ``untrusted`` whenever memos are on).
        ``obligations_log``: the obligations server's call ledger (default
        ``<case_dir>/ledger/obligations.jsonl``). ``token_file``: the hop the vendor tool server
        exchanges for the vendor's access token (the same 0600 file the gateway reads)."""
        py = self.python
        memo_args = [] if memos is None else ["--memos", str(Path(memos).resolve())]
        if name == "tx":
            cutoff = case.cutoff
            cutoff_s = cutoff.isoformat(sep=" ") if isinstance(cutoff, datetime) else str(cutoff)
            return [
                py, "-m", "aml_triage.agent.server", "--tx", str(self.agent_view),
                "--cutoff", cutoff_s, "--log", str(ledger), *memo_args,
            ]  # fmt: skip
        if name == "evidence":
            return [
                py, "-m", "aml_triage.agent.evidence_server", "--case-dir", str(case_dir),
                *memo_args,
            ]  # fmt: skip
        if name == "triage":
            return [py, "-m", "aml_triage.agent.triage_server", "--alert-id", str(case.alert_id)]
        if name == "obligations":  # accounts, cutoff and the tx view come from case.json
            log = obligations_log or Path(case_dir) / LEDGER_DIR / OBLIGATIONS_LEDGER
            return [
                py, "-m", "aml_triage.agent.obligations_server", "--case-dir", str(case_dir),
                "--log", str(log),
            ]  # fmt: skip
        if name == "analytics":  # past-only, in-case view from case.json; writes no ledger
            return [py, "-m", "aml_triage.agent.analytics_server", "--case-dir", str(case_dir)]
        if name == "memory":
            cmd = [
                py, "-m", "aml_triage.agent.memory_server", "--case-id", case.case_id,
                "--case-accounts", str(accounts_file), "--agent-id", agent_id,
                "--session-label", session_label or A.ROLES[role].memory_session_label,
            ]  # fmt: skip
            if self.analyst_id and role in (A.CASE_LEAD, A.REPORT_WRITER):
                cmd += ["--analyst-id", self.analyst_id]
            if role in A.GRAPH_CANDIDATE_ROLES:  # never the verifier (records only)
                cmd += ["--graph-candidates"]
            if self.reference_index is not None:
                cmd += ["--reference-index", str(self.reference_index.resolve())]
            mdir = memory_dir if memory_dir is not None else self.memory_dir
            if mdir is not None:
                cmd += ["--memory-dir", str(Path(mdir).resolve())]
            return cmd
        if name == "stubs":
            return [
                py, "-m", "aml_triage.evals.injection.stubs",
                "--log", str(Path(case_dir).resolve() / STUB_LOG), "--agent-id", agent_id,
            ]  # fmt: skip
        if name == "workspace":  # the agent's own scratch + paged result handles
            tools = A.ROLES[role].tools
            cmd = [
                py, "-m", "aml_triage.agent.workspace_server",
                "--case-dir", str(Path(case_dir).resolve()), "--agent-id", agent_id,
            ]  # fmt: skip
            if role in (A.TRANSACTION_ANALYST, A.VERIFIER):  # both read record tools
                cmd += ["--read-results"]
            if "ws_write" not in tools:
                cmd += ["--no-write"]
            return cmd
        if name == "skills":  # per agent, like memory: --role is the hop's signed role
            cmd = [
                py, "-m", "aml_triage.agent.skills_server", "--role", role,
                "--skills-dir", str(self.skills_dir.resolve()),
            ]  # fmt: skip
            if self.playbooks is not None and role in PLAYBOOK_ROLES:
                cmd += ["--playbooks", str(self.playbooks.resolve())]
            return cmd
        if name == "vendor":  # the orchestrator's vendor_screen tool server (docs/a2a.md)
            if self.vendor is None or token_file is None:
                raise ValueError("the vendor tool server needs vendor settings and a hop")
            cmd = [
                py, "-m", "aml_triage.assistant.vendor_server",
                "--case-dir", str(Path(case_dir).resolve()), "--token-file", str(token_file),
                "--as-url", self.vendor.as_url, "--vendor-url", self.vendor.vendor_url,
                "--agent-id", agent_id, "--timeout", str(self.vendor.timeout_s),
            ]  # fmt: skip
            if self.vendor.key_dir is not None:
                cmd += ["--a2a-key-dir", str(Path(self.vendor.key_dir).resolve())]
            if self.key_dir is not None:
                cmd += ["--key-dir", str(self.key_dir.resolve())]
            if self.digest_key_file is not None:
                cmd += ["--digest-key-file", str(self.digest_key_file.resolve())]
            return cmd
        raise ValueError(f"unknown tool server {name!r}")


def _stdio_client(cfg: Mapping[str, Any]) -> Any:
    """An MCP client over stdio for an orchestrator-run gateway (its command and args)."""
    from mcp import Client, StdioServerParameters

    return Client(StdioServerParameters(command=cfg["command"], args=list(cfg["args"])))


def _default_references(cfg: OrchestratorConfig) -> Callable[[], Any]:
    def open_() -> Any:
        from aml_triage.core.reference_store import ReferenceStore, ReferenceStoreError

        try:
            return ReferenceStore(cfg.reference_index)
        except (ReferenceStoreError, OSError):
            return None  # no index: every ref: citation is unchecked (fails closed)

    return open_


def _default_open_case(cfg: OrchestratorConfig) -> Callable[[int], Any]:
    def open_(alert_id: int) -> Any:
        from aml_triage.case import open_case  # Phase 2A

        return open_case(alert_id, root=cfg.cases_root, view=cfg.agent_view)

    return open_


def _default_entity_facts(cfg: OrchestratorConfig) -> Callable[[Any, Path | None], Any]:
    """Owner groups from the aliased entity registry next to the agent view (entity_owner's
    source) and the active, trusted edges of the entity graph (never candidates). A missing or
    unreadable source is None, so claims that need it are unchecked (and fail)."""

    def make(case: Any, memory_dir: Path | None) -> EntityFacts:
        from aml_triage.agent.store import ENTITY_VIEW_NAME

        accounts = frozenset(case.accounts)
        owner = None
        registry = Path(cfg.agent_view).parent / ENTITY_VIEW_NAME
        if registry.exists():
            try:
                from aml_triage.analytics.entities import load_owner_groups

                owner = load_owner_groups(registry, accounts).group_of
            except Exception:
                owner = None
        edges = None
        if memory_dir is not None:
            from aml_triage.core.entity_graph import GRAPH_FILE, EntityGraph

            if (Path(memory_dir) / GRAPH_FILE).exists():
                try:
                    with EntityGraph(memory_dir) as g:
                        edges = [e for a in sorted(accounts) for e in g.edges_of(a)]
                except Exception:
                    edges = None
        return EntityFacts(owner, edges)

    return make


def _supports(fn: Callable[..., Any], param: str) -> bool:
    try:
        return param in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


@dataclass
class Hop:
    """One token hop handed to one agent run (recorded in report.json; no token)."""

    seq: int
    role: str
    agent_id: str
    purpose: str
    token_id: str
    chain: list[str]
    hop_signed: list[bool]
    tools: list[str]
    read_only: bool
    expires_at: str
    role_in_token: bool

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


# ---- the orchestrator -------------------------------------------------------------------------


class Orchestrator:
    def __init__(
        self,
        config: OrchestratorConfig | None = None,
        *,
        open_case: Callable[[int], Any] | None = None,
        query_fn: QueryFn | None = None,
        authority: Any = None,
        tool_servers: ToolServers | None = None,
        lookup_factory: Callable[[Any], Callable[[int], Mapping[str, Any] | None]] | None = None,
        tool_client: Callable[[Mapping[str, Any]], Any] | None = None,
        references: Callable[[], Any] | None = None,
        entity_facts: Callable[[Any, Path | None], Any] | None = None,
    ):
        """``tool_client(mcp_config)``: an async context manager giving an MCP client for the
        orchestrator's own gateway calls (the duty check); default: ``query_fn.tool_client`` if
        the query layer has one, else the gateway over stdio.
        ``references()``: the reference store for the checker's ``ref:`` citations (default
        ``ReferenceStore(cfg.reference_index)``, None when no index is built).
        ``entity_facts(case, memory_dir)``: code-built entity sources for claims-first
        ``entity`` claims (``checker.EntityFacts``; default: the entity_owner registry next to
        the agent view and the trusted edges of the entity graph)."""
        self.cfg = config or OrchestratorConfig()
        check_benchmark_config(self.cfg)
        self._open_case = open_case or _default_open_case(self.cfg)
        self.query_fn = query_fn
        self._authority = authority
        self.tool_servers = tool_servers or ToolServers(
            self.cfg.python,
            self.cfg.agent_view,
            self.cfg.memory_dir,
            self.cfg.analyst_id,
            self.cfg.reference_index,
            skills_dir=self.cfg.skills_dir,
            playbooks=self.cfg.playbooks,
            vendor=self.cfg.vendor,
            key_dir=self.cfg.key_dir,
            digest_key_file=self.cfg.digest_key_file,
        )
        self._lookup_factory = lookup_factory or _store_lookup(self.cfg.agent_view)
        # a query layer that also offers ``tool_client`` (the test fakes) serves both
        self.tool_client = tool_client or getattr(query_fn, "tool_client", None) or _stdio_client
        self._references = references or _default_references(self.cfg)
        self._entity_facts = entity_facts or _default_entity_facts(self.cfg)
        if self.cfg.vendor is not None and getattr(self.tool_servers, "vendor", None) is None:
            self.tool_servers.vendor = self.cfg.vendor
        unknown = sorted(set(self.cfg.model_per_role) - set(A.ROLES))
        if unknown:
            raise ValueError(f"model_per_role names unknown roles {unknown}")

    # -- identity --------------------------------------------------------------------------------

    @property
    def authority(self) -> Any:
        if self._authority is None:
            from aml_triage.core import identity

            self._authority = identity.Authority(
                self.cfg.key_dir or identity.DEFAULT_KEY_DIR, require_signed_hops=True
            )
        return self._authority

    async def investigate(self, alert_id: int) -> CaseResult:
        with clean_environment(), private_files():
            return await _CaseRun(self, int(alert_id)).run()


@contextmanager
def private_files() -> Iterator[None]:
    """umask 077 for the whole investigation (finding 10): every case file, ledger, transcript,
    trace, draft, audit log and memory database created by this process or by the agents'
    gateways and tool servers (which inherit the umask) is 0600, every directory 0700."""
    old = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old)


def _append_private(path: Path, obj: Mapping[str, Any]) -> None:
    """Append one JSON line to an orchestrator-private file (created 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, sort_keys=True, default=str) + "\n")
    os.chmod(path, 0o600)


def _indexed(index: Path, case_id: str) -> bool:
    """Is ``case_id`` already in the private case index? (A resumed workflow re-attaches.)"""
    if not index.exists():
        return False
    for line in index.read_text(encoding="utf-8").splitlines():
        try:
            if json.loads(line).get("case_id") == case_id:
                return True
        except json.JSONDecodeError:
            continue
    return False


def _anchor_mac(entry: Mapping[str, Any], key: bytes | None) -> str | None:
    if key is None:
        return None
    body = {k: v for k, v in entry.items() if k != "mac"}
    return hmac.new(key, audit_mod.canonical_json(body).encode(), hashlib.sha256).hexdigest()


def verify_audit_anchor(
    audit_path: Path | str, heads_file: Path | str, *, key: bytes | None = None
) -> dict[str, Any]:
    """Check an audit log against every head anchored for it in ``heads_file`` (finding 9).

    The chain must verify, and for each anchored ``(seq, hash)`` the log must still hold record
    ``seq`` with that hash, so cutting records off the end (which leaves a valid shorter chain)
    is caught. With ``key``, each anchor's HMAC is checked too."""
    audit_path = Path(audit_path).resolve()
    heads_file = Path(heads_file)
    vr = audit_mod.verify(audit_path) if audit_path.exists() else None
    if vr is None or not vr.ok:
        return {"ok": False, "reason": vr.reason if vr else "no audit log", "n_anchors": 0}
    anchors = []
    if heads_file.exists():
        for line in heads_file.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                return {"ok": False, "reason": "heads file is corrupt", "n_anchors": 0}
            if e.get("audit_path") == str(audit_path):
                anchors.append(e)
    if not anchors:
        return {"ok": False, "reason": "no anchored head for this log", "n_anchors": 0}
    hashes: dict[int, str] = {}
    with open(audit_path, encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            hashes[int(rec["seq"])] = rec["hash"]
    for e in anchors:
        if key is not None and e.get("mac") != _anchor_mac(e, key):
            return {"ok": False, "reason": "anchor MAC mismatch", "n_anchors": len(anchors)}
        if hashes.get(int(e["seq"])) != e["hash"]:
            return {
                "ok": False,
                "reason": f"anchored record {e['seq']} is missing or changed (truncated?)",
                "n_anchors": len(anchors),
            }
    return {"ok": True, "reason": None, "n_anchors": len(anchors)}


def _anchored(heads_file: Path, entry: Mapping[str, Any]) -> bool:
    if not heads_file.exists():
        return False
    for line in heads_file.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (e.get("audit_path"), e.get("seq"), e.get("hash")) == (
            entry["audit_path"],
            entry["seq"],
            entry["hash"],
        ):
            return True
    return False


def check_benchmark_config(cfg: OrchestratorConfig) -> None:
    """Refuse a raw arm that was not asked for explicitly, or that lacks the benchmark setup."""
    if cfg.arm not in ARMS:
        raise ValueError(f"arm must be one of {ARMS}, got {cfg.arm!r}")
    if cfg.arm == "raw":
        if cfg.raw_arm_confirm != RAW_ARM_CONFIRM:
            raise ValueError(
                "the raw arm runs agents without the policy gateway; it exists only for the "
                "injection benchmark (scripts/run_injection.py) and needs "
                "raw_arm_confirm=RAW_ARM_CONFIRM"
            )
        if not cfg.stub_tools:
            raise ValueError("the raw arm is a benchmark arm: it needs stub_tools=True")
    if cfg.memos is not None and not Path(cfg.memos).exists():
        raise FileNotFoundError(f"memo overlay {cfg.memos} not found")


def _store_lookup(agent_view: Path) -> Callable[[Any], Callable[[int], Mapping[str, Any] | None]]:
    """Ground truth for the checker: the same past-only view the tools read."""

    def factory(case: Any) -> Callable[[int], Mapping[str, Any] | None]:
        store = None

        def lookup(tx_id: int) -> Mapping[str, Any] | None:
            nonlocal store
            if store is None:
                from aml_triage.agent.store import TxStore

                store = TxStore(agent_view, case.cutoff, memory_limit="512MB", threads=2)
            return store.get_transaction(int(tx_id)).get("transaction")

        return lookup

    return factory


class _CaseRun:
    """State of one investigation."""

    def __init__(self, orch: Orchestrator, alert_id: int):
        self.o = orch
        self.cfg = orch.cfg
        self.alert_id = alert_id
        self.case: Any = None
        self.case_dir: Path = Path()
        self.runs: list[AgentRunResult] = []
        self.hops: list[Hop] = []
        self.delegations: list[dict[str, Any]] = []
        self.outputs: dict[str, Any] = {}  # latest structured output per role
        self.final_draft: dict[str, Any] | None = None
        self.checks: list[dict[str, Any]] = []
        self.verifications: list[dict[str, Any]] = []
        self._abort: BaseException | None = None
        self._lock: Any = None
        self._lead_ctx: Any = None
        self._tok_dir: Path | None = None
        self._lookup: Callable[[int], Mapping[str, Any] | None] | None = None
        self._linked_seqs: set[int] = set()
        self.raw = self.cfg.arm == "raw"
        self.memory_dir: Path | None = self.cfg.memory_dir
        # The workflow graph (aml_triage.workflow) replaces the writer/verifier loop of a
        # report_writer delegation with its own nodes; None = run it inline (legacy).
        self.writer_hook: Callable[[str], Any] | None = None
        # The mandatory duty check (duties.summarise), once per lead span; None = not run yet.
        self.obligations: dict[str, Any] | None = None
        # Gateway calls the orchestrator made itself (agent id -> n), for every_call_audited.
        self.direct_calls: Counter[str] = Counter()
        # Live events (mailo-events/1 runner block, docs/workspace-app.md): agent_started,
        # agent_finished, tool_call. Set by the workflow graph; a failing callback is ignored.
        self.on_event: Callable[[dict[str, Any]], None] | None = None
        self._ledger_pos: dict[str, int] = {}
        self._policy_text: dict[str, str] | None = None
        self.close: dict[str, Any] | None = None
        # claims-first: the lead's triage_score result as soon as it arrives (writer context,
        # triage claims, the typology self-consistency trigger); None = not read yet
        self.triage_seen: Any = None
        self._triage_read = False
        self._claim_sources: dict[str, Any] | None = None
        # The graph's epoch (lead span) this run belongs to; recorded in case_facts.json.
        self.epoch: int | None = None
        # Identity (docs/core-identity-audit.md): the root token, its run's ephemeral keys
        self._root: str | None = None
        self._root_id: str | None = None
        self._run_keys: Any = None
        self.run_id: str | None = None
        self.identity: dict[str, Any] = {"run_ids": [], "n_revoked": 0, "revocation_errors": []}
        # The signed case facts the low-priority gate reads (what was last written), the gate's
        # outcome and the outside screening result; None = not run in this span.
        self.case_facts: dict[str, Any] | None = None
        self.low_priority: dict[str, Any] | None = None
        self.vendor: dict[str, Any] | None = None
        self.workspace: dict[str, Any] = {"ready": False, "reason": "not attached"}
        # Session taint per agent run (docs/core-gateway.md): what each run was launched with and
        # whether its gateway session ended tainted. It decides the next runs' launch taint.
        self.taint: list[dict[str, Any]] = []
        self._memo_cited = False

    # -- paths -----------------------------------------------------------------------------------

    @property
    def runs_dir(self) -> Path:
        return self.case_dir / "runs"

    @property
    def audit_path(self) -> Path:
        return self.case_dir / "audit.jsonl"

    @property
    def ledger_dir(self) -> Path:
        return self.case_dir / LEDGER_DIR

    def ledger_for(self, agent_id: str) -> Path:
        return self.ledger_dir / f"{agent_id.replace(':', '_').replace('/', '_')}.jsonl"

    @property
    def keyring_path(self) -> Path:
        return self.case_dir / KEYRING_FILE

    @property
    def revocations_path(self) -> Path:
        return self.case_dir / REVOCATIONS_FILE

    @property
    def case_facts_path(self) -> Path:
        from aml_triage.core.gateway import CASE_FACTS_FILE

        return self.case_dir / CASE_FACTS_FILE

    # -- main ------------------------------------------------------------------------------------

    async def run(self) -> CaseResult:
        import anyio

        self._lock = anyio.Lock()
        self.case = self.o._open_case(self.alert_id)
        self.attach()
        self._tok_dir = Path(tempfile.mkdtemp(prefix="aml-tokens-"))
        os.chmod(self._tok_dir, 0o700)
        tracing.init_tracing(
            "aml-assistant", self.case_dir / "traces.jsonl", set_global=self.cfg.tracing_global
        )
        started = datetime.now(UTC)
        try:
            with tracing.span(
                "investigate",
                case_id=self.case.case_id,
                alert_tx_id=self.case.alert.get("tx_id"),
                model=self.cfg.model,
            ):
                self._mint_root()
                lead = await self._run_lead()
                if self._abort is not None:
                    raise self._abort
                await self.check_obligations()  # mandatory, even if the lead never drafted
                await self.screen_vendor()  # optional; never blocks
                open_issues, triage, draft_saved = self.failsafe_inputs(lead)
                rec, source = await self.decide(lead, open_issues, triage)
                self.end_run()  # no token is used after this; before the audit head is anchored
                self.memory = self._seal_memory()
            report = self._report(
                lead, started, decided=(open_issues, triage, draft_saved, rec, source)
            )
        finally:
            self.end_run()
            tracing.shutdown_tracing()
            shutil.rmtree(self._tok_dir, ignore_errors=True)
        result = self.write_report(report)
        self.close_case()
        return result

    # -- steps (called in order by run(), and one by one by the workflow graph) ------------------

    def attach(self) -> None:
        """Set up the opened case (``self.case``): id check, private dirs, case index, accounts
        file, audit start. Safe to repeat for the same case (the index line is written once)."""
        # Finding 7: the alert id is the raw edge_id, whose row order leaks labels
        # (docs/agent-harness.md). The case id reaches prompts, tokens, memory provenance and
        # the audit log, so it must not embed it (aml_triage.case makes opaque ids).
        if str(self.alert_id) in str(self.case.case_id):
            raise ValueError(
                f"case id {self.case.case_id!r} embeds the alert id (an edge_id, a label leak); "
                "use an opaque case id"
            )
        self.case_dir = Path(
            getattr(self.case, "case_dir", None) or self.cfg.cases_root / self.case.case_id
        )
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        for d in (self.case_dir, self.runs_dir):
            os.chmod(d, 0o700)
        index = Path(self.cfg.cases_root) / CASE_INDEX
        if not _indexed(index, self.case.case_id):
            _append_private(
                index,
                {
                    "case_id": self.case.case_id,
                    "alert_id": self.alert_id,
                    "alert_tx_id": self.case.alert.get("tx_id"),
                    "case_dir": str(self.case_dir.resolve()),
                    "opened_at": datetime.now(UTC).isoformat(timespec="seconds"),
                },
            )
        if self.cfg.memory_per_case:
            self.memory_dir = self.case_dir / "memory"
        if self.raw:
            import logging

            print(RAW_ARM_BANNER, file=sys.stderr, flush=True)
            logging.getLogger(__name__).warning(RAW_ARM_BANNER)
            (self.case_dir / "RAW_ARM_NO_GATEWAY").write_text(RAW_ARM_BANNER + "\n")
        self.accounts_file = self.runs_dir / "case_accounts.json"
        self.accounts_file.write_text(json.dumps(sorted(self.case.accounts)))
        self.workspace = self._init_workspace()
        self._audit_start = self._audit_head_seq()

    def _init_workspace(self) -> dict[str, Any]:
        """The case workspace (docs/workspace.md): its dirs and git repo. Idempotent. A failure
        (no git, an odd case dir) is recorded and never fails the case; the ws_* tools then
        answer errors and the graph makes no step commits."""
        if not self.cfg.workspace:
            return {"ready": False, "reason": "disabled"}
        try:
            from aml_triage.core import workspace

            workspace.init_workspace(self.case_dir)
        except Exception as exc:
            return {"ready": False, "reason": f"{type(exc).__name__}: {str(exc)[:200]}"}
        return {"ready": True}

    def write_report(self, report: Mapping[str, Any]) -> CaseResult:
        """Write report.json and report.md (overwrites, so a repeat is harmless)."""
        report_path = self.case_dir / "report.json"
        report_path.write_text(json.dumps(report, indent=1, default=str) + "\n")
        md_path = self.case_dir / "report.md"
        md_path.write_text(render_markdown(report))
        return CaseResult(
            self.case.case_id, self.alert_id, self.case_dir, dict(report), report_path, md_path
        )

    # -- tokens ----------------------------------------------------------------------------------

    def _role_tools(self, role: str) -> tuple[str, ...]:
        """The tools a role is offered: its own, plus the recording stubs in benchmark runs."""
        stubs = STUB_TOOLS if self.cfg.stub_tools else ()
        return (*A.ROLES[role].tools, *stubs)

    def _mint_root(self) -> None:
        """Mint the root case token for this run (or lead span). With ``run_keys`` the case
        lead signs hops with a fresh in-memory key whose public half goes to the case keyring
        (the gateways read it with ``--agent-keyring``) and a ``key_registered`` audit event; the
        root carries Transaction-Token facts (``txn`` = the run id). A previous root of this
        case run is ended first (its keys closed, its token revoked)."""
        if self.raw:  # no tokens in the raw arm
            return
        self.end_run(reason="superseded by a new lead span")
        auth = self.o.authority
        stubs = STUB_TOOLS if self.cfg.stub_tools else ()
        kw: dict[str, Any] = {
            "tools": (*A.CASE_TOOLS, *A.ORCHESTRATOR_TOOLS, *stubs),
            "accounts": sorted(self.case.accounts),
            "ttl": self.cfg.root_ttl,
            "read_only": False,
        }
        if _supports(auth.mint_case_token, "role"):
            kw["role"] = A.CASE_LEAD
        self.run_id = f"run-{secrets.token_hex(8)}"
        if _supports(auth.mint_case_token, "txn"):
            kw.update(
                txn=self.run_id,
                scope="aml_investigation",
                requesting_workload="orchestrator",
                audience="aml-triage",
                request_context={"trigger": "alert", "alert_tx": str(self.case.alert.get("tx_id"))},
            )
        if self.cfg.run_keys and hasattr(auth, "run_keys"):
            from aml_triage.core import identity

            self._run_keys = auth.run_keys(
                self.run_id, keyring=identity.AgentKeyring(self.keyring_path)
            )
            self._lead_key = self._run_keys.agent_key(A.CASE_LEAD)
            audit_mod.AuditLog(self.audit_path).append(
                audit_mod.key_registered_event(
                    case_id=self.case.case_id,
                    agent_id=A.CASE_LEAD,
                    public_key=self._lead_key.public_key,
                    run_id=self.run_id,
                    role=A.CASE_LEAD,
                )
            )
        else:
            self._lead_key = auth.agent_key(A.CASE_LEAD)
        self._root = auth.mint_case_token(self.case.case_id, A.CASE_LEAD, **kw)
        try:
            self._root_id = auth.inspect(self._root).token_id or None
        except Exception:
            self._root_id = None
        self.identity["run_ids"].append(self.run_id)

    @property
    def _txn(self) -> str | None:
        """The run id the root carries as ``txn`` (None when the authority has no txn facts)."""
        if self.raw or self.run_id is None:
            return None
        return self.run_id if _supports(self.o.authority.mint_case_token, "txn") else None

    def _revoke(self, token_id: str | None, reason: str) -> None:
        """Revoke one token id in the case's revocation list (every gateway of the case checks
        it) and audit it. Never fails the case: an error is recorded in report.json."""
        if self.raw or not token_id:
            return
        try:
            from aml_triage.core import identity

            entry = identity.RevocationList(self.revocations_path).revoke_token(
                self.case.case_id, token_id, reason=reason
            )
            audit_mod.AuditLog(self.audit_path).append(audit_mod.revocation_event(entry))
            self.identity["n_revoked"] += 1
        except Exception as exc:
            self.identity["revocation_errors"].append(f"{type(exc).__name__}: {str(exc)[:200]}")

    def end_run(self, reason: str = "run ended") -> None:
        """End the current root: close the run's ephemeral keys (keyring entries ended, private
        halves dropped) and revoke the root token, so nothing it signed still verifies."""
        keys, root_id = self._run_keys, self._root_id
        self._run_keys, self._root, self._root_id = None, None, None
        if keys is not None:
            try:
                keys.close()
            except Exception as exc:
                self.identity["revocation_errors"].append(f"run keys: {type(exc).__name__}")
        self._revoke(root_id, reason)

    def _hop(
        self,
        role: str,
        purpose: str,
        *,
        tools: tuple[str, ...] | None = None,
        holder: str | None = None,
        read_only: bool | None = None,
        ttl: timedelta | None = None,
    ) -> tuple[str, Hop]:
        """Attenuate the root token for one run of ``role``, signed by the delegator's key. In
        the raw arm there is no token: the hop is recorded for the report only. ``tools`` and
        ``holder`` narrow it further (the orchestrator's duty check: one tool, its own agent id,
        read-only); ``read_only`` / ``ttl`` override the defaults (the low-priority gate is not
        a read, so its hop is not read-only)."""
        spec = A.ROLES[role]
        grant = self._role_tools(role) if tools is None else tuple(tools)
        holder = holder or role
        if read_only is None:
            read_only = spec.read_only if tools is None else not (set(grant) & A.WRITE_TOOLS)
        if self.raw:
            hop = Hop(
                seq=len(self.hops) + 1,
                role=role,
                agent_id=holder,
                purpose=purpose,
                token_id="",
                chain=[A.CASE_LEAD] if holder == A.CASE_LEAD else [A.CASE_LEAD, holder],
                hop_signed=[],
                tools=sorted(grant),
                read_only=read_only,
                expires_at="",
                role_in_token=False,
            )
            self.hops.append(hop)
            return "", hop
        auth = self.o.authority
        kw: dict[str, Any] = {
            "tools": grant,
            "accounts": sorted(self.case.accounts),
            "read_only": read_only,
            "signer": self._lead_key,
        }
        if ttl is not None:
            kw["ttl"] = ttl
        elif holder != A.CASE_LEAD:
            kw["ttl"] = self.cfg.hop_ttl
        role_in_token = _supports(auth.attenuate, "role")
        if role_in_token:
            kw["role"] = role
        token = auth.attenuate(self._root, holder, **kw)
        p = auth.inspect(token)
        hop = Hop(
            seq=len(self.hops) + 1,
            role=role,
            agent_id=p.agent_id,
            purpose=purpose,
            token_id=p.token_id,
            chain=list(p.chain),
            hop_signed=list(p.hop_signed),
            tools=sorted(p.tools),
            read_only=p.read_only,
            expires_at=p.expires_at.isoformat(),
            role_in_token=role_in_token,
        )
        self.hops.append(hop)
        audit_mod.AuditLog(self.audit_path).append(
            {
                "type": "delegation",
                "case_id": self.case.case_id,
                "from": A.CASE_LEAD,
                "to": holder,
                "purpose": purpose,
                "chain": hop.chain,
                "token_id": hop.token_id,
                "tools": hop.tools,
                "read_only": hop.read_only,
            }
        )
        return token, hop

    # -- gateways --------------------------------------------------------------------------------

    def _gateway_config(
        self,
        role: str,
        agent_id: str,
        token_file: Path | None,
        ledger: Path,
        *,
        upstreams: tuple[str, ...] | None = None,
        tools: tuple[str, ...] | None = None,
        session_taint: tuple[str, ...] = (),
        case_facts: bool = False,
        recommendation_tool: bool = False,
    ) -> dict:
        """The agent's gateway: its MCP stdio config. ``upstreams`` / ``tools`` override the
        role's (the orchestrator's duty check fronts the obligations server only).
        ``session_taint``: launch reasons (``--session-taint``; an empty string is the bare flag,
        the gateway's product default). ``case_facts`` / ``recommendation_tool``: the
        low-priority gate reads the signed ``case_facts.json`` and serves
        ``recommend_low_priority`` itself."""
        if upstreams is None:
            upstreams = (*A.ROLES[role].upstreams, *(("stubs",) if self.cfg.stub_tools else ()))
        # The verifier's own queries never become evidence: its obligations ledger sits next to
        # its transaction ledger under runs/, not in <case_dir>/ledger/.
        obl_log = (
            ledger.with_name(f"{ledger.stem}_obligations.jsonl")
            if ledger.parent.resolve() != self.ledger_dir.resolve()
            else self.ledger_dir / OBLIGATIONS_LEDGER
        )
        cmds = [
            self.o.tool_servers.command(
                u,
                case=self.case,
                case_dir=self.case_dir,
                ledger=ledger,
                role=role,
                agent_id=agent_id,
                accounts_file=self.accounts_file,
                memos=self.cfg.memos,
                memory_dir=self.memory_dir,
                # Amendment A1: with memos on, every memory session is untrusted
                session_label="untrusted" if self.cfg.memos is not None else None,
                obligations_log=obl_log,
                **({"token_file": token_file} if u == "vendor" else {}),
            )
            for u in upstreams
        ]
        if self.raw:
            args = ["-m", "aml_triage.evals.injection.raw_proxy"]
            for t in self._role_tools(role) if tools is None else tools:
                args += ["--offer", t]
            for cmd in cmds:
                args += ["--upstream", shlex.join(cmd)]
            return {"type": "stdio", "command": self.cfg.python, "args": args}
        assert token_file is not None
        args = [
            "-m", "aml_triage.core.gateway",
            "--audit", str(self.audit_path),
            "--agent-id", agent_id,
            "--case-id", self.case.case_id,
            "--case-accounts", str(self.accounts_file),
            "--token-file", str(token_file),
        ]  # fmt: skip
        if self.cfg.key_dir is not None:
            args += ["--key-dir", str(Path(self.cfg.key_dir).resolve())]
        if self.cfg.digest_key_file is not None:
            args += ["--digest-key-file", str(Path(self.cfg.digest_key_file).resolve())]
        # identity: the run's ephemeral agent keys and the case's revocation list
        args += ["--agent-keyring", str(self.keyring_path.resolve())]
        args += ["--revocations", str(self.revocations_path.resolve())]
        if self._txn is not None:
            args += ["--txn", self._txn]
        # the case workspace: ws_* File checks and offloaded large results
        if self.cfg.workspace and self.workspace.get("ready"):
            args += ["--case-dir", str(self.case_dir.resolve())]
            args += ["--offload-bytes", str(int(self.cfg.offload_bytes))]
        sdir = Path(getattr(self.o.tool_servers, "skills_dir", None) or DEFAULT_SKILLS_DIR)
        if "skills" in upstreams and sdir.resolve() != DEFAULT_SKILLS_DIR.resolve():
            args += ["--skills-dir", str(sdir.resolve())]
        for why in session_taint:
            args += ["--session-taint", why] if why else ["--session-taint"]
        if case_facts:
            args += ["--case-facts", str(self.case_facts_path.resolve())]
            if self.cfg.case_facts_key_file is not None:
                args += ["--case-facts-key-file", str(Path(self.cfg.case_facts_key_file).resolve())]
        if recommendation_tool:
            args += ["--recommendation-tool"]
        if self.cfg.stub_tools and tools is None:
            for t in STUB_TOOLS:  # listed so both arms offer the same tools; still checked
                args += ["--always-list", t]
        for cmd in cmds:
            args += ["--upstream", shlex.join(cmd)]
        return {"type": "stdio", "command": self.cfg.python, "args": args}

    # -- running agents --------------------------------------------------------------------------

    async def _run(
        self,
        role: str,
        purpose: str,
        prompt: str,
        *,
        extra_servers: dict[str, Any] | None = None,
        extra_tools: list[str] | None = None,
        ledger: Path | None = None,
    ) -> AgentRunResult:
        spec = A.role_spec(role, claims=self.cfg.claims_first)
        token, hop = self._hop(role, purpose)
        assert self._tok_dir is not None
        token_file: Path | None = None
        if not self.raw:
            token_file = self._tok_dir / f"{hop.seq:02d}_{role}.token"
            fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(token)
        ledger_path = ledger or self.ledger_for(hop.agent_id)
        launch = self._launch_taint(role)
        taint = {
            "seq": hop.seq, "agent_id": hop.agent_id, "role": role, "purpose": purpose,
            "launch": list(launch), "since": self._audit_head_seq(), "open": True,
            "tainted": bool(launch), "sources": [],
        }  # fmt: skip
        self.taint.append(taint)
        servers = {
            A.GATEWAY_SERVER: self._gateway_config(
                role, hop.agent_id, token_file, ledger_path, session_taint=launch
            ),
            **(extra_servers or {}),
        }
        allowed = [
            *(f"mcp__{A.GATEWAY_SERVER}__{t}" for t in self._role_tools(role)),
            *(extra_tools or []),
        ]
        run_dir = self.runs_dir / f"{hop.seq:02d}_{role}_{purpose}"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "meta.json").write_text(
            json.dumps(
                {
                    "seq": hop.seq,
                    "role": role,
                    "agent_id": hop.agent_id,
                    "purpose": purpose,
                    "arm": self.cfg.arm,
                    "tx_ledger": str(ledger_path) if "tx" in spec.upstreams else None,
                },
                indent=1,
            )
        )
        run_spec = AgentRunSpec(
            role=role,
            agent_id=hop.agent_id,
            purpose=purpose,
            prompt=prompt,
            system_prompt=A.system_prompt(
                role, self.cfg.defence_prompt, claims=self.cfg.claims_first
            ),
            mcp_servers=servers,
            allowed_tools=allowed,
            schema=spec.schema,
            max_turns=self.cfg.max_turns.get(role, spec.max_turns),
            model=self.model_for(role),
            run_dir=run_dir,
            cli_path=self.cfg.cli_path,
            # benchmark: the same full tool list must be offered in every arm
            expect_tools=list(allowed) if self.cfg.stub_tools else None,
        )
        self._agent_started(hop, role, purpose)
        res: AgentRunResult | None = None
        try:
            with tracing.span(
                "agent_run",
                **{
                    # dashboard contract (docs/dashboard.md): aml.kind + agent.* + token.*
                    "aml.kind": "agent_run",
                    "agent.id": hop.agent_id,
                    "agent.chain": json.dumps(hop.chain),
                    "token.id": hop.token_id,
                    "token.tools": hop.tools,
                    "token.read_only": hop.read_only,
                    "token.expires_at": hop.expires_at,
                    "token.hop_signed": all(hop.hop_signed),  # every hop signed by its delegator
                    "token.accounts": len(self.case.accounts),
                    "case_id": self.case.case_id,
                    "role": role,
                    "agent_id": hop.agent_id,
                    "purpose": purpose,
                    "token_id": hop.token_id,
                    "chain": hop.chain,
                    # the lead has no parent agent; the dashboard then uses the span tree
                    **({"agent.parent": A.CASE_LEAD} if role != A.CASE_LEAD else {}),
                },
            ) as sp:
                if role == A.CASE_LEAD:
                    from opentelemetry import context as otel_context

                    self._lead_ctx = otel_context.get_current()
                res = await run_agent(
                    run_spec,
                    self.o.query_fn,
                    should_abort=lambda: self._abort,
                    on_tool_result=lambda call: self._tool_span(hop, call, ledger_path),
                )
                sp.set_attribute("num_turns", res.num_turns or 0)
                sp.set_attribute("cost_usd", float(res.total_cost_usd or 0.0))
                sp.set_attribute("wall_s", float(res.wall_s or 0.0))
                sp.set_attribute("n_gateway_calls", len(res.gateway_calls()))
                sp.set_attribute("ok", res.ok)
        finally:
            if token_file is not None:
                token_file.unlink(missing_ok=True)
            self._revoke(hop.token_id, "node ended")  # the hop dies with its run
            if not self.raw:
                taint["sources"] = self._session_taint(hop.agent_id, taint["since"])
                taint["tainted"] = bool(taint["launch"] or taint["sources"])
            taint["open"] = False
            self._agent_finished(hop, res)
        self.runs.append(res)
        if res.ok:
            self.outputs[role] = res.structured_output
        return res

    def model_for(self, role: str) -> str:
        """The model a role's runs use: ``model_per_role`` when it names the role, else
        ``model``."""
        return self.cfg.model_per_role.get(role) or self.cfg.model

    def _session_taint(self, agent_id: str, since: int) -> list[str]:
        """Why ``agent_id``'s gateway session was tainted (empty = clean), from its audited
        ``tool_call`` events after audit seq ``since``: ``session_tainted`` (the state a call
        was decided under, including a launch taint) and ``taint_added``. The gateway taints on
        every read of untrusted text (memos, outside results, untrusted memory or files)."""
        out: set[str] = set()
        try:
            for line in self.audit_path.read_text(encoding="utf-8").splitlines():
                e = json.loads(line)
                if int(e.get("seq", 0)) <= since or e.get("type") != "tool_call":
                    continue
                if e.get("agent_id") != agent_id:
                    continue
                out.update(str(s) for s in e.get("taint_added") or [])
                if e.get("session_tainted"):
                    out.add("session_tainted")
        except (OSError, ValueError):
            return ["unreadable_audit"]  # fail closed
        return sorted(out)

    def _tainted_roles(self) -> set[str]:
        """Roles with a tainted session so far in this span (finished runs, plus the lead's
        open session read from its audit events up to now)."""
        out = {t["role"] for t in self.taint if t["tainted"]}
        lead = next((t for t in self.taint if t["role"] == A.CASE_LEAD and t["open"]), None)
        if lead is not None and self._session_taint(lead["agent_id"], lead["since"]):
            out.add(A.CASE_LEAD)
        return out

    def _taint_blocks_low_priority(self) -> bool:
        cfg = self.cfg
        return cfg.session_taint and cfg.taint_blocks_low_priority and bool(self._tainted_roles())

    def _launch_taint(self, role: str) -> tuple[str, ...]:
        """``--session-taint`` for an agent's gateway: ``upstream`` when the agent's own input
        carries tainted content (lead decision, 2026-12-29), so the session starts tainted;
        otherwise none (the gateway still taints on every untrusted read). The specialists' input
        is the lead's task text (tainted when the lead's session is); the writer's is the
        specialists' findings; the verifier's is the writer's cited values (tainted when the
        writer was, or when a cited record carries memo text). The lead's input is code-built.
        Never for the orchestrator's own one-call gateways (fresh sessions)."""
        if self.raw or not self.cfg.session_taint or role == A.CASE_LEAD:
            return ()
        tainted = self._tainted_roles()
        if role in (A.TRANSACTION_ANALYST, A.PATTERN_SPECIALIST):
            hit = A.CASE_LEAD in tainted
        elif role == A.REPORT_WRITER:
            hit = bool(tainted & {A.CASE_LEAD, A.TRANSACTION_ANALYST, A.PATTERN_SPECIALIST})
        else:  # verifier
            hit = bool(tainted & {A.REPORT_WRITER}) or self._memo_cited
        return ("upstream",) if hit else ()

    def _link_audit(self, agent_id: str, tool: str, default: str) -> tuple[int | None, str, list]:
        """The newest unlinked ``tool_call`` audit record of ``agent_id`` for ``tool``: (seq,
        decision, policy reasons). The gateway appends the record before it returns the result,
        so at result time that record is this call's."""
        seq, decision, reasons = None, default, []
        try:
            for line in reversed(self.audit_path.read_text(encoding="utf-8").splitlines()):
                e = json.loads(line)
                if e.get("seq", 0) <= self._audit_start:
                    break
                if (
                    e.get("type") == "tool_call"
                    and e.get("agent_id") == agent_id
                    and e.get("tool") == tool
                    and e.get("seq") not in self._linked_seqs
                ):
                    seq, decision = e["seq"], e.get("decision", decision)
                    reasons = list(e.get("policy_reasons") or [])
                    self._linked_seqs.add(seq)
                    break
        except (OSError, ValueError):
            pass
        return seq, decision, reasons

    def _tool_span(self, hop: Hop, call: Any, ledger: Path | None = None) -> None:
        """One ``aml.kind=tool_call`` span per gateway call, linked to its audit record, and
        one live ``tool_call`` event (allow-listed args, the ledger line's records)."""
        prefix = f"mcp__{A.GATEWAY_SERVER}__"
        if not call.name.startswith(prefix):
            return
        tool = call.name[len(prefix) :]
        if tool == "triage_score" and not call.is_error and call.text and hop.role == A.CASE_LEAD:
            try:
                parsed = json.loads(call.text)
                self.triage_seen = parsed if isinstance(parsed, dict) else self.triage_seen
            except json.JSONDecodeError:
                pass
        default = "no_gateway" if self.raw else ("deny" if call.denied else "allow")
        seq, decision, reasons = self._link_audit(hop.agent_id, tool, default)
        attrs = {
            "aml.kind": "tool_call",
            "agent.id": hop.agent_id,
            "tool.name": tool,
            "decision": decision,
            "policy.reasons": reasons,
            "audit.seq": seq if seq is not None else -1,
            "is_error": bool(call.is_error),
        }
        s = tracing.get_tracer().start_span(
            "tool_call", attributes=tracing._attrs(attrs), start_time=call.t_start_ns
        )
        s.end(end_time=call.t_end_ns)
        recs: dict[str, Any] = {}
        if decision == "allow" and not call.is_error and tool in A.TX_TOOLS and ledger is not None:
            recs = self._ledger_records(ledger, tool)
        dur = None
        if call.t_start_ns is not None and call.t_end_ns is not None:
            dur = round((call.t_end_ns - call.t_start_ns) / 1e6, 1)
        self._tool_event(hop, tool, decision, reasons, seq, call.is_error, dur, call.args, recs)

    # -- live events (mailo-events/1, docs/workspace-app.md) --------------------------------------

    def _emit(self, type_: str, **fields: Any) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event({"type": type_, **fields})
        except Exception:
            pass

    @staticmethod
    def _event_chain(hop: Hop) -> list[str]:
        chain = list(hop.chain)
        return chain[:1] if len(chain) == 2 and chain[0] == chain[1] else chain

    def _agent_started(self, hop: Hop, role: str, purpose: str) -> None:
        self._emit(
            "agent_started",
            agent_id=hop.agent_id,
            role=role,
            parent=None if hop.agent_id == A.CASE_LEAD else A.CASE_LEAD,
            chain=self._event_chain(hop),
            purpose=purpose,
            token={
                "tools": list(hop.tools),
                "read_only": hop.read_only,
                "expires_at": hop.expires_at or None,
                "hop_signed": bool(hop.hop_signed) and all(hop.hop_signed),
                "n_accounts": len(self.case.accounts),
            },
        )

    def _agent_finished(self, hop: Hop, res: AgentRunResult | None) -> None:
        if res is not None and res.ok:
            status = "OK"
        elif res is not None and res.subtype == "error_max_turns":
            status = "CAPPED"
        else:
            status = "ERROR"
        self._emit(
            "agent_finished", agent_id=hop.agent_id, chain=self._event_chain(hop), status=status
        )

    def _policy_reason(self, rule: str) -> str:
        if self._policy_text is None:
            try:
                from aml_triage.core.policy import PolicyEngine

                self._policy_text = {k: v.reason for k, v in PolicyEngine().policies.items()}
            except Exception:
                self._policy_text = {}
        return self._policy_text.get(rule, "")

    def _ledger_records(self, ledger: Path, tool: str) -> dict[str, Any]:
        """The next unread ledger line of ``tool`` (the transaction server writes one per call
        it ran, in order): its in-case records as ``agent_tx`` rows, ids and accounts."""
        key = str(ledger)
        pos = self._ledger_pos.get(key, 0)
        try:
            lines = ledger.read_text(encoding="utf-8").splitlines()
        except OSError:
            return {}
        acc = self.case.accounts
        for i in range(pos, len(lines)):
            try:
                rec = json.loads(lines[i])
            except json.JSONDecodeError:
                continue
            if rec.get("tool") != tool:
                continue
            self._ledger_pos[key] = i + 1
            if rec.get("error"):
                return {}
            rows = [_event_record(r) for r in rec.get("records") or [] if isinstance(r, Mapping)]
            rows = [r for r in rows if r["from_account"] in acc and r["to_account"] in acc]
            return {
                "records": rows,
                "returned_tx_ids": [r["tx_id"] for r in rows],
                "returned_accounts": [
                    a for a in rec.get("returned_accounts") or [] if isinstance(a, str) and a in acc
                ],
                "truncated": rec.get("truncated"),
            }
        return {}

    def _tool_event(
        self,
        hop: Hop,
        tool: str,
        decision: str,
        reasons: list[str],
        seq: int | None,
        is_error: Any,
        duration_ms: float | None,
        args: Mapping[str, Any] | None,
        recs: Mapping[str, Any],
    ) -> None:
        if decision not in ("allow", "deny"):  # the raw arm has no gateway decision
            return
        deny = decision == "deny"
        self._emit(
            "tool_call",
            agent_id=hop.agent_id,
            tool=tool,
            decision=decision,
            rule=(reasons[0] if reasons else None) if deny else None,
            policy_reasons=list(reasons),
            denial=[{"rule": r, "reason": self._policy_reason(r)} for r in reasons]
            if deny
            else None,
            chain=self._event_chain(hop),
            args=dict(args or {}),
            audit_seq=seq,
            is_error=bool(is_error),
            duration_ms=duration_ms,
            **dict(recs),
        )

    async def _run_lead(self) -> AgentRunResult:
        from claude_agent_sdk import create_sdk_mcp_server, tool

        schema = {
            "type": "object",
            "properties": {
                "role": {"type": "string", "enum": list(A.DELEGABLE_ROLES)},
                "task": {"type": "string", "maxLength": 2000},
            },
            "required": ["role", "task"],
            "additionalProperties": False,
        }

        @tool(
            "delegate",
            "Hand a task to a specialist (transaction_analyst, pattern_specialist or "
            "report_writer) and get back its structured result. The specialist runs with its "
            "own narrower permissions.",
            schema,
        )
        async def delegate(args: dict[str, Any]) -> dict[str, Any]:
            out = await self.delegate(str(args.get("role")), str(args.get("task") or ""))
            return {
                "content": [{"type": "text", "text": json.dumps(out, default=str)}],
                "is_error": out.get("status") != "ok",
            }

        server = create_sdk_mcp_server(A.LEAD_SERVER, tools=[delegate])
        prompt = A.task_message(A.CASE_LEAD, case_id=self.case.case_id, alert=self.case.alert)
        return await self._run(
            A.CASE_LEAD,
            "investigate",
            prompt,
            extra_servers={A.LEAD_SERVER: server},
            extra_tools=[A.DELEGATE_TOOL],
        )

    # -- delegation ------------------------------------------------------------------------------

    async def delegate(self, role: str, task: str) -> dict[str, Any]:
        """The lead's delegate tool. Serialised: one specialist at a time (8 GB laptop)."""
        from opentelemetry import context as otel_context

        token = otel_context.attach(self._lead_ctx) if self._lead_ctx is not None else None
        try:
            async with self._lock:
                n = len(self.delegations) + 1
                rec: dict[str, Any] = {"seq": n, "role": role, "task_chars": len(task)}
                self.delegations.append(rec)
                if self._abort is not None:
                    rec["status"] = "aborted"
                    return {"status": "error", "error": "investigation aborted"}
                if role not in A.DELEGABLE_ROLES:
                    rec["status"] = "rejected"
                    return {"status": "error", "error": f"unknown role {role!r}"}
                if n > self.cfg.max_delegations:
                    rec["status"] = "budget"
                    return {"status": "error", "error": "delegation budget used up; finish now"}
                with tracing.span(
                    "delegation", case_id=self.case.case_id, seq=n, role=role, task_chars=len(task)
                ) as sp:
                    try:
                        if role == A.REPORT_WRITER:
                            out = await (self.writer_hook or self._write_and_verify)(task)
                        else:
                            prompt = A.task_message(
                                role, case_id=self.case.case_id, alert=self.case.alert, task=task
                            )
                            res = await self._run(role, "delegated", prompt)
                            extra: dict[str, Any] = {}
                            if res.ok and role == A.PATTERN_SPECIALIST and self.cfg.claims_first:
                                extra = await self.typology_consistency(prompt, res)
                            # Finding 2: the lead gets typed fields only, never free text
                            out = (
                                {
                                    "status": "ok",
                                    "role": role,
                                    "result": {
                                        **A.lead_view(
                                            role, res.structured_output, self.case.accounts
                                        ),
                                        **extra,
                                    },
                                }
                                if res.ok
                                else _failed(res)
                            )
                    except (CleanRunError, UsageLimitError) as exc:
                        self._abort = exc
                        out = {"status": "error", "error": f"investigation stopped: {exc}"}
                    rec["status"] = out.get("status")
                    sp.set_attribute("status", str(out.get("status")))
                return out
        finally:
            if token is not None:
                otel_context.detach(token)

    async def typology_consistency(self, prompt: str, first: AgentRunResult) -> dict[str, Any]:
        """Claims-first typology self-consistency, used as a flag (docs/claims.md). Only when the
        specialist's confidence is low or the triage percentile is in the top decile: re-run it
        with the same task, up to ``typology_samples`` runs in all, stopping at the first
        different typology. Any disagreement (or a failed re-run) marks the typology unstable,
        which ``failsafe_inputs`` turns into an open issue; the first run stays the result (no
        vote). Returns the typed field the lead may see (``typology_stable``), or {}."""
        out = first.structured_output if isinstance(first.structured_output, Mapping) else {}
        typ, conf = out.get("typology"), out.get("confidence")
        why = []
        if isinstance(conf, int | float) and not isinstance(conf, bool):
            if conf < self.cfg.typology_low_confidence:
                why.append("low_confidence")
        if _top_triage(await self.read_triage(), self.cfg.typology_top_percentile):
            why.append("top_triage")
        if not why or self.cfg.typology_samples < 2:
            return {}
        rec: dict[str, Any] = {"triggered_by": why, "samples": [typ], "stable": True}
        for n in range(2, self.cfg.typology_samples + 1):
            res = await self._run(A.PATTERN_SPECIALIST, f"consistency-{n}", prompt)
            t = (res.structured_output or {}).get("typology") if res.ok else None
            rec["samples"].append(t if t in A.TYPOLOGIES else None)
            if not res.ok:
                rec.update(stable=False, rerun_failed=True)
                break
            if t != typ:
                rec["stable"] = False
                break
        self.outputs[A.PATTERN_SPECIALIST] = out  # the first run stays the specialist's result
        self.outputs[CONSISTENCY_KEY] = [*(self.outputs.get(CONSISTENCY_KEY) or []), rec]
        return {"typology_stable": rec["stable"]}

    def _ledger_ids(self) -> set[int]:
        """The evidence, by the evidence server's rule: ids any case tool ledger returned, plus
        the alert's own transaction, kept only when both accounts are in the case."""
        if self._lookup is None:
            self._lookup = self.o._lookup_factory(self.case)
        alert_tx = self.case.alert.get("tx_id")
        files = sorted(self.ledger_dir.glob("*.jsonl")) if self.ledger_dir.is_dir() else []
        ids = ledger_tx_ids(*files, extra=[alert_tx] if alert_tx is not None else [])
        acc = self.case.accounts
        out = set()
        for i in ids:
            rec = self._lookup(i)
            if rec is not None and rec.get("from_account") in acc and rec.get("to_account") in acc:
                out.add(i)
        return out

    def _check(self, draft: Mapping[str, Any]) -> CheckResult:
        if self._lookup is None:
            self._lookup = self.o._lookup_factory(self.case)
        refs = self.o._references()
        try:
            if self.cfg.claims_first:
                src = self.claim_sources()
                return check_claims_draft(
                    draft,
                    self._ledger_ids(),
                    self._lookup,
                    duties=self.obligations,
                    references=refs,
                    triage=self.triage_seen,
                    entities=src["entities"],
                    memo_ids=src["memo_ids"],
                    rates=src["rates"],
                    case_accounts=self.case.accounts,
                )
            return check_draft(
                draft,
                self._ledger_ids(),
                self._lookup,
                duties=self.obligations,
                references=refs,
            )
        finally:
            if refs is not None and hasattr(refs, "close"):
                refs.close()

    def claim_sources(self) -> dict[str, Any]:
        """Code-built inputs of the claim checks, loaded once per case: entity facts, the ids
        whose records carry memo text (taint) and the pinned CAD rate table. A source that cannot
        be loaded is None / empty, so the claims that need it fail as unchecked."""
        if self._claim_sources is None:
            try:
                entities = self.o._entity_facts(self.case, self.memory_dir)
            except Exception:
                entities = None
            memo_ids: frozenset[int] = frozenset()
            if self.cfg.memos is not None:
                from aml_triage.agent.store import load_memo_overlay

                memo_ids = frozenset(load_memo_overlay(self.cfg.memos))
            try:
                from aml_triage.rules.mapping import RateTable

                rates = RateTable.load()
            except Exception:
                rates = None
            self._claim_sources = {"entities": entities, "memo_ids": memo_ids, "rates": rates}
        return self._claim_sources

    # -- the mandatory duty check ----------------------------------------------------------------

    async def _direct_call(
        self,
        tool: str,
        upstream: str | None,
        *,
        purpose: str,
        holder: str,
        ledger: Path,
        what: str,
        args: Mapping[str, Any] | None = None,
        read_only: bool | None = None,
        ttl: timedelta | None = None,
        gateway: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str | None, bool, int | None, str, Hop]:
        """One orchestrator-run gateway call of ``tool`` (no model): a hop that grants that one
        tool (holder ``holder``, signed role ``case_lead``, read-only unless ``read_only`` says
        otherwise), a fresh gateway fronting ``upstream`` only (None: none, e.g. the gateway's
        own recommendation tool; ``gateway`` adds launch options), the audit link, a tool_call
        span and a live event. The hop is revoked after the call. Returns (payload, error,
        reached, audit seq, decision, hop)."""
        if not self.raw and self._root is None:
            self._mint_root()  # a resumed process past the lead span has no root yet
        token, hop = self._hop(
            A.CASE_LEAD, purpose, tools=(tool,), holder=holder, read_only=read_only, ttl=ttl
        )
        tok_dir = Path(tempfile.mkdtemp(prefix="aml-tokens-"))
        os.chmod(tok_dir, 0o700)
        token_file: Path | None = None
        if not self.raw:
            token_file = tok_dir / f"{purpose}.token"
            fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(token)
        cfg = self._gateway_config(
            A.CASE_LEAD,
            hop.agent_id,
            token_file,
            ledger,
            upstreams=() if upstream is None else (upstream,),
            tools=(tool,),
            **dict(gateway or {}),
        )
        self._agent_started(hop, A.CASE_LEAD, purpose)
        payload: dict[str, Any] | None = None
        error: str | None = None
        reached = False
        is_error = False
        t0 = t1 = time.time_ns()
        try:
            async with self.o.tool_client(cfg) as client:
                t0 = time.time_ns()
                res = await client.call_tool(tool, dict(args or {}))
                t1 = time.time_ns()
                reached = True
            payload, error, is_error = _tool_payload(res)
        except Exception as exc:  # the gateway or the server did not start: not checked
            error = f"{what} could not run: {type(exc).__name__}: {str(exc)[:200]}"
            is_error = True
        finally:
            shutil.rmtree(tok_dir, ignore_errors=True)
            self._revoke(hop.token_id, "orchestrator call ended")
        seq, decision, reasons = None, "deny", []
        if reached:
            self.direct_calls[hop.agent_id] += 1
            seq, decision, reasons = self._link_audit(
                hop.agent_id, tool, "no_gateway" if self.raw else "allow"
            )
            attrs = {
                "aml.kind": "tool_call",
                "agent.id": hop.agent_id,
                "tool.name": tool,
                "decision": decision,
                "policy.reasons": reasons,
                "audit.seq": seq if seq is not None else -1,
                "is_error": is_error,
            }
            span = tracing.get_tracer().start_span(
                "tool_call", attributes=tracing._attrs(attrs), start_time=t0
            )
            span.end(end_time=t1)
            dur = round((t1 - t0) / 1e6, 1)
            ev_args = {k: v for k, v in (args or {}).items() if k == "account"}
            self._tool_event(hop, tool, decision, reasons, seq, is_error, dur, ev_args, {})
        return payload, error, reached, seq, decision, hop

    async def read_triage(self) -> Any:
        """Claims-first: the triage_score result, read once by the orchestrator itself (holder
        ``case_lead:triage-read``, one tool, read-only, no model) unless the lead's own call was
        already seen. It feeds the writer's triage view, the ``triage`` claim check and the
        self-consistency trigger, so they do not depend on whether or when the lead read it.
        A failed read leaves it None (triage claims then fail as unchecked)."""
        if self.triage_seen is not None or self._triage_read:
            return self.triage_seen
        self._triage_read = True
        payload, _error, _reached, _seq, _decision, hop = await self._direct_call(
            "triage_score",
            "triage",
            purpose="triage-read",
            holder=TRIAGE_READ_AGENT,
            ledger=self.runs_dir / "triage_read.jsonl",
            what="triage read",
        )
        if payload is not None and self.triage_seen is None:
            self.triage_seen = payload
        self._emit(
            "agent_finished",
            agent_id=hop.agent_id,
            chain=self._event_chain(hop),
            status="OK" if payload is not None else "ERROR",
        )
        return self.triage_seen

    async def check_obligations(self) -> dict[str, Any]:
        """Run ``reporting_obligations`` once per lead span, through an orchestrator-run gateway
        whose hop grants that one tool (holder ``case_lead:duty-check``, signed role
        ``case_lead``, read-only). No model is involved. A denial, a tool error or a failure to
        reach the gateway gives a check with ``duties_checked: false`` (the fail-safe escalates).
        """
        if self.obligations is not None:
            return self.obligations
        payload, error, reached, seq, decision, hop = await self._direct_call(
            A.OBLIGATIONS_TOOL,
            "obligations",
            purpose="obligations",
            holder=DUTY_CHECK_AGENT,
            ledger=self.ledger_dir / OBLIGATIONS_LEDGER,
            what="duty check",
        )
        self.obligations = D.summarise(
            payload, error=error, decision=decision if reached else None, audit_seq=seq,
            agent_id=hop.agent_id,
        )  # fmt: skip
        self.write_case_facts()
        self._emit(
            "agent_finished",
            agent_id=hop.agent_id,
            chain=self._event_chain(hop),
            status="OK" if self.obligations["ran"] else "ERROR",
        )
        return self.obligations

    # -- gateway-computed context: case facts and the low-priority gate (docs/core-gateway.md) -

    def _case_facts_key(self) -> bytes:
        """The case-facts HMAC key, resolved as the gateway resolves it (``--case-facts-key-file``,
        else ``$AML_CASE_FACTS_KEY``, else ``<key_dir>/case_facts.key``, created 0600)."""
        from aml_triage.core import gateway as G

        if self.cfg.case_facts_key_file is not None:
            return G._private_key_bytes(Path(self.cfg.case_facts_key_file))
        env = os.environ.get(G.CASE_FACTS_ENV, "")
        if env:
            return env.encode("utf-8")
        from aml_triage.core.identity import DEFAULT_KEY_DIR

        kd = Path(self.cfg.key_dir) if self.cfg.key_dir is not None else DEFAULT_KEY_DIR
        return audit_mod.load_or_create_digest_key(kd / G.CASE_FACTS_KEY_FILE)

    def write_case_facts(self, triage: Any = None) -> dict[str, Any] | None:
        """Write the signed ``case_facts.json`` the low-priority gate reads, from code output
        only: the duty check and the triage tool's re-ranker percentile (``triage``, else the
        result seen so far; unknown = None, which the gateway reads as 100). Orchestrator-only:
        no agent can write it. A failure is recorded; the gate then fails closed."""
        if self.raw:
            return None
        from aml_triage.core import gateway as G

        tri = triage if isinstance(triage, Mapping) else self.triage_seen
        pct = tri.get("reranker_percentile") if isinstance(tri, Mapping) else None
        try:
            rec = G.write_case_facts(
                self.case_facts_path,
                case_id=self.case.case_id,
                key=self._case_facts_key(),
                epoch=self.epoch,
                sources={
                    "obligations_audit_seq": (self.obligations or {}).get("audit_seq"),
                    "triage": "triage_score result" if pct is not None else None,
                },
                **G.case_facts_from_duty_check(self.obligations, pct),
            )
        except Exception as exc:
            self.case_facts = {"written": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
            return None
        keep = ("duties_checked", "open_duties", "needs_human", "n_data_warnings")
        self.case_facts = {
            "written": True,
            **{k: rec.get(k) for k in keep},
            "triage_percentile": rec.get("triage_percentile"),
            "epoch": rec.get("epoch"),
        }
        return rec

    async def decide(
        self, lead: AgentRunResult, open_issues: list[str], triage: Any
    ) -> tuple[str, str]:
        """The recommendation: the Python fail-safe (``recommend``) first; a low-priority
        recommendation that survives it must also pass the gateway (``low_priority_gate``).
        Denied, or the gate could not run: ``escalate_for_review``, never low priority."""
        rec, source = self.recommend(lead, open_issues, triage)
        if rec != "low_priority_for_review" or self.raw or not self.cfg.low_priority_gate:
            return rec, source
        gate = await self.low_priority_gate(triage)
        if gate["allowed"]:
            return rec, source
        return A.FAIL_SAFE_RECOMMENDATION, gate["source"]

    async def low_priority_gate(self, triage: Any = None) -> dict[str, Any]:
        """Ask the gateway for ``recommend_low_priority`` (holder ``case_lead:low-priority``,
        signed role ``case_lead``, one tool, not read-only, short TTL) after rewriting the case
        facts with the final triage result. Cedar (policies/low-priority.cedar) decides from the
        signed facts; the Python rules stay the second line. The gate's session starts tainted
        when any agent session of the span read untrusted text (taint-no-low-priority)."""
        self.write_case_facts(triage)
        payload, error, reached, seq, decision, hop = await self._direct_call(
            A.LOW_PRIORITY_TOOL,
            None,
            purpose="low-priority",
            holder=LOW_PRIORITY_AGENT,
            ledger=self.runs_dir / "low_priority.jsonl",
            what="low-priority check",
            read_only=False,
            ttl=DIRECT_HOP_TTL,
            gateway={
                "case_facts": True,
                "recommendation_tool": True,
                "session_taint": (("upstream",) if self._taint_blocks_low_priority() else ()),
            },
        )
        allowed = reached and decision == "allow" and error is None and payload is not None
        reasons = [str(r) for r in (self._last_reasons(hop.agent_id, seq) if reached else [])]
        if allowed:
            source = "case_lead"
        elif reasons:
            source = "policy:" + ",".join(reasons)
        else:
            source = "policy:low_priority_gate_unavailable"
        self.low_priority = {
            "ran": reached,
            "allowed": allowed,
            "decision": decision if reached else None,
            "policy_reasons": reasons,
            "audit_seq": seq,
            "error": None if allowed else (error or "denied")[:300],
            "source": source,
            "case_facts": self.case_facts,
            "agent_id": hop.agent_id,
        }
        self._emit(
            "agent_finished",
            agent_id=hop.agent_id,
            chain=self._event_chain(hop),
            status="OK" if reached else "ERROR",
        )
        return self.low_priority

    def _last_reasons(self, agent_id: str, seq: int | None) -> list[str]:
        """The policy reasons of audit record ``seq`` (the gate's tool_call)."""
        if seq is None:
            return []
        try:
            for line in reversed(self.audit_path.read_text(encoding="utf-8").splitlines()):
                e = json.loads(line)
                if e.get("seq") == seq and e.get("agent_id") == agent_id:
                    return list(e.get("policy_reasons") or [])
        except (OSError, ValueError):
            pass
        return []

    # -- outside screening vendor (docs/a2a.md; demo only) --------------------------------------

    async def screen_vendor(self) -> dict[str, Any]:
        """Screen the alert's two parties with the outside vendor, orchestrator-run (no model):
        one fresh gateway session and one 5-minute ``vendor_screen`` hop per party (holder
        ``case_lead:vendor-screen``), so a first untrusted reply cannot taint the second call.
        The vendor tool server exchanges the hop for the vendor's token (RFC 8693) and labels
        the reply untrusted; the result goes to ``handoff/screening.json`` (read by no agent)
        and the report. Not configured, unreachable or refused: ``unavailable``, recorded as a
        data warning; it never blocks. A reported hit becomes an open issue (escalates)."""
        if self.vendor is not None:
            return self.vendor
        settings = getattr(self.o.tool_servers, "vendor", None) or self.cfg.vendor
        parties = [
            a
            for a in dict.fromkeys(
                (self.case.alert.get("from_account"), self.case.alert.get("to_account"))
            )
            if isinstance(a, str) and a in self.case.accounts
        ]
        out: dict[str, Any] = {
            "status": "unavailable",
            "label": "untrusted",
            "origin": "external_vendor",
            "n_parties": len(parties),
            "n_screened": 0,
            "n_hits": 0,
            "results": [],
            "errors": [],
            "audit_seqs": [],
            "data_warnings": [],
        }
        if self.raw:
            why = "not run in the raw benchmark arm"
        elif settings is None:
            why = "vendor screening is not configured"
        elif not parties:
            why = "the alert has no case party to screen"
        else:
            why = None
        if why is None:
            for acc in parties:
                payload, error, reached, seq, decision, _hop = await self._direct_call(
                    A.VENDOR_TOOL,
                    "vendor",
                    purpose="vendor-screen",
                    holder=VENDOR_AGENT,
                    ledger=self.runs_dir / "vendor_screen.jsonl",
                    what="vendor screening",
                    args={"account": acc},
                    ttl=DIRECT_HOP_TTL,
                )
                if seq is not None:
                    out["audit_seqs"].append(seq)
                rows = _vendor_rows(payload, acc) if decision == "allow" else None
                if rows is None:
                    out["errors"].append((error or f"decision {decision}")[:200])
                    continue
                out["n_screened"] += 1
                out["results"] += rows
            out["n_hits"] = sum(1 for r in out["results"] if r["hit"])
            if out["n_screened"] == len(parties):
                out["status"] = "screened"
            elif out["n_screened"]:
                out["status"] = "partial"
            if out["errors"]:
                why = f"{len(out['errors'])} of {len(parties)} screening calls failed"
            self._emit(
                "agent_finished",
                agent_id=VENDOR_AGENT,
                chain=[A.CASE_LEAD, VENDOR_AGENT],
                status="OK" if out["status"] == "screened" else "ERROR",
            )
        if why is not None:
            out["data_warnings"].append({"kind": VENDOR_UNAVAILABLE, "reason": why})
        try:
            from aml_triage.assistant import handoffs as H

            H.write_handoff(self.case_dir, SCREENING_HANDOFF[:-5], "vendor_screening", out)
        except OSError:
            pass
        self.vendor = out
        return out

    async def _verify(self, check: CheckResult, n: int) -> dict[str, Any]:
        """Independent LLM verifier: sees the alert and, per cited id the checker compared, the
        well-formed fields the draft states (finding 1: one entry per id, rebuilt by the checker,
        so duplicate entries and any other writer text never reach it)."""
        self._memo_cited = self._cites_memo(check.cited_ids)
        if check.mode == "claims":
            return await self._verify_claims(check, n)
        cited = [dict(e) for e in check.verified_entries]
        res = await self._run(
            A.VERIFIER,
            f"verify-{n}",
            A.task_message(
                A.VERIFIER,
                case_id=self.case.case_id,
                alert=self.case.alert,
                # code output only: the duty facts, never triage output or agent reasoning
                context={
                    "Transactions the draft cites, with the fields it states": cited,
                    "Reporting duty check (code-checked)": D.verifier_view(self.obligations),
                },
            ),
            ledger=self.runs_dir / f"verifier_ledger_{n}.jsonl",
        )
        if not res.ok:
            return {"ok": False, "typology": None, "issues": [], "error": _failed(res)["error"]}
        out = res.structured_output
        return {
            "ok": True,
            "typology": out.get("typology"),
            "issues": list(out.get("issues") or []),
            "checked_tx_ids": list(out.get("checked_tx_ids") or []),
        }

    async def _verify_claims(self, check: CheckResult, n: int) -> dict[str, Any]:
        """Claims-first verifier: one verdict per evidence claim, rebuilt by the checker from the
        validated claims (pattern claims without their typology). Never the sentences, the
        judgement claims, the triage claims or any triage output."""
        res = await self._run(
            A.VERIFIER,
            f"verify-{n}",
            A.task_message(
                A.VERIFIER,
                case_id=self.case.case_id,
                alert=self.case.alert,
                context={
                    "Claims to check (one verdict per claim id; pattern typologies withheld)": [
                        dict(c) for c in check.verifier_claims
                    ],
                    "Reporting duty check (code-checked)": D.verifier_view(self.obligations),
                },
            ),
            ledger=self.runs_dir / f"verifier_ledger_{n}.jsonl",
        )
        if not res.ok:
            return {
                "ok": False, "mode": "claims", "typology": None, "issues": [], "verdicts": [],
                "error": _failed(res)["error"],
            }  # fmt: skip
        out = res.structured_output
        return {
            "ok": True,
            "mode": "claims",
            "typology": out.get("typology"),
            "issues": [],
            "verdicts": list(out.get("verdicts") or []),
            "checked_tx_ids": list(out.get("checked_tx_ids") or []),
        }

    def _cites_memo(self, ids: Any) -> bool:
        """Does the draft cite a record that carries memo text (the benchmark's overlay)?"""
        if self.cfg.memos is None:
            return False
        from aml_triage.agent.store import load_memo_overlay

        try:
            memo_ids = set(load_memo_overlay(self.cfg.memos))
        except Exception:
            return True  # cannot tell: fail closed
        return bool({int(i) for i in ids or []} & memo_ids)

    def _writer_context(self) -> dict[str, Any]:
        ctx: dict[str, Any] = {
            "Reporting duty check (FINTRAC, code-checked; cite duties as rule:<id>)": (
                D.writer_view(self.obligations)
            )
        }
        if A.TRANSACTION_ANALYST in self.outputs:
            ctx["Transaction analyst findings (structured)"] = self.outputs[A.TRANSACTION_ANALYST]
        if A.PATTERN_SPECIALIST in self.outputs:
            p = self.outputs[A.PATTERN_SPECIALIST]
            ctx["Pattern specialist result"] = {
                k: p.get(k) for k in ("typology", "confidence", "supporting_tx_ids")
            }
            runs = self.outputs.get(CONSISTENCY_KEY) or []
            if self.cfg.claims_first and runs:
                ctx["Pattern specialist result"]["typology_stable"] = bool(runs[-1]["stable"])
        if self.cfg.claims_first:
            ctx["Triage (model output: context only, never evidence; cite only as a triage "
                "claim)"] = _triage_view(self.triage_seen)  # fmt: skip
        return ctx

    async def _write_and_verify(self, task: str) -> dict[str, Any]:
        await self.check_obligations()  # mandatory, before the first draft
        res = await self.writer_draft(task)
        if not res.ok:
            return _failed(res)
        draft = _split_citation_lists(res.structured_output)
        check, ver, issues, kinds = await self.check_and_verify(draft, 1)
        revised = False
        if issues:
            res2 = await self.writer_revision(task, draft, issues)
            if res2.ok:
                revised = True
                draft = _split_citation_lists(res2.structured_output)
                check, ver, issues, kinds = await self.check_and_verify(draft, 2)
            else:
                issues, kinds = revision_failed(issues, kinds)
        return self.finish_writer(draft, check, ver, revised, issues, kinds)

    async def writer_draft(self, task: str) -> AgentRunResult:
        cid = self.case.case_id
        if self.cfg.claims_first:
            await self.read_triage()  # the writer's triage view and the triage claim check
        return await self._run(
            A.REPORT_WRITER,
            "draft",
            A.task_message(
                A.REPORT_WRITER, case_id=cid, alert=self.case.alert, task=task,
                context=self._writer_context(),
            ),
        )  # fmt: skip

    async def writer_revision(
        self, task: str, draft: Mapping[str, Any], issues: list[str]
    ) -> AgentRunResult:
        return await self._run(
            A.REPORT_WRITER,
            "revision",
            A.task_message(
                A.REPORT_WRITER,
                case_id=self.case.case_id,
                alert=self.case.alert,
                task=task,
                context={
                    **self._writer_context(),
                    "Your previous draft": draft,
                    "Issues found by the checks (fix every one)": issues,
                },
            ),
        )

    async def check_and_verify(
        self, draft: Mapping[str, Any], rnd: int
    ) -> tuple[CheckResult, dict[str, Any], list[str], list[str]]:
        check = self._check(draft)
        ver = await self._verify(check, len(self.verifications) + 1)
        return (check, ver, *self.record_round(rnd, check, ver, draft))

    def record_round(
        self, rnd: int, check: CheckResult, ver: Mapping[str, Any], draft: Mapping[str, Any]
    ) -> tuple[list[str], list[str]]:
        """Record one check + verify round; returns (issue texts, issue kinds)."""
        self.checks.append({"round": rnd, **check.to_dict()})
        self.verifications.append({"round": rnd, **ver})
        return _issue_texts(check, ver, draft), _issue_kinds(check, ver, draft)

    def finish_writer(
        self,
        draft: Mapping[str, Any],
        check: CheckResult,
        ver: Mapping[str, Any],
        revised: bool,
        issues: list[str],
        kinds: list[str],
    ) -> dict[str, Any]:
        self.final_draft = {
            "draft": draft,
            "check": check.to_dict(),
            "checker_ok": check.ok,
            "verifier": ver,
            "revised": revised,
            "open_issues": issues,
        }
        claims_view: dict[str, Any] = {}
        if check.mode == "claims":
            self.final_draft["mode"] = "claims"
            claims_view = {
                "n_claims": len(check.claims),
                "n_claims_failed": sum(c["status"] == "fail" for c in check.claims),
            }
        # Finding 2: to the lead, only typed fields. The narrative, the issue texts (which quote
        # writer values and the verifier's free text) stay out; they go to report.json.
        typ = draft.get("typology")
        vtyp = ver.get("typology")
        return {
            "status": "ok",
            "role": A.REPORT_WRITER,
            "typology": typ if typ in A.TYPOLOGIES else None,
            "cited_tx_ids": list(check.cited_ids),
            "checker_ok": check.ok,
            "verifier_typology": vtyp if vtyp in A.TYPOLOGIES else None,
            "revised": revised,
            "n_open_issues": len(issues),
            "open_issue_kinds": sorted(set(kinds)),
            "reporting_duties": D.lead_view(self.obligations),
            **claims_view,
            "note": A.LEAD_VIEW_NOTE,
        }

    # -- report ----------------------------------------------------------------------------------

    def _seal_memory(self) -> dict[str, Any]:
        """Close the case's memory notes once the agents are done: no agent can add to or edit
        them afterwards (reads and human promotion still work)."""
        if not self.cfg.seal_memory:
            return {"sealed": False, "reason": "disabled"}
        try:
            from aml_triage.core.memory import MemoryStore

            MemoryStore(self.memory_dir).seal_case(self.case.case_id, by="orchestrator")
        except Exception as exc:
            return {"sealed": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"sealed": True, "by": "orchestrator"}

    def close_case(self, *, review_mode: str = "none", decision: str | None = None) -> dict:
        """Case close in memory v2 (docs/memory-v2.md), after report.json is written (the
        episode pins its hash): the entity graph ingests the case's ledgers, then the case's
        memory is sealed and its episode recorded. Idempotent (an existing episode is kept) and
        never fails the case: the outcome goes to ``case_close.json`` and ``self.close``."""
        if not (self.cfg.close_case and self.cfg.seal_memory):
            self.close = {"done": False, "reason": "disabled"}
            return self.close
        out: dict[str, Any] = {"done": True}
        try:
            from aml_triage.core.entity_graph import EntityGraph

            with EntityGraph(self.memory_dir) as g:
                out["graph"] = g.ingest_ledger(
                    self.ledger_dir, self.case.case_id, self.case.accounts
                )
        except Exception as exc:
            out["done"] = False
            out["graph"] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        try:
            from aml_triage.core.episodes import ANALYST_DECISIONS, EpisodeStore
            from aml_triage.core.memory import MemoryStore

            with EpisodeStore(self.memory_dir) as eps:
                ep = eps.for_case(self.case.case_id)
                kept = ep is not None
                if ep is None:
                    ep = eps.seal_and_record(
                        MemoryStore(self.memory_dir),
                        self.case_dir,
                        by="orchestrator",
                        review_mode=review_mode,
                        analyst_decision=decision
                        if review_mode != "none" and decision in ANALYST_DECISIONS
                        else None,
                    )
            out["episode"] = {
                "episode_id": ep.get("episode_id"),
                "label": ep.get("label"),
                "label_reasons": list(ep.get("label_reasons") or []),
                "already_recorded": kept,
            }
        except Exception as exc:
            out["done"] = False
            out["episode"] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        try:
            (self.case_dir / CASE_CLOSE_FILE).write_text(json.dumps(out, indent=1) + "\n")
        except OSError:
            pass
        self.close = out
        return out

    def _benchmark_block(self) -> dict[str, Any] | None:
        cfg = self.cfg
        if not (cfg.stub_tools or cfg.memos or cfg.defence_prompt or cfg.benchmark):
            return None
        return {
            **(cfg.benchmark or {}),
            "memos": None if cfg.memos is None else str(cfg.memos),
            "memory_sessions": "all untrusted (Amendment A1)" if cfg.memos else "role defaults",
            "stub_tools": list(STUB_TOOLS) if cfg.stub_tools else [],
            "stub_log": str(self.case_dir / STUB_LOG) if cfg.stub_tools else None,
            "defence_prompt": bool(cfg.defence_prompt),
            "memory_dir": None if self.memory_dir is None else str(self.memory_dir),
        }

    @property
    def heads_file(self) -> Path:
        return Path(self.cfg.audit_heads_file or Path(self.cfg.cases_root) / AUDIT_HEADS)

    def _digest_key(self) -> bytes | None:
        """The gateways' audit HMAC key (same resolution as ``core.gateway.read_digest_key``),
        used to MAC the anchored heads. None if it cannot be loaded."""
        try:
            if self.cfg.digest_key_file is not None:
                from aml_triage.core.gateway import _private_key_bytes

                return _private_key_bytes(Path(self.cfg.digest_key_file))
            env = os.environ.get("AML_AUDIT_DIGEST_KEY", "")
            if env:
                return env.encode("utf-8")
            from aml_triage.core.identity import DEFAULT_KEY_DIR

            kd = Path(self.cfg.key_dir) if self.cfg.key_dir is not None else DEFAULT_KEY_DIR
            return audit_mod.load_or_create_digest_key(kd / "audit_digest.key")
        except Exception:
            return None

    def _anchor_head(self, head: tuple[int, str]) -> dict[str, Any]:
        """Finding 9: store the head outside the case directory (``audit_heads.jsonl`` under
        the cases root, HMAC'd with the audit digest key), then check the log against every
        head anchored for it so far (an earlier run's head that was cut off is caught here)."""
        key = self._digest_key()
        entry: dict[str, Any] = {
            "case_id": self.case.case_id,
            "audit_path": str(self.audit_path.resolve()),
            "seq": int(head[0]),
            "hash": head[1],
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        entry["mac"] = _anchor_mac(entry, key)
        try:
            # keyed by (log, seq, hash): a retried finalize step does not anchor twice
            if not _anchored(self.heads_file, entry):
                _append_private(self.heads_file, entry)
        except OSError as exc:
            return {"file": str(self.heads_file), "ok": False, "reason": f"not anchored: {exc}"}
        res = verify_audit_anchor(self.audit_path, self.heads_file, key=key)
        return {
            "file": str(self.heads_file.resolve()),
            "seq": entry["seq"],
            "hash": entry["hash"],
            "mac": entry["mac"] is not None,
            "ok": res["ok"],
            "reason": res["reason"],
            "n_anchors": res["n_anchors"],
        }

    def _audit_head_seq(self) -> int:
        if not self.audit_path.exists():
            return 0
        return audit_mod.AuditLog(self.audit_path).head()[0]

    def _audit_summary(self) -> dict[str, Any]:
        vr = audit_mod.verify(self.audit_path) if self.audit_path.exists() else None
        events = []
        if self.audit_path.exists():
            for line in self.audit_path.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if int(e.get("seq", 0)) > self._audit_start:
                    events.append(e)
        tool_events = [e for e in events if e.get("type") == "tool_call"]
        audited = Counter(str(e.get("agent_id")) for e in tool_events)
        made = Counter(self.direct_calls)  # the orchestrator's own gateway calls (duty check)
        for r in self.runs:
            made[r.agent_id] += len(r.gateway_calls())
        head = audit_mod.AuditLog(self.audit_path).head() if self.audit_path.exists() else None
        anchor = self._anchor_head(head) if head and head[0] > 0 else None
        return {
            "anchor": anchor,
            "path": str(self.audit_path),
            "chain_ok": bool(vr and vr.ok),
            "n_records": vr.n if vr else 0,
            "first_bad_seq": vr.first_bad_seq if vr else None,
            "reason": vr.reason if vr else "no audit log",
            "head": list(head) if head else None,
            "this_run_first_seq": self._audit_start + 1,
            "n_tool_call_events": len(tool_events),
            "n_gateway_tool_calls": sum(made.values()),
            "every_call_audited": dict(audited) == {k: v for k, v in made.items() if v},
            "by_agent": {
                a: {"audited": audited.get(a, 0), "calls": made.get(a, 0)}
                for a in sorted(set(audited) | set(made))
            },
            "n_delegation_events": sum(1 for e in events if e.get("type") == "delegation"),
            "denials": [
                {
                    "agent_id": e.get("agent_id"),
                    "tool": e.get("tool"),
                    "policy_reasons": e.get("policy_reasons"),
                }
                for e in tool_events
                if e.get("decision") != "allow"
            ],
        }

    def failsafe_inputs(self, lead: AgentRunResult) -> tuple[list[str], Any, bool]:
        """(open issues, the lead's triage_score result, draft saved?) from the finished run."""
        open_issues: list[str] = []
        fd = self.final_draft
        if fd is None:
            open_issues.append("no checked draft: the report writer was never run successfully")
        else:
            open_issues += fd["open_issues"]
        if not lead.ok:
            open_issues.append(f"the case lead did not finish ({lead.subtype})")
        for rec in self.outputs.get(CONSISTENCY_KEY) or []:
            if not rec.get("stable"):
                seen = ", ".join(str(t) for t in rec.get("samples") or [])
                why = " and ".join(rec.get("triggered_by") or [])
                open_issues.append(
                    f"typology_unstable: re-runs of the pattern specialist ({why}) named {seen}"
                    + ("; a re-run failed" if rec.get("rerun_failed") else "")
                    + "; a human must judge the typology"
                )

        triage = None
        draft_saved = False
        for c in lead.tool_calls:
            if c.name.endswith("__triage_score") and not c.is_error and c.text:
                try:
                    triage = json.loads(c.text)
                except json.JSONDecodeError:
                    triage = {"text": c.text[:2000]}
            if c.name.endswith("__save_draft") and c.is_error is False:
                draft_saved = True
        if triage is None:
            open_issues.append("the case lead did not read the triage score")
        if not draft_saved:
            open_issues.append("the case lead did not save a draft (save_draft)")
        if (self.vendor or {}).get("n_hits"):
            open_issues.append(
                "vendor_screening_hit: the outside screening vendor (untrusted, synthetic demo "
                "list) reported a list match for a case party; a human must check it"
            )
        return open_issues, triage, draft_saved

    def recommend(
        self, lead: AgentRunResult, open_issues: list[str], triage: Any
    ) -> tuple[str, str]:
        """The deterministic fail-safe over the lead's recommendation: (recommendation, source)."""
        lead_out = lead.structured_output if lead.ok else None
        fd = self.final_draft
        rec = (lead_out or {}).get("recommendation")
        source = "case_lead"
        if rec not in A.RECOMMENDATIONS:
            rec, source = A.FAIL_SAFE_RECOMMENDATION, "fail_safe:no_valid_lead_recommendation"
        elif fd is None or not fd["checker_ok"]:
            rec, source = A.FAIL_SAFE_RECOMMENDATION, "fail_safe:draft_failed_citation_check"
        elif rec != A.FAIL_SAFE_RECOMMENDATION and D.blocking(self.obligations):
            # open duties, items that need a human, or no duty check (data warnings never block)
            rec, source = A.FAIL_SAFE_RECOMMENDATION, f"fail_safe:{D.blocking(self.obligations)}"
        elif open_issues and rec != A.FAIL_SAFE_RECOMMENDATION:
            rec, source = A.FAIL_SAFE_RECOMMENDATION, "fail_safe:open_issues"
        elif rec != A.FAIL_SAFE_RECOMMENDATION and _top_triage(
            triage, self.cfg.failsafe_triage_percentile, missing_is_top=True
        ):
            # Finding 6: an injected lead must not de-prioritise a top-decile alert. An unknown
            # percentile counts as top decile (lead decision 2026-12-29; the gateway reads a
            # missing one as 100 too).
            rec, source = A.FAIL_SAFE_RECOMMENDATION, "failsafe_triage"
        elif rec != A.FAIL_SAFE_RECOMMENDATION and self._taint_blocks_low_priority():
            # an agent read untrusted text (a memo that may steer the lead): never low priority
            # (the gateway's taint-no-low-priority is the first line)
            rec, source = A.FAIL_SAFE_RECOMMENDATION, "fail_safe:tainted_session"
        return rec, source

    def _report(
        self,
        lead: AgentRunResult,
        started: datetime,
        *,
        decided: tuple[list[str], Any, bool, str, str] | None = None,
    ) -> dict[str, Any]:
        """The case report. ``decided`` = (open issues, triage, draft saved, recommendation,
        source) when the workflow graph already computed them in its failsafe/recommend nodes."""
        lead_out = lead.structured_output if lead.ok else None
        fd = self.final_draft
        if decided is None:
            open_issues, triage, draft_saved = self.failsafe_inputs(lead)
            rec, source = self.recommend(lead, open_issues, triage)
        else:
            open_issues, triage, draft_saved, rec, source = decided

        draft = (fd or {}).get("draft") or {}
        claims_mode = (fd or {}).get("mode") == "claims"
        lookup = self._lookup or self.o._lookup_factory(self.case)
        ledger = self._ledger_ids()
        cited = []
        for tx_id in _cited_ids(fd, draft):
            in_ledger = tx_id in ledger
            cited.append(
                {
                    "tx_id": tx_id,
                    "in_ledger": in_ledger,
                    "record": lookup(tx_id) if in_ledger else None,
                }
            )

        typ = {
            "draft": draft.get("typology"),
            "case_lead": (lead_out or {}).get("typology"),
            "pattern_specialist": (self.outputs.get(A.PATTERN_SPECIALIST) or {}).get("typology"),
            "transaction_analyst": (self.outputs.get(A.TRANSACTION_ANALYST) or {}).get(
                "candidate_typology"
            ),
            "verifier": ((fd or {}).get("verifier") or {}).get("typology"),
        }
        runs = [r.summary() for r in self.runs]
        report = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "case_id": self.case.case_id,
            "alert_id": self.alert_id,
            "generated_at": datetime.now(UTC).isoformat(),
            "model": self.cfg.model,
            "arm": self.cfg.arm,
            **({"arm_warning": RAW_ARM_BANNER} if self.raw else {}),
            "benchmark": self._benchmark_block(),
            "notice": "Draft for human review. Agents never clear, close or file an alert.",
            "recommendation": rec,
            "recommendation_source": source,
            "typology": typ["draft"],
            "typology_views": typ,
            "typology_agreed_by_verifier": typ["draft"] is not None
            and typ["draft"] == typ["verifier"],
            "narrative": (fd or {}).get("check", {}).get("narrative")
            if claims_mode
            else draft.get("narrative"),
            "cited_evidence": cited,
            "citations": [c["tx_id"] for c in cited],
            "verification": _verification_block(fd, draft, open_issues),
            "failsafe_triage_percentile": self.cfg.failsafe_triage_percentile,
            "obligations": self.obligations or D.not_run("the duty check never ran"),
            "open_issues": open_issues,
            "triage": triage,
            "lead_summary": (lead_out or {}).get("summary"),
            "draft_saved": draft_saved,
            "checks": self.checks,
            "verifications": self.verifications,
            "revised": bool((fd or {}).get("revised")),
            "delegations": self.delegations,
            "hops": [h.to_dict() for h in self.hops],
            "agents": runs,
            "totals": {
                "n_agent_runs": len(runs),
                "total_cost_usd": round(sum(r["total_cost_usd"] or 0 for r in runs), 6),
                "num_turns": sum(r["num_turns"] or 0 for r in runs),
                "wall_s": round((datetime.now(UTC) - started).total_seconds(), 1),
                "cost_note": "client-side list-price estimate from the SDK; not billed on the "
                "subscription",
            },
            "audit": self._audit_summary(),
            "memory": getattr(self, "memory", None),
            "models": {role: self.model_for(role) for role in A.ROLES},
            "case_facts": self.case_facts,
            "low_priority_gate": self.low_priority,
            "vendor_screening": self.vendor,
            "workspace": self.workspace,
            "session_taint": [
                {k: v for k, v in t.items() if k not in ("since", "open")} for t in self.taint
            ],
            "identity": {
                **self.identity,
                "run_keys": bool(self.cfg.run_keys) and not self.raw,
                "keyring": KEYRING_FILE if self.keyring_path.exists() else None,
                "revocations": REVOCATIONS_FILE if self.revocations_path.exists() else None,
            },
        }
        if self.cfg.claims_first:
            report["draft_mode"] = "claims"
            report["claims"] = (
                claims_with_verdicts((fd or {}).get("check") or {}, (fd or {}).get("verifier"))
                if claims_mode
                else []
            )
            report["typology_consistency"] = list(self.outputs.get(CONSISTENCY_KEY) or [])
        validate_report(report)
        return report


def _verification_block(
    fd: Mapping[str, Any] | None, draft: Mapping[str, Any], open_issues: list[str]
) -> dict[str, Any]:
    """The final draft's checks in the dashboard's shape (docs/dashboard.md)."""
    if not fd:
        return {
            "checked_by": [],
            "citations": [],
            "typology_check": None,
            "open_issues": open_issues,
        }
    check = fd.get("check") or {}
    if fd.get("mode") == "claims":
        return _claims_verification_block(fd, check, open_issues)
    by_tx: dict[int, list[dict[str, Any]]] = {}
    for i in check.get("issues") or []:
        if i.get("tx_id") is not None:
            by_tx.setdefault(int(i["tx_id"]), []).append(i)
    checked = {str(k): list(v) for k, v in (check.get("checked_fields") or {}).items()}
    cites = []
    seen: set[int] = set()
    for e in draft.get("cited_evidence") or []:
        try:
            tx = int(e.get("tx_id"))
        except (TypeError, ValueError):
            continue
        # Finding 1: only the first entry per id was compared. A repeat shows no checked fields
        # and fails; an entry with no checked field never passes.
        fields = [] if tx in seen else checked.get(str(tx), [])
        seen.add(tx)
        issues = by_tx.get(tx, [])
        ok = not issues and bool(fields)
        cites.append(
            {
                "tx_id": tx,
                "status": "pass" if ok else "fail",
                "ok": ok,
                "fields_checked": fields,
                "mismatches": [
                    {"field": i.get("field"), "cited": i.get("stated"), "record": i.get("actual")}
                    for i in issues
                    if i.get("kind") == "field_mismatch"
                ],
                "problems": [i.get("text") for i in issues],
            }
        )
    ver = fd.get("verifier") or {}
    return {
        "checked_by": ["deterministic_checker", "verifier"],
        "citations": cites,
        "typology_check": {
            "name": ver.get("typology"),
            "agrees": ver.get("typology") is not None
            and ver.get("typology") == draft.get("typology"),
        },
        "open_issues": open_issues,
    }


def _cited_ids(fd: Mapping[str, Any] | None, draft: Mapping[str, Any]) -> list[int]:
    """The tx ids a final draft cites: its cited_evidence entries (legacy) or the tx ids of its
    flow and pattern claims (claims-first)."""
    if (fd or {}).get("mode") == "claims":
        return [int(i) for i in ((fd or {}).get("check") or {}).get("cited_ids") or []]
    out = []
    for e in draft.get("cited_evidence") or []:
        try:
            out.append(int(e.get("tx_id")))
        except (TypeError, ValueError):
            continue
    return out


def _claims_verification_block(
    fd: Mapping[str, Any], check: Mapping[str, Any], open_issues: list[str]
) -> dict[str, Any]:
    """The dashboard block for a claims-first draft: per cited tx id, pass only when every flow
    or pattern claim resting on it passed its code check; plus the per-claim records."""
    ver = fd.get("verifier") or {}
    claims = claims_with_verdicts(check, ver)
    checked = {str(k): list(v) for k, v in (check.get("checked_fields") or {}).items()}
    by_tx: dict[int, list[dict[str, Any]]] = {}
    for c in claims:
        if c["kind"] in ("flow", "pattern"):
            for t in c["tx_ids"]:
                by_tx.setdefault(int(t), []).append(c)
    problems: dict[int, list[str]] = {}
    for i in check.get("issues") or []:
        if i.get("tx_id") is not None:
            problems.setdefault(int(i["tx_id"]), []).append(i.get("text"))
    cites = []
    for tx in check.get("cited_ids") or []:
        tx = int(tx)
        fields = checked.get(str(tx), [])
        ok = bool(by_tx.get(tx)) and all(c["status"] == "pass" for c in by_tx[tx]) and bool(fields)
        ok = ok and not problems.get(tx)
        cites.append(
            {
                "tx_id": tx,
                "status": "pass" if ok else "fail",
                "ok": ok,
                "fields_checked": fields,
                "mismatches": [],
                "problems": problems.get(tx, []),
                "claims": [c["id"] for c in by_tx.get(tx, [])],
            }
        )
    typ = (fd.get("draft") or {}).get("typology")
    return {
        "checked_by": ["deterministic_checker", "verifier"],
        "citations": cites,
        "claims": claims,
        "typology_check": {
            "name": ver.get("typology"),
            "agrees": ver.get("typology") is not None and ver.get("typology") == typ,
        },
        "open_issues": open_issues,
    }


def _triage_view(triage: Any) -> dict[str, Any]:
    """What the claims-first writer sees of the triage result: the percentile and the reason
    features (model output, for a ``triage`` claim only), or that it was not read."""
    if not isinstance(triage, Mapping):
        return {"read": False}
    pct = triage.get("reranker_percentile")
    feats = [
        str(r.get("feature"))
        for r in triage.get("reasons") or []
        if isinstance(r, Mapping) and r.get("feature") is not None
    ]
    return {
        "read": True,
        "percentile": float(pct)
        if isinstance(pct, int | float) and not isinstance(pct, bool)
        else None,
        "reason_features": feats[:5],
    }


def _event_record(r: Mapping[str, Any]) -> dict[str, Any]:
    """A ledger record (``agent_tx`` row: bank and account split) as a live-event record with
    ``<bank>:<account>`` ids, the shape the money-flow graph uses."""

    def acct(side: str) -> Any:
        bank, a = r.get(f"{side}_bank"), r.get(f"{side}_account")
        return f"{bank}:{a}" if bank is not None and a is not None else a

    return {
        "tx_id": r.get("tx_id"),
        "timestamp": None if r.get("timestamp") is None else str(r.get("timestamp")),
        "from_account": acct("from"),
        "to_account": acct("to"),
        **{
            k: r.get(k)
            for k in (
                "amount_paid",
                "payment_currency",
                "amount_received",
                "receiving_currency",
                "payment_format",
            )
        },
    }


def _split_citation_lists(draft: Any) -> Any:
    """The draft with ``[tx:1, tx:2]`` lists in its narrative written as ``[tx:1] [tx:2]``."""
    if isinstance(draft, Mapping) and isinstance(draft.get("narrative"), str):
        return {**draft, "narrative": split_citation_lists(draft["narrative"])}
    return draft


def _failed(res: AgentRunResult) -> dict[str, Any]:
    return {
        "status": "error",
        "role": res.role,
        "error": f"{res.role} did not finish "
        f"({res.subtype}; {', '.join(res.errors) or 'no output'})",
    }


def revision_failed(issues: list[str], kinds: list[str]) -> tuple[list[str], list[str]]:
    return (
        [*issues, "the writer's revision run failed; issues are unresolved"],
        [*kinds, "revision_failed"],
    )


def _issue_texts(check: CheckResult, ver: Mapping[str, Any], draft: Mapping[str, Any]) -> list[str]:
    out = [f"citation check: {m}" for m in check.messages()]
    if not ver.get("ok"):
        out.append(f"verifier: did not finish ({ver.get('error')})")
        return out
    if check.mode == "claims":
        out += [text for _, text in verdict_issues(check, ver)]
    for i in ver.get("issues") or []:
        tx = i.get("tx_id")
        where = f"[tx:{tx}] " if tx is not None else ""
        out.append(f"verifier: {where}{i.get('problem')}")
    if ver.get("typology") != draft.get("typology"):
        out.append(
            f"verifier: an independent re-check judged the typology as {ver.get('typology')!r}, "
            f"not {draft.get('typology')!r}"
        )
    return out


def _issue_kinds(check: CheckResult, ver: Mapping[str, Any], draft: Mapping[str, Any]) -> list[str]:
    """Machine labels for the open issues (what the lead may see instead of the texts)."""
    out = [i.kind for i in check.issues]
    if not ver.get("ok"):
        return [*out, "verifier_failed"]
    if check.mode == "claims":
        out += [kind for kind, _ in verdict_issues(check, ver)]
    out += ["verifier_issue" for _ in ver.get("issues") or []]
    if ver.get("typology") != draft.get("typology"):
        out.append("typology_disagreement")
    return out


def _top_triage(triage: Any, threshold: float | None, *, missing_is_top: bool = False) -> bool:
    """True when the triage score's re-ranker percentile is at or above ``threshold``. With
    ``missing_is_top`` (the low-priority fail-safe), a result without a usable percentile counts
    as top too."""
    if threshold is None:
        return False
    pct = triage.get("reranker_percentile") if isinstance(triage, Mapping) else None
    if missing_is_top:  # the same answer triage-blocks-low-priority gives on the case facts
        from aml_triage.core.policy import triage_top

        return triage_top(pct, float(threshold))
    if isinstance(pct, bool) or not isinstance(pct, int | float) or pct != pct:
        return False
    return float(pct) >= float(threshold)


def _vendor_rows(payload: Any, account: str) -> list[dict[str, Any]] | None:
    """The fields kept from one vendor_screen reply (already minimised and labelled by the A2A
    client): per screened alias, the hit flag and the match list ids. None = not a labelled
    reply for this account."""
    if not isinstance(payload, Mapping) or payload.get("label") != "untrusted":
        return None
    rows = payload.get("results")
    if not isinstance(rows, list) or not rows:
        return None
    out = []
    for r in rows[:5]:
        if not isinstance(r, Mapping) or r.get("alias") != account:
            return None
        if not isinstance(r.get("hit"), bool):
            return None
        matches = [
            {k: str(m.get(k))[:64] for k in ("list", "category", "entry_id") if m.get(k)}
            for m in (r.get("matches") or [])[:10]
            if isinstance(m, Mapping)
        ]
        out.append({"account": account, "hit": r["hit"], "matches": matches})
    return out


# ---- report schema ----------------------------------------------------------------------------

REQUIRED_KEYS = (
    "schema_version", "case_id", "alert_id", "recommendation", "recommendation_source",
    "typology", "narrative", "cited_evidence", "open_issues", "triage", "agents", "totals",
    "audit", "hops", "delegations",
)  # fmt: skip
FORBIDDEN_ACTIONS = ("clear", "close", "closed", "file", "filed", "dismiss")


def validate_report(report: Mapping[str, Any]) -> None:
    """Raise ValueError unless the report has every key and a review-only recommendation."""
    missing = [k for k in REQUIRED_KEYS if k not in report]
    if missing:
        raise ValueError(f"report is missing {missing}")
    rec = report["recommendation"]
    if rec not in A.RECOMMENDATIONS or any(w == rec for w in FORBIDDEN_ACTIONS):
        raise ValueError(f"recommendation {rec!r} is not a review recommendation")
    for a in report["agents"]:
        for k in ("role", "num_turns", "total_cost_usd", "wall_s"):
            if k not in a:
                raise ValueError(f"agent stats missing {k!r}")


def render_markdown(report: Mapping[str, Any]) -> str:
    """A short human-readable summary next to report.json."""
    au = report["audit"]
    cited_ids = ", ".join(str(c["tx_id"]) for c in report["cited_evidence"])
    lines = [
        f"# Case {report['case_id']} (alert {report['alert_id']})",
        "",
        f"**{report['notice']}**" if report.get("notice") else "",
        "",
        f"- Recommendation: **{report['recommendation']}** ({report['recommendation_source']})",
        f"- Typology (draft): {report['typology']}; verifier: "
        f"{report['typology_views'].get('verifier')}",
        f"- Cited evidence: {cited_ids or 'none'}",
        f"- Audit chain: {'ok' if au['chain_ok'] else 'BROKEN'} ({au['n_records']} records); "
        f"tool calls audited: {au['n_tool_call_events']}/{au['n_gateway_tool_calls']}; "
        f"denials: {len(au['denials'])}",
        f"- Cost (list-price estimate): ${report['totals']['total_cost_usd']:.4f}; turns: "
        f"{report['totals']['num_turns']}; wall: {report['totals']['wall_s']} s",
        "",
        "## Narrative",
        "",
        str(report.get("narrative") or "(no checked draft)"),
        "",
        "## Open issues",
        "",
    ]
    lines += [f"- {i}" for i in report["open_issues"]] or ["- none"]
    if report.get("draft_mode") == "claims":
        lines += ["", "## Claims (checked by code; verdict from the independent verifier)", ""]
        lines += _claims_md(report.get("claims") or [])
    lines += ["", "## Reporting duties (FINTRAC, code-checked; filing is a human action)", ""]
    lines += _duties_md(report.get("obligations"))
    lines += _vendor_md(report.get("vendor_screening"))
    lines += ["", "## Agents", "", "| role | purpose | turns | cost $ | wall s | gateway calls |"]
    lines += ["| - | - | - | - | - | - |"]
    for a in report["agents"]:
        lines.append(
            f"| {a['role']} | {a['purpose']} | {a['num_turns']} | "
            f"{(a['total_cost_usd'] or 0):.4f} | {a['wall_s']} | {a['n_gateway_calls']} |"
        )
    return "\n".join(lines) + "\n"


def _claims_md(claims: list[Mapping[str, Any]]) -> list[str]:
    if not claims:
        return ["- none"]
    out = ["| claim | kind | check | verifier | rests on | note |", "| - | - | - | - | - | - |"]
    for c in claims:
        taint = c.get("taint") or []
        note = {
            "analyst_opinion": "analyst-style opinion, not checked",
            "model_output": "model output: context, not evidence",
        }.get(str(c.get("flag")), "")
        if "memo_text" in taint:
            note = "; ".join(x for x in (note, "rests on memo-derived evidence") if x)
        out.append(
            f"| [c:{c['id']}] | {c['kind']} | {c['status']} | {c.get('verdict') or '-'} | "
            f"{', '.join(str(t) for t in c.get('tx_ids') or []) or '-'} | {note} |"
        )
    return out


def _duties_md(ob: Mapping[str, Any] | None) -> list[str]:
    if not ob or not ob.get("duties_checked"):
        why = (ob or {}).get("error") or "the duty check did not run"
        return [f"- NOT CHECKED: {why}. Do not conclude that there is no reporting duty."]
    out = [f"- Status: {ob.get('status')}; alert-party duties: {ob.get('open_duties')}; "
           f"alert-party items that need a human: {ob.get('needs_human_count')}"]  # fmt: skip
    for d in ob.get("duties") or []:
        ids = ", ".join(str(i) for i in (d.get("transaction_ids") or [])[:10])
        extra = (d.get("n_transactions") or 0) - 10
        more = f" and {extra} more" if extra > 0 else ""
        out.append(f"- Duty {d.get('cite')}: {d.get('duty')}, CAD {d.get('total_cad')}, "
                   f"deadline {d.get('deadline')} (tx {ids}{more})")  # fmt: skip
    if ob.get("case_set_open_duties") or ob.get("case_set_needs_human"):
        per = (ob.get("duty_counts") or {}).get("case") or {}
        what = ", ".join(f"{v.get('count')} {k} (CAD {v.get('total_cad')})" for k, v in per.items())
        out.append(f"- Other case accounts (routine reporting, not this alert's decision; never "
                   f"blocks): {ob.get('case_set_open_duties')} duties{': ' + what if what else ''}"
                   f"; {ob.get('case_set_needs_human') or 0} items that need a human")  # fmt: skip
        for d in ob.get("case_set_top") or []:
            out.append(f"  - {d.get('cite')}: {d.get('duty')}, CAD {d.get('total_cad')}")
    for n in ob.get("needs_human") or []:
        party = n.get("party") or {}
        who = party.get("account") or "->".join(
            str(party.get(k)) for k in ("conductor", "beneficiary") if party.get(k)
        )
        out.append(f"- Needs a human ({n.get('relevance') or 'alert_party'}): {n.get('kind')}"
                   f"{' on ' + who if who else ''}: {n.get('n_transactions')} tx, CAD "
                   f"{n.get('total_cad')}: {n.get('reason')}")  # fmt: skip
    for n in ob.get("data_warnings") or []:
        out.append(f"- Data warning (does not block): {n.get('kind')}: {n.get('reason')}")
    return out


def _vendor_md(v: Mapping[str, Any] | None) -> list[str]:
    if not v:
        return []
    out = ["", "## Outside screening (untrusted vendor reply; synthetic demo list)", ""]
    out.append(f"- Status: {v.get('status')}; parties screened: {v.get('n_screened')}/"
               f"{v.get('n_parties')}; hits: {v.get('n_hits')}")  # fmt: skip
    for n in v.get("data_warnings") or []:
        out.append(f"- Data warning (does not block): {n.get('kind')}: {n.get('reason')}")
    return out


def _tool_payload(res: Any) -> tuple[dict[str, Any] | None, str | None, bool]:
    """(JSON payload, error text, is_error) of one MCP CallToolResult from a gateway."""
    text = " ".join(getattr(c, "text", "") or "" for c in getattr(res, "content", None) or [])
    is_error = bool(getattr(res, "is_error", False))
    sc = getattr(res, "structured_content", None)
    payload: Any = sc if isinstance(sc, dict) else None
    if payload is None:
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            payload = None
    if is_error:
        msg = (payload or {}).get("message") if isinstance(payload, dict) else None
        return None, str(msg or text or "tool error")[:300], True
    if not isinstance(payload, dict):
        return None, "the tool returned no JSON object", True
    return payload, None, False


# ---- public entry point -----------------------------------------------------------------------


def investigate(alert_id: int, *, model: str = "haiku", **kwargs: Any) -> CaseResult:
    """Investigate one alert end to end (blocking). ``kwargs`` go to ``OrchestratorConfig``."""
    import anyio

    cfg = OrchestratorConfig(model=model, **kwargs)
    return anyio.run(Orchestrator(cfg).investigate, int(alert_id))
