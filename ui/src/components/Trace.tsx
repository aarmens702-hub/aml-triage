import { useEffect, useMemo, useRef, useState } from "react";
import type { Agent, Bundle, DelegationEvent, Token, ToolCallEvent, TraceEvent } from "../bundle";
import { pretty, secs, shortAcct } from "../format";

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

function Chain({ chain }: { chain: string[] }) {
  return (
    <span className="chain" title={`token chain: ${chain.join(" → ")}`}>
      {chain.map((c, i) => (
        <span key={i} className={i === chain.length - 1 ? "hop last" : "hop"}>
          {i > 0 ? <span className="arrow" aria-hidden>→</span> : null}
          {pretty(c)}
        </span>
      ))}
    </span>
  );
}

function tokenSummary(t: Token): string {
  const parts = [`${t.tools.length} tool${t.tools.length === 1 ? "" : "s"}`];
  if (t.read_only != null) parts.push(t.read_only ? "read-only" : "can write drafts");
  if (t.n_accounts != null) parts.push(`${t.n_accounts} accounts`);
  if (t.hop_signed != null) parts.push(t.hop_signed ? "signed hop ✓" : "unsigned hop");
  if (t.expires_at) parts.push(`expires ${t.expires_at.slice(11, 16)}Z`);
  return parts.join(" · ");
}

function argText(args: Record<string, string | number | null>): string {
  return Object.entries(args)
    .filter(([, v]) => v != null) // unset optional arguments add nothing
    .map(([k, v]) => `${k}=${typeof v === "string" && v.includes(":") ? shortAcct(v) : v}`)
    .join(", ");
}

