import { useEffect, useMemo, useRef, useState } from "react";
import type { Core, ElementDefinition, StylesheetJson } from "cytoscape";
import type { Bundle, CitationCheck, Tx } from "../bundle";
import { compactMoney, money, pretty, shortAcct, txAmount, txReceived } from "../format";

export type Selection = { type: "tx"; id: number } | { type: "account"; id: string } | null;

interface Props {
  bundle: Bundle;
  visibleTx: Set<number>;
  freshTx: Set<number>;
  selection: Selection;
  /** bumps when a selection comes from outside the graph, so the view pans to it */
  focusKey: number;
  onSelect: (s: Selection, fromGraph: boolean) => void;
  themeKey: string;
  onJumpToEvent: (idx: number) => void;
}

const edgeId = (txId: number) => `tx-${txId}`;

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
  return [
    {
      selector: "node",
      style: {
        "background-color": v.node, "border-color": v.border, "border-width": 1.5,
        width: 26, height: 26, label: "data(label)", "font-size": 10, color: v.fg,
        "font-family": "ui-monospace, SFMono-Regular, Menlo, monospace",
        "text-valign": "bottom", "text-margin-y": 4, "text-background-color": v.panel,
        "text-background-opacity": 0.85, "text-background-padding": "2px",
        "min-zoomed-font-size": 7, // hide labels when zoomed far out (phones); tap for details
      },
    },
    { selector: "node.outside", style: { "background-color": v.nodeOut, "border-style": "dashed" } },
    { selector: "node.alert-party", style: { "border-color": v.alert, "border-width": 3 } },
    {
      selector: "edge",
      style: {
        width: 1.5, "line-color": v.edge, "target-arrow-color": v.edge,
        "target-arrow-shape": "triangle", "arrow-scale": 0.9, "curve-style": "bezier",
        label: "data(label)", "font-size": 9, color: v.muted, "text-rotation": "autorotate",
        "text-background-color": v.panel, "text-background-opacity": 0.85,
        "text-background-padding": "1px", "min-zoomed-font-size": 7,
      },
    },
    { selector: "edge.cited", style: { width: 3, "line-color": v.cite, "target-arrow-color": v.cite, color: v.fg } },
    { selector: "edge.alert", style: { width: 3.5, "line-color": v.alert, "target-arrow-color": v.alert, color: v.fg } },
    { selector: "edge.fresh", style: { "overlay-color": v.fresh, "overlay-opacity": 0.22, "overlay-padding": 5 } },
    { selector: ".hidden", style: { display: "none" } },
    { selector: "node.sel", style: { "border-color": v.sel, "border-width": 4 } },
    { selector: "edge.sel", style: { "overlay-color": v.sel, "overlay-opacity": 0.3, "overlay-padding": 6 } },
  ];
}

export function MoneyGraph(p: Props) {
  const { bundle, visibleTx, freshTx, selection, focusKey, themeKey } = p;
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

  // (Re)build the graph when the bundle changes. Cytoscape is loaded lazily (own chunk).
  useEffect(() => {
    let cancelled = false;
    let cy: Core | null = null;
    const elements: ElementDefinition[] = [];
    const inDeg = new Map<string, number>();
    for (const a of bundle.graph.accounts) {
      inDeg.set(a.id, 0);
      elements.push({
        group: "nodes",
        data: { id: a.id, label: shortAcct(a.id) },
        classes: [a.in_case ? "" : "outside", a.alert_party ? "alert-party" : ""].join(" "),
      });
    }
    for (const t of drawable) {
      for (const id of [t.from, t.to] as string[]) {
        if (!inDeg.has(id)) {
          inDeg.set(id, 0);
          elements.push({ group: "nodes", data: { id, label: shortAcct(id) }, classes: "outside" });
        }
      }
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
    const roots = [...inDeg].filter(([, d]) => d === 0).map(([id]) => id);

    import("cytoscape")
      .then(({ default: cytoscape }) => {
        if (cancelled || !box.current) return;
        cy = cytoscape({
          container: box.current,
          elements,
          style: buildStyle(),
          layout: {
            name: "breadthfirst", directed: true, roots: roots.length ? roots : undefined,
            spacingFactor: 1.05, padding: 18, avoidOverlap: true,
          },
          minZoom: 0.3, maxZoom: 3,
        });
        cy.on("tap", "node", (e) => onSelectRef.current({ type: "account", id: e.target.id() }, true));
        cy.on("tap", "edge", (e) =>
          onSelectRef.current({ type: "tx", id: Number(e.target.data("txId")) }, true));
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
  }, [bundle, drawable]);

  useEffect(() => {
    cyRef.current?.style(buildStyle());
  }, [themeKey, ready]);

  // Replay: show only what the agents had retrieved by the cursor.
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    const inCase = new Set(bundle.graph.accounts.filter((a) => a.in_case).map((a) => a.id));
    cy.batch(() => {
      const shownNodes = new Set<string>();
      cy.edges().forEach((e) => {
        const id = Number(e.data("txId"));
        const show = visibleTx.has(id);
        e.toggleClass("hidden", !show);
        e.toggleClass("fresh", freshTx.has(id));
        if (show) {
          shownNodes.add(e.data("source"));
          shownNodes.add(e.data("target"));
        }
      });
      cy.nodes().forEach((n) => {
        n.toggleClass("hidden", !(inCase.has(n.id()) || shownNodes.has(n.id())));
      });
    });
  }, [visibleTx, freshTx, ready, bundle]);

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
    const eles = selection.type === "tx" ? el.union(el.connectedNodes()) : el.closedNeighborhood();
    cy.animate({ fit: { eles, padding: 60 } }, { duration: 350 });
  }, [focusKey, ready]); // selection is read, not watched: taps inside the graph do not pan

  const nHidden = bundle.graph.transactions.length - drawable.length;
  const nShown = drawable.filter((t) => visibleTx.has(t.tx_id)).length;

  return (
    <section className="panel graph-panel" aria-labelledby="graph-h">
      <div className="panel-head">
        <h2 id="graph-h">Money flow</h2>
        <span className="muted small">
          {nShown} of {drawable.length} retrieved transactions
          {nHidden ? ` · ${nHidden} without fields` : ""}
        </span>
        <button className="btn ghost small push" onClick={() => cyRef.current?.fit(undefined, 18)}>
          Fit
        </button>
      </div>
      <div className="graph-wrap">
        <div ref={box} className="graph" role="img"
          aria-label="Graph of case accounts and the transactions agents retrieved" />
        {error ? <div className="graph-error">Graph failed to load: {error}</div> : null}
      </div>
      <Legend />
      <Details bundle={bundle} selection={selection} txById={txById} visibleTx={visibleTx}
        onSelect={(s) => p.onSelect(s, false)} onJumpToEvent={p.onJumpToEvent} />
    </section>
  );
}

function Legend() {
  return (
    <div className="legend small">
      <span><i className="sw sw-alert" /> alert tx</span>
      <span><i className="sw sw-cite" /> cited in report</span>
      <span><i className="sw sw-edge" /> retrieved</span>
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
