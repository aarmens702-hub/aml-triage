import { useEffect, useMemo, useRef, useState } from "react";
import type { Core, ElementDefinition, StylesheetJson } from "cytoscape";
import type { Bundle, CitationCheck, Tx } from "../bundle";
import { compactMoney, money, pretty, shortAcct, txAmount, txReceived } from "../format";

export type Selection =
  | { type: "tx"; id: number }
  | { type: "account"; id: string }
  | { type: "link"; id: string }
  | null;

interface Props {
  bundle: Bundle;
  visibleTx: Set<number>;
  freshTx: Set<number>;
  /** replay cursor: links first seen at an event before it are shown */
  cursor: number;
  selection: Selection;
  /** bumps when a selection comes from outside the graph, so the view pans to it */
  focusKey: number;
  onSelect: (s: Selection, fromGraph: boolean) => void;
  themeKey: string;
  onJumpToEvent: (idx: number) => void;
}

const edgeId = (txId: number) => `tx-${txId}`;
const SMALL_GRAPH = 14; // up to this many accounts: left-to-right flow (breadthfirst)

function cssVar(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";
}

function buildStyle(): StylesheetJson {
  const v = {
    fg: cssVar("--fg"), muted: cssVar("--muted"), panel: cssVar("--panel"),
    node: cssVar("--node-case"), nodeOut: cssVar("--panel"), border: cssVar("--border-strong"),
    edge: cssVar("--edge"), cite: cssVar("--accent"), alert: cssVar("--alert"),
    sel: cssVar("--focus"), fresh: cssVar("--accent"),
  };
  const mono = "ui-monospace, SFMono-Regular, Menlo, monospace";
  return [
    {
      selector: "node",
      style: {
        "background-color": v.node, "border-color": v.border, "border-width": 1.5,
        width: "data(size)", height: "data(size)", label: "data(label)", "font-size": 11, color: v.fg,
        "font-family": mono,
        "text-valign": "bottom", "text-margin-y": 4, "text-background-color": v.panel,
        "text-background-opacity": 0.85, "text-background-padding": "2px",
        // minor accounts are labelled only when zoomed in; tap any node for details
        "min-zoomed-font-size": 10,
      },
    },
    // alert parties and hubs keep a readable label at any zoom
    { selector: "node.key", style: { "font-size": 14, "font-weight": "bold", "min-zoomed-font-size": 0 } },
    // radial layout: labels sit on the outer side of the fan, so stacked nodes do not collide
    { selector: "node.lbl-left", style: { "text-halign": "left", "text-valign": "center", "text-margin-x": -5, "text-margin-y": 0 } },
    { selector: "node.lbl-right", style: { "text-halign": "right", "text-valign": "center", "text-margin-x": 5, "text-margin-y": 0 } },
    { selector: "node.outside", style: { "background-color": v.nodeOut, "border-style": "dashed" } },
    { selector: "node.alert-party", style: { "border-color": v.alert, "border-width": 3.5 } },
    {
      selector: "edge",
      style: {
        width: 1.5, "line-color": v.edge, "target-arrow-color": v.edge,
        "target-arrow-shape": "triangle", "arrow-scale": 0.8, "curve-style": "bezier",
        "control-point-step-size": 14, "loop-sweep": "-50deg",
        "font-size": 10, color: v.muted, "text-rotation": "autorotate",
        "text-background-color": v.panel, "text-background-opacity": 0.85,
        "text-background-padding": "1px", "min-zoomed-font-size": 9,
      },
    },
    { selector: "edge.cited", style: { width: 2.5, "line-color": v.cite, "target-arrow-color": v.cite, color: v.fg } },
    {
      selector: "edge.alert",
      style: {
        width: 4, "line-color": v.alert, "target-arrow-color": v.alert, color: v.fg,
        label: "data(label)", "font-size": 13, "font-weight": "bold", "min-zoomed-font-size": 0, "z-index": 10,
      },
    },
    {
      selector: "edge.cp",
      style: {
        width: 1.2, "line-style": "dashed", "line-dash-pattern": [5, 4], "line-color": v.border,
        "target-arrow-shape": "none", "curve-style": "straight", opacity: 0.8,
      },
    },
    { selector: "edge.fresh", style: { "overlay-color": v.fresh, "overlay-opacity": 0.25, "overlay-padding": 5 } },
    { selector: ".hidden", style: { display: "none" } },
    { selector: "node.sel", style: { "border-color": v.sel, "border-width": 4 } },
    {
      selector: "edge.sel",
      style: {
        label: "data(label)", "min-zoomed-font-size": 0, color: v.fg,
        "overlay-color": v.sel, "overlay-opacity": 0.3, "overlay-padding": 6,
      },
    },
  ];
}

