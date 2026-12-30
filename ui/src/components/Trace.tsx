import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import type { Agent, Bundle, Token, ToolCallEvent, TraceEvent } from "../bundle";
import { capitalise, pretty } from "../format";
import { useNameOf, type NameOf } from "../names";
import { Row, SummaryList, Tag } from "./gov";

interface Props {
  bundle: Bundle;
  cursor: number; // number of events shown (0..N)
  setCursor: (n: number) => void;
  playing: boolean;
  setPlaying: (p: boolean) => void;
  speed: number;
  setSpeed: (s: number) => void;
  speeds: number[];
  onSelectTx: (txId: number) => void;
  /** live run: events still arriving */
  live?: boolean;
  /** the folded step list, opened by the case page after a jump from the graph */
  stepsOpen: boolean;
  setStepsOpen: (open: boolean) => void;
}

function tokenSummary(t: Token): string {
  const parts = [`${t.tools.length} tool${t.tools.length === 1 ? "" : "s"}`];
  if (t.read_only != null) parts.push(t.read_only ? "read-only" : "can write drafts");
  if (t.n_accounts != null) parts.push(`${t.n_accounts} accounts`);
  if (t.hop_signed != null) parts.push(t.hop_signed ? "signed" : "unsigned");
  if (t.expires_at) parts.push(`expires ${t.expires_at.slice(11, 16)}Z`);
  return parts.join(", ");
}

function argText(args: Record<string, string | number | null>, nameOf: NameOf): string {
  return Object.entries(args)
    .filter(([, v]) => v != null) // unset optional arguments add nothing
    .map(([k, v]) => `${k}=${typeof v === "string" && v.includes(":") ? nameOf(v) : v}`)
    .join(", ");
}