function ToolRow({ e, onSelectTx }: { e: ToolCallEvent; onSelectTx: (id: number) => void }) {
  const denied = e.decision === "deny";
  return (
    <>
      <div className="ev-main">
        <Chain chain={e.chain} />
        <code className="tool">
          {e.tool}({argText(e.args)})
        </code>
        <span className={`chip ${denied ? "chip-deny" : "chip-ok"}`}>{denied ? "DENIED" : "allow"}</span>
        {!denied && e.is_error ? (
          <span className="chip chip-warn" title="The gateway allowed the call; the tool returned an error">
            tool error
          </span>
        ) : null}
        {e.audit_seq != null ? <span className="muted small mono">audit #{e.audit_seq}</span> : null}
        {e.audit_match === "mismatch" ? <span className="chip chip-bad">span ≠ audit</span> : null}
      </div>
      {denied && e.denial ? (
        <div className="denial">
          {e.denial.map((d) => (
            <div key={d.rule}>
              <strong className="mono">{d.rule}: denied</strong> · {d.reason}
            </div>
          ))}
        </div>
      ) : null}
      {!denied && (e.returned_tx_ids.length > 0 || e.returned_accounts.length > 0) ? (
        <div className="returned small">
          returned{" "}
          {e.returned_tx_ids.slice(0, 8).map((id) => (
            <button key={id} className="linkish mono" onClick={(ev) => { ev.stopPropagation(); onSelectTx(id); }}>
              {id}
            </button>
          ))}
          {e.returned_tx_ids.length > 8 ? <span className="muted"> +{e.returned_tx_ids.length - 8}</span> : null}
          {e.returned_accounts.length ? (
            <span className="muted"> · {e.returned_accounts.length} accounts</span>
          ) : null}
          {e.truncated ? <span className="muted"> · truncated</span> : null}
        </div>
      ) : null}
    </>
  );
}

function DelegationRow({ e }: { e: DelegationEvent }) {
  return (
    <div className="ev-main">
      {e.kind === "agent_start" ? (
        <span><strong>{pretty(e.target)}</strong> starts the case</span>
      ) : (
        <span>
          <strong>{pretty(e.agent_id)}</strong> delegates to <strong>{pretty(e.target)}</strong>
        </span>
      )}
      <span className="muted small" title={e.token.tools.join(", ")}>{tokenSummary(e.token)}</span>
    </div>
  );
}

function EventRow({ e, current, onClick, onSelectTx }: {
  e: TraceEvent; current: boolean; onClick: () => void; onSelectTx: (id: number) => void;
}) {
  const denied = e.kind === "tool_call" && e.decision === "deny";
  const cls = ["ev", `ev-${e.kind}`, denied ? "ev-denied" : "", current ? "ev-current" : ""].join(" ");
  return (
    <li className={cls} data-cur={current ? "1" : undefined} onClick={onClick}>
      <span className="ev-t mono">{secs(e.t_ms)}</span>
      <div className="ev-body">
        {e.kind === "tool_call" ? <ToolRow e={e} onSelectTx={onSelectTx} /> : null}
        {e.kind === "delegation" || e.kind === "agent_start" ? <DelegationRow e={e} /> : null}
        {e.kind === "agent_end" ? (
          <div className="ev-main muted">
            {pretty(e.agent_id)} finished{e.status === "ERROR" ? " with an error" : ""}
          </div>
        ) : null}
      </div>
    </li>
  );
}

/** `complete`: the whole recorded case is shown (not live), so every agent that started is done
 *  even if its bundle has no end marker (older exports of the orchestrator's one-call hops). */
function AgentTree({ agents, shown, complete }: { agents: Agent[]; shown: TraceEvent[]; complete: boolean }) {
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
    <ul className="agents">
      {agents.map((a) => {
        const seen = states.get(a.agent_id);
        const state = seen === "done" || (complete && seen) ? "done" : seen ?? "waiting";
        const n = denials.get(a.agent_id) ?? 0;
        return (
          <li key={a.agent_id} className={`agent st-${state}`}
            style={{ paddingLeft: `${Math.max(0, a.chain.length - 1) * 14 + 6}px` }}
            title={`${a.chain.join(" → ")}\n${tokenSummary(a.token)}\ntools: ${a.token.tools.join(", ")}`}>
            <span className="dot" aria-hidden />
            <span className="agent-name">{pretty(a.agent_id)}</span>
            <span className="muted small">{state}</span>
            {n ? <span className="chip chip-deny">{n} denied</span> : null}
          </li>
        );
      })}
    </ul>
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
  const nDenied = shown.filter((e) => e.kind === "tool_call" && e.decision === "deny").length;
  const nCalls = shown.filter((e) => e.kind === "tool_call").length;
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
    <section className="panel trace" aria-labelledby="trace-h">
      <div className="panel-head">
        <h2 id="trace-h">Live trace</h2>
        {live ? <span className="chip chip-live">● live</span> : null}
        <span className="muted small">
          {nCalls} tool calls · <span className={nDenied ? "bad" : ""}>{nDenied} denied</span>
        </span>
      </div>

      <div className="controls" role="group" aria-label="Replay controls">
        <button className="btn icon" onClick={() => { setPlaying(false); setCursor(0); }} title="Back to start" aria-label="Back to start">⏮</button>
        <button className="btn icon" onClick={() => { setPlaying(false); setCursor(Math.max(0, cursor - 1)); }} title="Step back (←)" aria-label="Step back">◀</button>
        <button className="btn primary" onClick={() => {
          if (!playing && cursor >= n) setCursor(0);
          setPlaying(!playing);
        }} aria-label={playing ? "Pause" : "Play"} title="Play / pause (space)">
          {playing ? "❚❚ Pause" : cursor >= n ? "▶ Replay" : "▶ Play"}
        </button>
        <button className="btn icon" onClick={() => { setPlaying(false); setCursor(Math.min(n, cursor + 1)); }} title="Step (→)" aria-label="Step forward">▶</button>
        <button className="btn icon" onClick={() => { setPlaying(false); setCursor(n); }} title="Jump to end" aria-label="Jump to end">⏭</button>
        <label className="speed small muted">
          Speed
          <select className="btn" value={speed} onChange={(e) => setSpeed(Number(e.target.value))}
            aria-label="Replay speed">
            {speeds.map((v) => <option key={v} value={v}>{v}×</option>)}
          </select>
        </label>
        <input type="range" min={0} max={n} value={cursor} className="scrub"
          onChange={(e) => { setPlaying(false); setCursor(Number(e.target.value)); }}
          aria-label="Replay position" />
        <span className="mono small step">{cursor}/{n}</span>
      </div>

      <div className="trace-grid">
        <div>
          <h3 className="mini">Agents and token hops</h3>
          <AgentTree agents={bundle.trace.agents} shown={shown} complete={!live && cursor >= n} />
          <label className="small toggle">
            <input type="checkbox" checked={deniedOnly} onChange={(e) => setDeniedOnly(e.target.checked)} />
            Denials only
          </label>
          {auditOnly ? (
            <p className="small muted note">
              This run predates per-call spans, so its tool calls come from the audit log (times are
              the gateway's decision times).
            </p>
          ) : null}
        </div>
        <ol className="events" ref={listRef}>
          {rows.length === 0 ? (
            <li className="muted small empty">{cursor === 0
              ? (live ? "Waiting for the first agent or tool call…" : "Press Play to replay the investigation.")
              : "No denied calls yet."}</li>
          ) : null}
          {rows.map((e) => (
            <EventRow key={e.idx} e={e} current={e.idx === cursor - 1}
              onClick={() => { setPlaying(false); setCursor(e.idx + 1); }} onSelectTx={onSelectTx} />
          ))}
        </ol>
      </div>
    </section>
  );
}