interface Layout {
  positions: Map<string, { x: number; y: number }>;
  roots: string[];
  /** which side of the node its label goes on */
  side: Map<string, "left" | "right">;
}

/** Deterministic radial layout around the alert: the payer on the left, the payee on the right,
 *  each with its counterparties fanned out on its own side, and further hops on outer rings
 *  (sector width weighted by subtree size). Accounts not reachable from the alert go below. */
function radialLayout(nodes: string[], pairs: [string, string][], alertFrom: string | null,
  alertTo: string | null): Layout {
  const adj = new Map<string, string[]>(nodes.map((n) => [n, []]));
  for (const [a, b] of pairs) {
    if (a === b) continue;
    const la = adj.get(a);
    const lb = adj.get(b);
    if (la && !la.includes(b)) la.push(b);
    if (lb && !lb.includes(a)) lb.push(a);
  }
  for (const l of adj.values()) l.sort((x, y) => (adj.get(y)?.length ?? 0) - (adj.get(x)?.length ?? 0) || x.localeCompare(y));
  const roots = [alertFrom, alertTo].filter((r, i, a): r is string => !!r && adj.has(r) && a.indexOf(r) === i);
  if (roots.length === 0 && nodes.length) {
    roots.push([...nodes].sort((x, y) => (adj.get(y)?.length ?? 0) - (adj.get(x)?.length ?? 0))[0] as string);
  }
  // BFS tree from the roots (alternating, so shared counterparties split between the two)
  const parent = new Map<string, string | null>();
  const children = new Map<string, string[]>();
  const queue: string[] = [];
  for (const r of roots) { parent.set(r, null); children.set(r, []); queue.push(r); }
  while (queue.length) {
    const cur = queue.shift() as string;
    for (const nb of adj.get(cur) ?? []) {
      if (parent.has(nb)) continue;
      parent.set(nb, cur);
      children.set(nb, []);
      children.get(cur)?.push(nb);
      queue.push(nb);
    }
  }
  const weight = new Map<string, number>();
  const w = (n: string): number => {
    const k = children.get(n) ?? [];
    const v = k.length ? k.reduce((s, c) => s + w(c), 0) : 1;
    weight.set(n, v);
    return v;
  };
  roots.forEach(w);

  const positions = new Map<string, { x: number; y: number }>();
  const side = new Map<string, "left" | "right">();
  const gap = roots.length > 1 ? 90 : 0;
  const spacing = 38; // px of arc per leaf on the first ring
  roots.forEach((r, i) => {
    const cx = roots.length > 1 ? (i === 0 ? -gap : gap) : 0;
    positions.set(r, { x: cx, y: 0 });
    // payer fans left, payee fans right, each over an angle that grows with its share of the
    // accounts (a side with few counterparties leaves room to the other); one root: full circle
    const share = (weight.get(r) ?? 1) / roots.reduce((s2, x) => s2 + (weight.get(x) ?? 1), 0);
    const half = Math.min(0.62, Math.max(0.2, 0.92 * share)) * Math.PI;
    const centre = i === 0 ? Math.PI : 0;
    const [a0, a1] = roots.length > 1 ? [centre - half, centre + half] : [0, Math.PI * 2];
    const leaves = weight.get(r) ?? 1;
    const ring1 = Math.max(120, (leaves * spacing) / (a1 - a0));
    const place = (n: string, lo: number, hi: number, depth: number) => {
      const kids = children.get(n) ?? [];
      const total = kids.reduce((s, c) => s + (weight.get(c) ?? 1), 0) || 1;
      let at = lo;
      for (const c of kids) {
        const span = ((hi - lo) * (weight.get(c) ?? 1)) / total;
        const th = at + span / 2;
        const rad = ring1 + (depth - 1) * 110;
        positions.set(c, { x: cx + rad * Math.cos(th), y: rad * Math.sin(th) });
        if (Math.abs(Math.cos(th)) > 0.25) side.set(c, Math.cos(th) < 0 ? "left" : "right");
        place(c, at, at + span, depth + 1);
        at += span;
      }
    };
    place(r, a0, a1, 1);
  });
  // anything not connected to the alert: a row underneath
  const rest = nodes.filter((n) => !positions.has(n));
  const maxY = Math.max(0, ...[...positions.values()].map((p) => p.y));
  rest.forEach((n, i) => positions.set(n, { x: (i - (rest.length - 1) / 2) * 60, y: maxY + 90 }));
  return { positions, roots, side };
}

