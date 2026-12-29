import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import type { Agent, Bundle, Token, TraceEvent } from "../bundle";
import { pretty, shortAcct } from "../format";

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
}

function tokenSummary(t: Token): string {
  const parts = [`${t.tools.length} tool${t.tools.length === 1 ? "" : "s"}`];
  if (t.read_only != null) parts.push(t.read_only ? "read-only" : "can write drafts");
  if (t.n_accounts != null) parts.push(`${t.n_accounts} accounts`);
  if (t.hop_signed != null) parts.push(t.hop_signed ? "signed" : "unsigned");
  if (t.expires_at) parts.push(`expires ${t.expires_at.slice(11, 16)}Z`);
  return parts.join(", ");
}

function argText(args: Record<string, string | number | null>): string {
  return Object.entries(args)
    .filter(([, v]) => v != null) // unset optional arguments add nothing
    .map(([k, v]) => `${k}=${typeof v === "string" && v.includes(":") ? shortAcct(v) : v}`)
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
  const denied = e.kind === "tool_call" && e.decision === "deny";
  const cls = ["ev", `ev-${e.kind}`, denied ? "ev-denied" : "", current ? "ev-current" : ""].join(" ");
  let what: ReactNode = null;
  let sub: ReactNode = null;
  if (e.kind === "tool_call") {
    const ids = e.returned_tx_ids;
    what = <><span className="strong">{actor(e)}</span> called <code>{e.tool}({argText(e.args)})</code>
      {denied ? <span className="bad"> (denied)</span> : e.is_error ? <span className="warn"> (tool error)</span> : null}
      {e.audit_match === "mismatch" ? <span className="bad"> (span differs from the audit log)</span> : null}</>;
    if (denied && e.denial) {
      sub = e.denial.map((d) => <div key={d.rule} className="bad">{d.rule}: {d.reason}</div>);
    } else if (ids.length) {
      sub = (
        <>
          Returned {ids.length} payment{ids.length === 1 ? "" : "s"}{e.truncated ? " (truncated)" : ""}:{" "}
          {ids.slice(0, 6).map((id, i) => (
            <span key={id}>{i ? ", " : ""}<button className="linkish" onClick={(ev) => { ev.stopPropagation(); onSelectTx(id); }}>{id}</button></span>
          ))}
          {ids.length > 6 ? ` and ${ids.length - 6} more` : ""}
        </>
      );
    }
  } else if (e.kind === "delegation" || e.kind === "agent_start") {
    what = e.kind === "agent_start"
      ? <><span className="strong">{pretty(e.target)}</span> opened the case</>
      : <><span className="strong">{pretty(e.agent_id)}</span> handed off to <span className="strong">{pretty(e.target)}</span></>;
    sub = <span title={e.token.tools.join(", ")}>Its token: {tokenSummary(e.token)}</span>;
  } else {
    what = <>{pretty(e.agent_id)} finished{e.kind === "agent_end" && e.status === "ERROR" ? " with an error" : ""}</>;
  }
  return (
    <li className={cls} data-cur={current ? "1" : undefined} onClick={onClick}>
      <div className="ev-what">{what}</div>
      <span className="ev-t">{clock(e.t_ms)}</span>
      {sub ? <div className="ev-sub">{sub}</div> : null}
    </li>
  );
}

/** `complete`: the whole recorded case is shown (not live), so every agent that started is done
 *  even if its bundle has no end marker (older exports of the orchestrator's one-call hops). */
function AgentTree({ agents, shown, complete }: { agents: Agent[]; shown: TraceEvent[]; complete: boolean }) {
  const nCallsAll = shown.filter((e) => e.kind === "tool_call").length;
  const nDeniedAll = shown.filter((e) => e.kind === "tool_call" && e.decision === "deny").length;
  // in event order, so an agent that runs again (writer revision, second verify round) is
  // active again until that run ends
  const states = new Map<string, "active" | "done">();
  const denials = new Map<string, number>();
  for (const e of shown) {
    if (e.kind === "delegation" || e.kind === "agent_start") states.set(e.target, "active");
    if (e.kind === "agent_end") states.set(e.agent_id, "done");
    if (e.kind === "tool_call") {
      if (!states.has(e.agent_id)) states.set(e.agent_id, "active");
      if (e.decision === "deny") denials.set(e.agent_id, (denials.get(e.agent_id) ?? 0) + 1);
    }
  }
  return (
    <dl className="kv" style={{ marginBottom: 16 }}>
      <dt>Agents</dt>
      <dd className="agents">
      {agents.map((a) => {
        const seen = states.get(a.agent_id);
        const state = seen === "done" || (complete && seen) ? "done" : seen ?? "waiting";
        const n = denials.get(a.agent_id) ?? 0;
        return (
          <span key={a.agent_id} className={n ? "bad" : state === "active" ? "strong" : state === "waiting" ? "faint" : ""}
            title={`${a.chain.join(" → ")}\n${tokenSummary(a.token)}\ntools: ${a.token.tools.join(", ")}`}>
            {pretty(a.agent_id)}{state === "active" ? " (working)" : ""}{n ? ` (${n} denied)` : ""}
          </span>
        );
      })}
      </dd>
      <dt>Tool calls</dt>
      <dd>{nCallsAll}{nDeniedAll ? <span className="bad">, {nDeniedAll} denied by the policy gateway</span> : ", none denied"}</dd>
    </dl>
  );
}