/** Elapsed time as m:ss from the start of the investigation. */
function clock(ms: number | null | undefined): string {
  if (ms == null) return "";
  const s = Math.round(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** The acting agent: the last hop of the token chain ("case lead → verifier" acts as verifier). */
const actor = (e: TraceEvent): string =>
  e.kind === "tool_call" ? pretty(e.chain[e.chain.length - 1] ?? e.agent_id) : pretty(e.agent_id);

function EventRow({ e, current, onClick, onSelectTx }: {
  e: TraceEvent; current: boolean; onClick: () => void; onSelectTx: (id: number) => void;
}) {
  const nameOf = useNameOf();
  const denied = e.kind === "tool_call" && e.decision === "deny";
  const cls = ["moj-timeline__item", denied ? "app-log__denied" : "", current ? "app-log__current" : ""].join(" ").trim();
  let title: ReactNode = null;
  let byline: string | null = null;
  let desc: ReactNode = null;
  if (e.kind === "tool_call") {
    byline = actor(e);
    title = <>{pretty(e.tool)}{denied ? ": denied" : e.is_error ? ": tool error" : ""}</>;
    const ids = e.returned_tx_ids;
    desc = (
      <>
        <p className="govuk-body-s govuk-!-margin-bottom-1">{argText(e.args, nameOf) || "No arguments"}</p>
        {e.audit_match === "mismatch" ? <p className="govuk-body-s app-error govuk-!-margin-bottom-1">The span differs from the audit log.</p> : null}
        {denied && e.denial ? e.denial.map((d) => <p key={d.rule} className="govuk-body-s app-error govuk-!-margin-bottom-1">{d.rule}: {d.reason}</p>)
          : ids.length ? (
            <p className="govuk-body-s govuk-!-margin-bottom-0">
              Returned {ids.length} payment{ids.length === 1 ? "" : "s"}{e.truncated ? " (truncated)" : ""}:{" "}
              {ids.slice(0, 6).map((id, i) => (
                <span key={id}>{i ? ", " : ""}<button type="button" className="app-link-button" onClick={(ev) => { ev.stopPropagation(); onSelectTx(id); }}>{id}</button></span>
              ))}
              {ids.length > 6 ? ` and ${ids.length - 6} more` : ""}
            </p>
          ) : null}
      </>
    );
  } else if (e.kind === "delegation" || e.kind === "agent_start") {
    title = e.kind === "agent_start" ? <>{pretty(e.target)} opened the case</> : <>Handed off to {pretty(e.target)}</>;
    byline = e.kind === "agent_start" ? null : pretty(e.agent_id);
    desc = <p className="govuk-body-s govuk-!-margin-bottom-0" title={e.token.tools.join(", ")}>Token: {tokenSummary(e.token)}</p>;
  } else {
    title = <>{pretty(e.agent_id)} finished{e.kind === "agent_end" && e.status === "ERROR" ? " with an error" : ""}</>;
  }
  return (
    <div className={cls} data-cur={current ? "1" : undefined} onClick={onClick}>
      <div className="moj-timeline__header">
        <h3 className="moj-timeline__title">{title}</h3>{" "}
        {byline ? <p className="moj-timeline__byline">by {byline}</p> : null}
      </div>
      <p className="moj-timeline__date">{clock(e.t_ms)}</p>
      {desc ? <div className="moj-timeline__description">{desc}</div> : null}
    </div>
  );
}

const TOOL_NOUN: Record<string, [string, string]> = {
  account_summary: ["account summary", "account summaries"],
  flow_summary: ["money-flow summary", "money-flow summaries"],
  get_transaction: ["payment lookup", "payment lookups"],
  list_transactions: ["payment list", "payment lists"],
  get_evidence: ["evidence lookup", "evidence lookups"],
  list_evidence: ["evidence list", "evidence lists"],
  reporting_obligations: ["reporting-duty read", "reporting-duty reads"],
  case_timeline: ["timeline", "timelines"],
  counterparty_risk: ["counterparty check", "counterparty checks"],
  counterparties: ["counterparty list", "counterparty lists"],
  structuring_scan: ["structuring scan", "structuring scans"],
  graph_paths: ["path search", "path searches"],
  normalise_amounts: ["amount conversion", "amount conversions"],
  entity_owner: ["owner lookup", "owner lookups"],
  reference_search: ["guidance search", "guidance searches"],
  web_search: ["web search", "web searches"],
  memory_search: ["memory search", "memory searches"],
  memory_write: ["memory note", "memory notes"],
  ws_read: ["workspace read", "workspace reads"],
  ws_write: ["workspace write", "workspace writes"],
  triage_score: ["model score read", "model score reads"],
  save_draft: ["draft saved", "drafts saved"],
};

const noun = (tool: string, k: number): string => {
  const [one, many] = TOOL_NOUN[tool] ?? [pretty(tool), pretty(tool)];
  return k === 1 ? one : many;
};

/** One line per agent: what it looked at, in words, and anything the gateway denied, with its
 *  own calls folded underneath. `complete`: the whole recorded case is shown (not live). */
function AgentSummary({ agents, shown, complete }: { agents: Agent[]; shown: TraceEvent[]; complete: boolean }) {
  const nameOf = useNameOf();
  const calls = new Map<string, ToolCallEvent[]>();
  const delegated = new Map<string, number>();
  const states = new Map<string, "active" | "done">();
  for (const e of shown) {
    if (e.kind === "delegation" || e.kind === "agent_start") {
      states.set(e.target, "active");
      // a one-call session of the agent itself ("case_lead:duty-check") is not a delegation
      if (e.kind === "delegation" && !e.target.startsWith(`${e.agent_id}:`)) delegated.set(e.agent_id, (delegated.get(e.agent_id) ?? 0) + 1);
    }
    if (e.kind === "agent_end") states.set(e.agent_id, "done");
    if (e.kind === "tool_call") {
      if (!states.has(e.agent_id)) states.set(e.agent_id, "active");
      calls.set(e.agent_id, [...(calls.get(e.agent_id) ?? []), e]);
    }
  }
  const line = (a: Agent, own: ToolCallEvent[]) => {
    const counts = new Map<string, number>();
    for (const c of own) counts.set(c.tool, (counts.get(c.tool) ?? 0) + 1);
    const parts = [...counts].sort((x, y) => y[1] - x[1]).map(([tool, k]) => `${k} ${noun(tool, k)}`);
    const d = delegated.get(a.agent_id) ?? 0;
    if (d) parts.unshift(`delegated ${d} task${d === 1 ? "" : "s"}`);
    const shownParts = parts.length > 4 ? [...parts.slice(0, 3), `${parts.length - 3} other kinds of lookup`] : parts;
    return shownParts.length ? capitalise(shownParts.join(", ")) : "No tool calls";
  };
  return (
    <SummaryList>
      {agents.map((a) => {
        const seen = states.get(a.agent_id);
        const state = seen === "done" || (complete && seen) ? "done" : seen ?? "waiting";
        const own = calls.get(a.agent_id) ?? [];
        const denied = own.filter((c) => c.decision === "deny").length;
        return (
          <Row key={a.agent_id} k={capitalise(pretty(a.agent_id))}>
            <span className={state === "waiting" ? "app-secondary" : ""}>
              {state === "waiting" ? "Not started" : line(a, own)}
              {state === "active" ? <strong> (working)</strong> : null}
            </span>
            {denied ? <strong className="app-error">, {denied} denied by the gateway</strong> : null}
            {own.length ? (
              <details className="govuk-details govuk-!-margin-top-1 govuk-!-margin-bottom-0">
                <summary className="govuk-details__summary"><span className="govuk-details__summary-text">Its {own.length} call{own.length === 1 ? "" : "s"}</span></summary>
                <div className="govuk-details__text">
                  <ol className="govuk-list govuk-list--number govuk-!-font-size-16">
                    {own.map((c) => (
                      <li key={c.idx} className={c.decision === "deny" ? "app-error" : ""}>
                        {capitalise(noun(c.tool, 1))}{Object.keys(c.args).length ? `: ${argText(c.args, nameOf)}` : ""}
                        {c.decision === "deny" ? ` (denied: ${c.denial?.map((d) => d.reason).join("; ") ?? "by policy"})` : ""}
                      </li>
                    ))}
                  </ol>
                </div>
              </details>
            ) : null}
          </Row>
        );
      })}
    </SummaryList>
  );
}

export function Trace({
  bundle, cursor, setCursor, playing, setPlaying, speed, setSpeed, speeds, onSelectTx, live = false, stepsOpen, setStepsOpen,
}: Props) {
  const events = bundle.trace.events;
  const n = events.length;
  const [deniedOnly, setDeniedOnly] = useState(false);
  const listRef = useRef<HTMLDivElement>(null);
  const shown = useMemo(() => events.slice(0, cursor), [events, cursor]);
  const rows = deniedOnly
    ? shown.filter((e) => e.kind === "tool_call" && e.decision === "deny")
    : shown;
  const auditOnly = events.some((e) => e.kind === "tool_call" && e.audit_match === "audit_only");

  useEffect(() => {
    const list = listRef.current;
    const row = list?.querySelector<HTMLElement>('[data-cur="1"]');
    if (!list || !row) return;
    const top = row.offsetTop - list.offsetTop;
    const bottom = top + row.offsetHeight;
    if (bottom > list.scrollTop + list.clientHeight) list.scrollTop = bottom - list.clientHeight + 8;
    else if (top < list.scrollTop) list.scrollTop = top - 8;
  }, [cursor, deniedOnly]);

  return (
    <>
      <h2 className="govuk-heading-l">What each agent did{live ? <> <Tag colour="turquoise">Live</Tag></> : null}</h2>
      <AgentSummary agents={bundle.trace.agents} shown={shown} complete={!live && cursor >= n} />
      <details className="govuk-details" open={stepsOpen} onToggle={(e) => setStepsOpen((e.currentTarget as HTMLDetailsElement).open)}>
        <summary className="govuk-details__summary">
          <span className="govuk-details__summary-text">Show every step ({n})</span>
        </summary>
        <div className="govuk-details__text">
          <div className="app-player" role="group" aria-label="Replay controls">
            <button type="button" className="govuk-button govuk-button--secondary" onClick={() => {
              if (!playing && cursor >= n) setCursor(0);
              setPlaying(!playing);
            }} title="Play or pause (space)">
              {playing ? "Pause" : cursor >= n ? "Replay" : "Play"}
            </button>
            <button type="button" className="app-link-button" onClick={() => { setPlaying(false); setCursor(Math.max(0, cursor - 1)); }} title="Step back (left arrow)">Previous step</button>
            <button type="button" className="app-link-button" onClick={() => { setPlaying(false); setCursor(Math.min(n, cursor + 1)); }} title="Step forward (right arrow)">Next step</button>
            <input type="range" min={0} max={n} value={cursor} className="app-player__range"
              onChange={(e) => { setPlaying(false); setCursor(Number(e.target.value)); }}
              aria-label="Replay position" />
            <span className="govuk-body-s govuk-!-margin-bottom-0">Step {cursor} of {n}</span>
            <label className="govuk-visually-hidden" htmlFor="replay-speed">Replay speed</label>
            <select id="replay-speed" className="govuk-select" value={speed} onChange={(e) => setSpeed(Number(e.target.value))}>
              {speeds.map((v) => <option key={v} value={v}>{v}× speed</option>)}
            </select>
          </div>
          <div className="govuk-checkboxes govuk-checkboxes--small govuk-!-margin-bottom-4">
            <div className="govuk-checkboxes__item">
              <input className="govuk-checkboxes__input" id="denied-only" type="checkbox" checked={deniedOnly} onChange={(e) => setDeniedOnly(e.target.checked)} />
              <label className="govuk-label govuk-checkboxes__label" htmlFor="denied-only">Show denied calls only</label>
            </div>
          </div>
          {auditOnly ? <p className="govuk-body-s app-secondary">Tool calls come from the audit log (this run predates per-call spans).</p> : null}
          <div className="moj-timeline app-log" ref={listRef}>
            {rows.length === 0 ? (
              <p className="govuk-body app-secondary">{cursor === 0
                ? (live ? "Waiting for the first agent." : "Select Play to replay the investigation step by step.")
                : "No denied calls."}</p>
            ) : null}
            {rows.map((e) => (
              <EventRow key={e.idx} e={e} current={e.idx === cursor - 1}
                onClick={() => { setPlaying(false); setCursor(e.idx + 1); }} onSelectTx={onSelectTx} />
            ))}
          </div>
        </div>
      </details>
    </>
  );
}