export function MoneyGraph(p: Props) {
  const { bundle, visibleTx, freshTx, cursor, selection, focusKey, themeKey } = p;
  const box = useRef<HTMLDivElement>(null);
  const cyRef = useRef<Core | null>(null);
  const onSelectRef = useRef(p.onSelect);
  onSelectRef.current = p.onSelect;
  const [ready, setReady] = useState(0);
  const [error, setError] = useState<string | null>(null);

  const txById = useMemo(
    () => new Map(bundle.graph.transactions.map((t) => [t.tx_id, t])),
    [bundle],
  );
  const drawable = useMemo(
    () => bundle.graph.transactions.filter((t) => t.from && t.to),
    [bundle],
  );
  const links = bundle.graph.links;

  // (Re)build the graph when the bundle changes. Cytoscape is loaded lazily (own chunk).
  useEffect(() => {
    let cancelled = false;
    let cy: Core | null = null;
    const accountInfo = new Map(bundle.graph.accounts.map((a) => [a.id, a]));
    const pairs: [string, string][] = [
      ...drawable.map((t) => [t.from, t.to] as [string, string]),
      ...links.map((l) => [l.from, l.to] as [string, string]),
    ];
    // Only accounts something touches are drawn (a real case set has ~100 accounts, most of
    // which no agent looked at); the alert's two parties always are.
    const ids = new Set<string>(pairs.flat());
    for (const a of bundle.graph.accounts) if (a.alert_party) ids.add(a.id);
    const nbrs = new Map<string, Set<string>>();
    for (const [a, b] of pairs) {
      if (a === b) continue;
      (nbrs.get(a) ?? nbrs.set(a, new Set()).get(a))?.add(b);
      (nbrs.get(b) ?? nbrs.set(b, new Set()).get(b))?.add(a);
    }
    const nodes = [...ids].sort();
    const big = nodes.length > SMALL_GRAPH;
    const { alert } = bundle.case;
    const layout = big ? radialLayout(nodes, pairs, alert.from_account, alert.to_account) : null;

    const elements: ElementDefinition[] = [];
    const inDeg = new Map<string, number>(nodes.map((n) => [n, 0]));
    for (const id of nodes) {
      const a = accountInfo.get(id);
      const deg = nbrs.get(id)?.size ?? 0;
      const key = !!a?.alert_party || (big ? deg >= 5 : true);
      elements.push({
        group: "nodes",
        data: { id, label: shortAcct(id), size: Math.min(44, 22 + deg * 1.5) },
        position: layout?.positions.get(id),
        classes: [
          a?.in_case ? "" : "outside", a?.alert_party ? "alert-party" : "", key ? "key" : "",
          layout?.side.has(id) ? `lbl-${layout.side.get(id)}` : "",
        ].join(" "),
      });
    }
    for (const t of drawable) {
      if (t.from !== t.to) inDeg.set(t.to as string, (inDeg.get(t.to as string) ?? 0) + 1);
      elements.push({
        group: "edges",
        data: {
          id: edgeId(t.tx_id), source: t.from as string, target: t.to as string,
          label: compactMoney(t.amount_paid, t.payment_currency), txId: t.tx_id,
        },
        classes: [t.cited ? "cited" : "", t.is_alert ? "alert" : ""].join(" "),
      });
    }
    for (const l of links) {
      elements.push({
        group: "edges",
        data: { id: l.id, source: l.from, target: l.to, label: "counterparty", linkId: l.id },
        classes: "cp",
      });
    }
    const roots = [...inDeg].filter(([, d]) => d === 0).map(([id]) => id);

    import("cytoscape")
      .then(({ default: cytoscape }) => {
        if (cancelled || !box.current) return;
        cy = cytoscape({
          container: box.current,
          elements,
          style: buildStyle(),
          layout: big
            ? { name: "preset", fit: true, padding: 24 }
            : {
              name: "breadthfirst", directed: true, roots: roots.length ? roots : undefined,
              spacingFactor: 1.05, padding: 18, avoidOverlap: true,
            },
          minZoom: 0.2, maxZoom: 3, wheelSensitivity: 0.3,
        });
        if (cy.zoom() > 1.6) { // a few nodes: do not blow them up
          cy.zoom(1.6);
          cy.center();
        }
        cy.on("tap", "node", (e) => onSelectRef.current({ type: "account", id: e.target.id() }, true));
        cy.on("tap", "edge", (e) => {
          const linkId = e.target.data("linkId") as string | undefined;
          onSelectRef.current(
            linkId ? { type: "link", id: linkId } : { type: "tx", id: Number(e.target.data("txId")) },
            true,
          );
        });
        cy.on("tap", (e) => {
          if (e.target === cy) onSelectRef.current(null, true);
        });
        cyRef.current = cy;
        setReady((n) => n + 1);
      })
      .catch((err: unknown) => setError(String(err)));
    return () => {
      cancelled = true;
      cy?.destroy();
      cyRef.current = null;
    };
  }, [bundle, drawable, links]);

  useEffect(() => {
    cyRef.current?.style(buildStyle());
  }, [themeKey, ready]);

  // Replay: show only what the agents had retrieved by the cursor.
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    const alwaysShown = new Set(bundle.graph.accounts.filter((a) => a.alert_party).map((a) => a.id));
    cy.batch(() => {
      const shownNodes = new Set<string>();
      const joined = new Set<string>(); // account pairs a visible transaction already connects
      cy.edges().forEach((e) => {
        if (e.hasClass("cp")) return;
        const id = Number(e.data("txId"));
        const show = visibleTx.has(id);
        e.toggleClass("hidden", !show);
        e.toggleClass("fresh", freshTx.has(id));
        if (show) {
          const s = e.data("source") as string;
          const t = e.data("target") as string;
          shownNodes.add(s);
          shownNodes.add(t);
          joined.add(`${s}|${t}`);
          joined.add(`${t}|${s}`);
        }
      });
      const linkSeen = new Map(links.map((l) => [l.id, l.first_seen_event]));
      cy.edges(".cp").forEach((e) => {
        const seen = linkSeen.get(e.id());
        const s = e.data("source") as string;
        const t = e.data("target") as string;
        const show = (seen == null || seen < cursor) && !joined.has(`${s}|${t}`);
        e.toggleClass("hidden", !show);
        e.toggleClass("fresh", seen != null && seen === cursor - 1);
        if (show) {
          shownNodes.add(s);
          shownNodes.add(t);
        }
      });
      cy.nodes().forEach((n) => {
        n.toggleClass("hidden", !(alwaysShown.has(n.id()) || shownNodes.has(n.id())));
      });
    });
  }, [visibleTx, freshTx, cursor, links, ready, bundle]);

  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    cy.elements().removeClass("sel");
    if (!selection) return;
    const el = selection.type === "tx" ? cy.getElementById(edgeId(selection.id)) : cy.getElementById(selection.id);
    if (el.nonempty()) el.addClass("sel");
  }, [selection, ready]);

  // Pan to the selection when it came from outside the graph (report citation, trace row).
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy || !selection || focusKey === 0) return;
    const el = selection.type === "tx" ? cy.getElementById(edgeId(selection.id)) : cy.getElementById(selection.id);
    if (el.empty()) return;
    const eles = selection.type === "account" ? el.closedNeighborhood() : el.union(el.connectedNodes());
    cy.animate({ fit: { eles, padding: 60 } }, { duration: 350 });
  }, [focusKey, ready]); // selection is read, not watched: taps inside the graph do not pan

  const nHidden = bundle.graph.transactions.length - drawable.length;
  const nShown = drawable.filter((t) => visibleTx.has(t.tx_id)).length;
  const nLinks = links.filter((l) => l.first_seen_event == null || l.first_seen_event < cursor).length;
  const fit = () => {
    const cy = cyRef.current;
    if (!cy) return;
    const shown = cy.elements().not(".hidden");
    cy.animate({ fit: { eles: shown.nonempty() ? shown : cy.elements(), padding: 24 } }, { duration: 250 });
  };

  return (
    <section className="panel graph-panel" aria-labelledby="graph-h">
      <div className="panel-head">
        <h2 id="graph-h">Money flow</h2>
        <span className="muted small">
          {nShown} of {drawable.length} retrieved transactions
          {links.length ? ` · ${nLinks} counterparty links` : ""}
          {nHidden ? ` · ${nHidden} without fields` : ""}
        </span>
        <button className="btn ghost small push" onClick={fit} title="Zoom to what is shown">
          Fit
        </button>
      </div>
      <div className="graph-wrap">
        <div ref={box} className="graph" role="img"
          aria-label="Graph of case accounts and the transactions agents retrieved" />
        {error ? <div className="graph-error">Graph failed to load: {error}</div> : null}
      </div>
      <Legend hasLinks={links.length > 0} />
      <Details bundle={bundle} selection={selection} txById={txById} visibleTx={visibleTx}
        onSelect={(s) => p.onSelect(s, false)} onJumpToEvent={p.onJumpToEvent} />
    </section>
  );
}