export function Trace({
  bundle, cursor, setCursor, playing, setPlaying, speed, setSpeed, speeds, onSelectTx, live = false,
}: Props) {
  const events = bundle.trace.events;
  const n = events.length;
  const [deniedOnly, setDeniedOnly] = useState(false);
  const listRef = useRef<HTMLOListElement>(null);
  const shown = useMemo(() => events.slice(0, cursor), [events, cursor]);
  const rows = deniedOnly
    ? shown.filter((e) => e.kind === "tool_call" && e.decision === "deny")
    : shown;
  const auditOnly = events.some((e) => e.kind === "tool_call" && e.audit_match === "audit_only");

  useEffect(() => {
    const list = listRef.current;
    const row = list?.querySelector<HTMLElement>('[data-cur="1"]');
    if (!list || !row) return;
    const top = row.offsetTop;
    const bottom = top + row.offsetHeight;
    if (bottom > list.scrollTop + list.clientHeight) list.scrollTop = bottom - list.clientHeight + 8;
    else if (top < list.scrollTop) list.scrollTop = top - 8;
  }, [cursor, deniedOnly]);

  return (
    <section className="section">
      <div className="section-h">
        <h2>Agent activity</h2>
        {live ? <span className="badge info">Live</span> : null}
        <label className="toggle push">
          <input type="checkbox" checked={deniedOnly} onChange={(e) => setDeniedOnly(e.target.checked)} />
          Denied only
        </label>
      </div>
      <AgentTree agents={bundle.trace.agents} shown={shown} complete={!live && cursor >= n} />
      <div className="player" role="group" aria-label="Replay controls">
        <button className="btn primary" style={{ minWidth: 72 }} onClick={() => {
          if (!playing && cursor >= n) setCursor(0);
          setPlaying(!playing);
        }} aria-label={playing ? "Pause" : "Play"} title="Play / pause (space)">
          {playing ? "Pause" : cursor >= n ? "Replay" : "Play"}
        </button>
        <button className="btn icon" onClick={() => { setPlaying(false); setCursor(Math.max(0, cursor - 1)); }} title="Step back (←)" aria-label="Step back">‹</button>
        <button className="btn icon" onClick={() => { setPlaying(false); setCursor(Math.min(n, cursor + 1)); }} title="Step forward (→)" aria-label="Step forward">›</button>
        <input type="range" min={0} max={n} value={cursor} className="scrub"
          onChange={(e) => { setPlaying(false); setCursor(Number(e.target.value)); }}
          aria-label="Replay position" />
        <span className="step">{cursor} / {n}</span>
        <select className="btn" value={speed} onChange={(e) => setSpeed(Number(e.target.value))} aria-label="Replay speed">
          {speeds.map((v) => <option key={v} value={v}>{v}×</option>)}
        </select>
      </div>
      {auditOnly ? <p className="small faint" style={{ marginTop: 0 }}>Tool calls from the audit log (this run predates per-call spans).</p> : null}
      <ol className="timeline" ref={listRef}>
        {rows.length === 0 ? (
          <li className="empty">{cursor === 0
            ? (live ? "Waiting for the first agent…" : "Press Play to replay the investigation step by step.")
            : "No denied calls."}</li>
        ) : null}
        {rows.map((e) => (
          <EventRow key={e.idx} e={e} current={e.idx === cursor - 1}
            onClick={() => { setPlaying(false); setCursor(e.idx + 1); }} onSelectTx={onSelectTx} />
        ))}
      </ol>
    </section>
  );
}