function Legend({ hasLinks }: { hasLinks: boolean }) {
  return (
    <div className="legend small">
      <span><i className="sw sw-alert" /> alert transaction</span>
      <span><i className="sw sw-cite" /> cited in the report</span>
      <span><i className="sw sw-edge" /> retrieved by an agent</span>
      {hasLinks ? <span><i className="sw sw-cp" /> counterparty (no tx pulled)</span> : null}
      <span><i className="sw-node alert" /> alert party</span>
      <span><i className="sw-node" /> case account</span>
      <span><i className="sw-node out" /> outside case</span>
    </div>
  );
}

function checkFor(bundle: Bundle, txId: number): CitationCheck | undefined {
  return bundle.report.checks.find((c) => c.tx_id === txId);
}

function Details({ bundle, selection, txById, visibleTx, onSelect, onJumpToEvent }: {
  bundle: Bundle;
  selection: Selection;
  txById: Map<number, Tx>;
  visibleTx: Set<number>;
  onSelect: (s: Selection) => void;
  onJumpToEvent: (idx: number) => void;
}) {
  if (!selection) {
    return <div className="details muted small">Click an account or a transaction for details.</div>;
  }
  if (selection.type === "link") {
    const l = bundle.graph.links.find((x) => x.id === selection.id);
    if (!l) return <div className="details muted small">Link not in this bundle.</div>;
    return (
      <div className="details">
        <div className="details-title">
          <span>Counterparty link</span><span className="chip">no transactions pulled</span>
        </div>
        <p className="small" style={{ margin: "6px 0 0" }}>
          <code>counterparties(</code>
          <button className="linkish mono" onClick={() => onSelect({ type: "account", id: l.from })}>{l.from}</button>
          <code>)</code> listed{" "}
          <button className="linkish mono" onClick={() => onSelect({ type: "account", id: l.to })}>{l.to}</button>
          {l.retrieved_by.length ? <> · {l.retrieved_by.map(pretty).join(", ")}</> : null}
          {l.first_seen_event != null ? (
            <> · <button className="linkish" onClick={() => onJumpToEvent(l.first_seen_event as number)}>
              step {l.first_seen_event + 1}
            </button></>
          ) : null}
        </p>
      </div>
    );
  }
  if (selection.type === "tx") {
    const t = txById.get(selection.id);
    if (!t) return <div className="details muted small">tx {selection.id} is not in this bundle.</div>;
    const chk = checkFor(bundle, t.tx_id);
    const recv = txReceived(t);
    return (
      <div className="details">
        <div className="details-title">
          <span className="mono">tx {t.tx_id}</span>
          {t.is_alert ? <span className="chip chip-alert">alert</span> : null}
          {t.cited ? <span className="chip chip-cite">cited</span> : null}
          {chk && chk.status !== "unchecked" ? (
            <span className={`chip ${chk.status === "pass" ? "chip-ok" : "chip-bad"}`}>
              verifier {chk.status}
            </span>
          ) : null}
        </div>
        <dl className="kv">
          <dt>From → to</dt>
          <dd className="mono">
            <button className="linkish" onClick={() => t.from && onSelect({ type: "account", id: t.from })}>{t.from ?? "?"}</button>
            {" → "}
            <button className="linkish" onClick={() => t.to && onSelect({ type: "account", id: t.to })}>{t.to ?? "?"}</button>
          </dd>
          <dt>Amount</dt>
          <dd>{txAmount(t)}{recv ? <span className="muted"> (received {recv})</span> : null}</dd>
          <dt>When</dt><dd>{t.timestamp ?? "?"}</dd>
          <dt>Format</dt><dd>{t.payment_format ?? "?"}</dd>
          <dt>Retrieved by</dt>
          <dd>
            {t.retrieved_by.length ? t.retrieved_by.map(pretty).join(", ") : <span className="muted">not retrieved (alert only)</span>}
            {t.first_seen_event != null ? (
              <> · <button className="linkish" onClick={() => onJumpToEvent(t.first_seen_event as number)}>
                step {t.first_seen_event + 1}
              </button></>
            ) : null}
            {!visibleTx.has(t.tx_id) ? <span className="muted"> · not yet at this replay step</span> : null}
          </dd>
          {chk?.mismatches.length ? (
            <>
              <dt>Mismatch</dt>
              <dd className="bad">
                {chk.mismatches.map((m, i) => (
                  <div key={i}>{m.field}: cited {m.cited ?? "?"}, record {m.record ?? "?"}</div>
                ))}
              </dd>
            </>
          ) : null}
        </dl>
      </div>
    );
  }
  const acct = bundle.graph.accounts.find((a) => a.id === selection.id);
  const txs = bundle.graph.transactions.filter((t) => t.from === selection.id || t.to === selection.id);
  return (
    <div className="details">
      <div className="details-title">
        <span className="mono">{selection.id}</span>
        <span className={`chip ${acct?.in_case ? "chip-cite" : ""}`}>{acct?.in_case ? "in case" : "outside case"}</span>
        {acct?.alert_party ? <span className="chip chip-alert">alert party</span> : null}
      </div>
      <ul className="tx-list">
        {txs.map((t) => {
          const out = t.from === selection.id;
          return (
            <li key={t.tx_id}>
              <button className="linkish mono" onClick={() => onSelect({ type: "tx", id: t.tx_id })}>tx {t.tx_id}</button>{" "}
              <span className="muted">{out ? "out to" : "in from"}</span>{" "}
              <span className="mono">{shortAcct(out ? t.to : t.from)}</span>{" "}
              {money(t.amount_paid, t.payment_currency)}
              {!visibleTx.has(t.tx_id) ? <span className="muted"> (later)</span> : null}
            </li>
          );
        })}
        {txs.length === 0 ? <li className="muted">No retrieved transactions.</li> : null}
      </ul>
    </div>
  );
}
