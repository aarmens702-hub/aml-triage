import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import type { Core, ElementDefinition, StylesheetJson } from "cytoscape";
import type { Bundle, CitationCheck, Tx } from "../bundle";
import { compactMoney, shortDate, txAmount, txReceived } from "../format";
import { useNameOf } from "../names";

export type Selection =
  | { type: "tx"; id: number }
  | { type: "account"; id: string }
  | { type: "link"; id: string }
  | { type: "pair"; id: string }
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

/** All payments from one account to another, drawn as one edge. */
interface Pair {
  id: string;
  from: string;
  to: string;
  txs: Tx[];
}

const pairId = (from: string, to: string) => `pair:${from}|${to}`;
const COL_GAP = 150; // px between a column's right edge and the next column
const NODE_W = 124;
const ROW_H = 30;
const MAX_ROWS = 16; // a taller column wraps into a second sub-column

function cssVar(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";
}

function buildStyle(): StylesheetJson {
  const v = {
    fg: cssVar("--fg"), muted: cssVar("--muted"), panel: cssVar("--bg"),
    node: cssVar("--node-in"), nodeOut: cssVar("--bg"), border: cssVar("--border-strong"),
    edge: cssVar("--edge"), cite: cssVar("--accent"), alert: cssVar("--alert"),
    sel: cssVar("--focus"), fresh: cssVar("--accent"),
  };
  const font = "arial, sans-serif";
  return [
    {
      selector: "node",
      style: {
        shape: "rectangle", width: NODE_W, height: 22, "background-color": v.node,
        "border-color": v.border, "border-width": 1, label: "data(label)",
        "font-family": font, color: v.fg, "text-valign": "center", "text-halign": "center", "font-size": 11,
        "min-zoomed-font-size": 6,
      },
    },
    { selector: "node.key", style: { "font-weight": "bold" } },
    { selector: "node.outside", style: { "background-color": v.nodeOut, "border-style": "dashed" } },
    { selector: "node.alert-party", style: { "border-color": v.alert, "border-width": 2.5 } },
    {
      selector: "edge",
      style: {
        width: "data(w)", "line-color": v.edge, "target-arrow-color": v.edge,
        "target-arrow-shape": "triangle", "arrow-scale": 0.7, "curve-style": "taxi",
        "taxi-direction": "horizontal", "taxi-turn": "50%", "taxi-turn-min-distance": 8,
        "font-size": 10, "font-family": font, color: v.fg,
        "text-background-color": v.panel, "text-background-opacity": 1, "text-background-padding": "2px",
        "min-zoomed-font-size": 7, "source-endpoint": "outside-to-node", "target-endpoint": "outside-to-node",
      },
    },
    // same column, both directions, or a loop: a curve reads better than a right angle
    { selector: "edge.curve", style: { "curve-style": "bezier", "control-point-step-size": 24 } },
    { selector: "edge.loop", style: { "curve-style": "bezier", "loop-direction": "0deg", "loop-sweep": "-40deg" } },
    { selector: "edge.cited", style: { "line-color": v.cite, "target-arrow-color": v.cite, label: "data(label)" } },
    {
      selector: "edge.alert",
      style: {
        "line-color": v.alert, "target-arrow-color": v.alert, label: "data(label)", "font-weight": "bold",
        "min-zoomed-font-size": 0, "z-index": 10,
      },
    },
    {
      selector: "edge.cp",
      style: {
        width: 1, "line-style": "dashed", "line-dash-pattern": [4, 4], "line-color": v.border,
        "target-arrow-shape": "none", "curve-style": "straight",
      },
    },
    { selector: "edge.fresh", style: { "overlay-color": v.fresh, "overlay-opacity": 0.2, "overlay-padding": 4 } },
    { selector: ".hidden", style: { display: "none" } },
    // selection in the GOV.UK focus style: yellow fill, black outline
    { selector: "node.sel", style: { "background-color": v.sel, "border-color": v.fg, "border-width": 3 } },
    { selector: "edge.sel", style: { label: "data(label)", "line-color": v.fg, "target-arrow-color": v.fg, width: 3, "text-background-color": v.sel, "z-index": 20 } },
    { selector: ".faded", style: { opacity: 0.25 } },
  ];
}

/** Columns that follow the money: the alert's payer in one column, its payee in the next,
 *  whoever pays an account one column to its left, whoever it pays one to its right. Within a
 *  column, accounts sit near the accounts they deal with (one barycentre sweep outward). */
function columnLayout(nodes: string[], pairs: Pair[], alertFrom: string | null, alertTo: string | null) {
  const outs = new Map<string, Set<string>>(nodes.map((n) => [n, new Set()]));
  const ins = new Map<string, Set<string>>(nodes.map((n) => [n, new Set()]));
  for (const p of pairs) {
    if (p.from === p.to) continue;
    outs.get(p.from)?.add(p.to);
    ins.get(p.to)?.add(p.from);
  }
  const deg = (n: string) => (outs.get(n)?.size ?? 0) + (ins.get(n)?.size ?? 0);
  const rank = new Map<string, number>();
  const bfs = (seeds: [string, number][]) => {
    const queue: string[] = [];
    for (const [n, r] of seeds) if (!rank.has(n)) { rank.set(n, r); queue.push(n); }
    while (queue.length) {
      const cur = queue.shift() as string;
      const r = rank.get(cur) as number;
      for (const t of [...(outs.get(cur) ?? [])].sort((a, b) => deg(b) - deg(a))) {
        if (!rank.has(t)) { rank.set(t, r + 1); queue.push(t); }
      }
      for (const f of [...(ins.get(cur) ?? [])].sort((a, b) => deg(b) - deg(a))) {
        if (!rank.has(f)) { rank.set(f, r - 1); queue.push(f); }
      }
    }
  };
  const seeds: [string, number][] = [];
  if (alertFrom && outs.has(alertFrom)) seeds.push([alertFrom, 0]);
  if (alertTo && outs.has(alertTo) && alertTo !== alertFrom) seeds.push([alertTo, 1]);
  if (seeds.length) bfs(seeds);
  // other components: to the right, each from its busiest account
  for (const n of [...nodes].sort((a, b) => deg(b) - deg(a))) {
    if (rank.has(n)) continue;
    const next = rank.size ? Math.max(...rank.values()) + 2 : 0;
    bfs([[n, next]]);
  }

  const cols = new Map<number, string[]>();
  for (const n of nodes) {
    const r = rank.get(n) as number;
    (cols.get(r) ?? cols.set(r, []).get(r))?.push(n);
  }
  const ranks = [...cols.keys()].sort((a, b) => a - b);
  const y = new Map<string, number>();
  const keep = new Set([alertFrom, alertTo]);
  const place = (r: number, ref: number | null) => {
    const col = cols.get(r) ?? [];
    const score = (n: string) => {
      if (ref == null) return -deg(n);
      const nb = [...(r > ref ? ins.get(n) ?? [] : outs.get(n) ?? []), ...(r > ref ? outs.get(n) ?? [] : ins.get(n) ?? [])]
        .filter((m) => rank.get(m) === ref && y.has(m));
      return nb.length ? nb.reduce((s, m) => s + (y.get(m) as number), 0) / nb.length : 1e6;
    };
    const fixed = col.filter((n) => keep.has(n));
    const rest = col.filter((n) => !keep.has(n)).sort((a, b) => score(a) - score(b) || a.localeCompare(b));
    // the alert party sits in the middle of its column, level with the other party
    const mid = Math.floor(rest.length / 2);
    const ordered = [...rest.slice(0, mid), ...fixed, ...rest.slice(mid)];
    cols.set(r, ordered);
    const rows = Math.min(MAX_ROWS, ordered.length);
    ordered.forEach((n, i) => y.set(n, ((i % rows) - (rows - 1) / 2) * ROW_H));
  };
  const centre = seeds.length ? 0 : (ranks[0] ?? 0);
  place(centre, null);
  if (cols.has(centre + 1)) place(centre + 1, centre);
  for (const r of ranks.filter((r) => r > centre + 1)) place(r, r - 1);
  for (const r of ranks.filter((r) => r < centre).reverse()) place(r, r + 1);

  const positions = new Map<string, { x: number; y: number }>();
  let x = 0;
  for (const r of ranks) {
    const col = cols.get(r) ?? [];
    const subs = Math.ceil(col.length / MAX_ROWS);
    col.forEach((n, i) => {
      const sub = Math.floor(i / MAX_ROWS);
      positions.set(n, { x: x + sub * (NODE_W + 24), y: y.get(n) ?? 0 });
    });
    x += subs * (NODE_W + 24) - 24 + COL_GAP;
  }
  return { positions, rank };
}

function pairLabel(txs: Tx[]): string {
  const ccys = new Set(txs.map((t) => t.payment_currency));
  const n = txs.length > 1 ? `${txs.length}× ` : "";
  if (ccys.size !== 1) return `${txs.length} payments`;
  const sum = txs.reduce((s, t) => s + (t.amount_paid ?? 0), 0);
  return `${n}${compactMoney(sum, txs[0]?.payment_currency)}`;
}

export function MoneyGraph(p: Props) {
  const { bundle, visibleTx, freshTx, cursor, selection, focusKey, themeKey } = p;
  const nameOf = useNameOf();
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
  const pairs = useMemo(() => {
    const m = new Map<string, Pair>();
    for (const t of drawable) {
      const id = pairId(t.from as string, t.to as string);
      const pr = m.get(id) ?? m.set(id, { id, from: t.from as string, to: t.to as string, txs: [] }).get(id);
      pr?.txs.push(t);
    }
    for (const pr of m.values()) pr.txs.sort((a, b) => (a.timestamp ?? "").localeCompare(b.timestamp ?? ""));
    return m;
  }, [drawable]);
  const pairOfTx = useMemo(() => {
    const m = new Map<number, string>();
    for (const pr of pairs.values()) for (const t of pr.txs) m.set(t.tx_id, pr.id);
    return m;
  }, [pairs]);
  const links = bundle.graph.links;

  // (Re)build the graph when the bundle changes. Cytoscape is loaded lazily (own chunk).
  useEffect(() => {
    let cancelled = false;
    let cy: Core | null = null;
    const accountInfo = new Map(bundle.graph.accounts.map((a) => [a.id, a]));
    const allPairs = [...pairs.values()];
    const linkPairs: Pair[] = links.map((l) => ({ id: l.id, from: l.from, to: l.to, txs: [] }));
    // Only accounts something touches are drawn; the alert's two parties always are.
    const ids = new Set<string>([...allPairs, ...linkPairs].flatMap((x) => [x.from, x.to]));
    for (const a of bundle.graph.accounts) if (a.alert_party) ids.add(a.id);
    const nodes = [...ids].sort();
    const { alert } = bundle.case;
    const { positions, rank } = columnLayout(nodes, [...allPairs, ...linkPairs], alert.from_account, alert.to_account);
    const degree = new Map<string, number>();
    for (const x of allPairs) {
      degree.set(x.from, (degree.get(x.from) ?? 0) + 1);
      degree.set(x.to, (degree.get(x.to) ?? 0) + 1);
    }

    const elements: ElementDefinition[] = [];
    for (const id of nodes) {
      const a = accountInfo.get(id);
      elements.push({
        group: "nodes",
        data: { id, label: nameOf(id) },
        position: positions.get(id),
        classes: [
          a?.in_case ? "" : "outside", a?.alert_party ? "alert-party" : "",
          a?.alert_party || (degree.get(id) ?? 0) >= 5 ? "key" : "",
        ].join(" "),
      });
    }
    for (const pr of allPairs) {
      const reverse = pairs.has(pairId(pr.to, pr.from));
      const sameCol = rank.get(pr.from) === rank.get(pr.to);
      elements.push({
        group: "edges",
        data: {
          id: pr.id, source: pr.from, target: pr.to, label: pairLabel(pr.txs),
          w: Math.min(5, 1 + Math.log2(pr.txs.length)),
        },
        classes: [
          pr.txs.some((t) => t.cited) ? "cited" : "", pr.txs.some((t) => t.is_alert) ? "alert" : "",
          pr.from === pr.to ? "loop" : reverse || sameCol ? "curve" : "",
        ].join(" "),
      });
    }
    for (const l of links) {
      elements.push({
        group: "edges",
        data: { id: l.id, source: l.from, target: l.to, label: "counterparty", linkId: l.id, w: 1 },
        classes: "cp",
      });
    }

    import("cytoscape")
      .then(({ default: cytoscape }) => {
        if (cancelled || !box.current) return;
        cy = cytoscape({
          container: box.current,
          elements,
          style: buildStyle(),
          layout: { name: "preset", fit: true, padding: 30 },
          minZoom: 0.15, maxZoom: 2.5, wheelSensitivity: 0.3,
        });
        // open on the alert: its two accounts at a readable size, the rest a pan or "Fit all" away
        const parties = cy.nodes(".alert-party");
        const z = Math.min(1.2, Math.max(0.85, cy.zoom()));
        if (z !== cy.zoom()) {
          cy.zoom(z);
          cy.center(parties.nonempty() ? parties : undefined);
        }
        cy.on("tap", "node", (e) => onSelectRef.current({ type: "account", id: e.target.id() }, true));
        cy.on("tap", "edge", (e) => {
          const linkId = e.target.data("linkId") as string | undefined;
          onSelectRef.current(linkId ? { type: "link", id: linkId } : { type: "pair", id: e.target.id() }, true);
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
  }, [bundle, pairs, links, nameOf]);

  useEffect(() => {
    cyRef.current?.style(buildStyle());
  }, [themeKey, ready]);

  // The column narrows when the decision history appears; redraw instead of clipping the right edge.
  useEffect(() => {
    const el = box.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => cyRef.current?.resize());
    ro.observe(el);
    return () => ro.disconnect();
  }, [ready]);

  // Replay: show only what the agents had retrieved by the cursor.
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    const alwaysShown = new Set(bundle.graph.accounts.filter((a) => a.alert_party).map((a) => a.id));
    cy.batch(() => {
      const shownNodes = new Set<string>();
      const joined = new Set<string>();
      cy.edges().forEach((e) => {
        if (e.hasClass("cp")) return;
        const pr = pairs.get(e.id());
        const seen = pr?.txs.filter((t) => visibleTx.has(t.tx_id)) ?? [];
        const show = seen.length > 0;
        e.toggleClass("hidden", !show);
        e.toggleClass("fresh", !!pr?.txs.some((t) => freshTx.has(t.tx_id)));
        if (show) {
          e.data("label", pairLabel(seen));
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
  }, [visibleTx, freshTx, cursor, links, ready, bundle, pairs]);

  const selectedEl = (cy: Core) => {
    if (!selection) return cy.collection();
    if (selection.type === "tx") {
      const pid = pairOfTx.get(selection.id);
      return pid ? cy.getElementById(pid) : cy.collection();
    }
    return cy.getElementById(selection.id);
  };

  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    cy.elements().removeClass("sel faded");
    const el = selectedEl(cy);
    if (el.empty()) return;
    el.addClass("sel");
    // an account: fade what it does not touch, so its flows stand out
    if (selection?.type === "account") cy.elements().not(el.closedNeighborhood()).addClass("faded");
  }, [selection, ready, pairOfTx]); // eslint-disable-line react-hooks/exhaustive-deps

  // Pan to the selection when it came from outside the graph (report citation, trace row).
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy || !selection || focusKey === 0) return;
    const el = selectedEl(cy);
    if (el.empty()) return;
    const eles = selection.type === "account" ? el.closedNeighborhood() : el.union(el.connectedNodes());
    cy.animate({ fit: { eles, padding: 80 } }, { duration: 300 });
  }, [focusKey, ready]); // eslint-disable-line react-hooks/exhaustive-deps

  const focusAlert = () => {
    const cy = cyRef.current;
    if (!cy) return;
    const parties = cy.nodes(".alert-party");
    const eles = parties.closedNeighborhood().not(".hidden");
    cy.animate({ fit: { eles: eles.nonempty() ? eles : cy.elements(), padding: 40 } }, { duration: 250 });
  };
  const fit = () => {
    const cy = cyRef.current;
    if (!cy) return;
    const shown = cy.elements().not(".hidden");
    cy.animate({ fit: { eles: shown.nonempty() ? shown : cy.elements(), padding: 30 } }, { duration: 250 });
  };

  return (
    <>
      <h2 className="govuk-heading-l govuk-!-margin-top-6">Money flow</h2>
      <p className="govuk-body app-graph-links">
        <button type="button" className="app-link-button" onClick={focusAlert}>Zoom to the alert</button>
        <button type="button" className="app-link-button" onClick={fit}>Show every account</button>
      </p>
      <div className="app-graph">
        <div ref={box} className="app-graph__canvas" role="img"
          aria-label="Graph of case accounts and the payments agents retrieved" />
        {error ? <div className="app-graph__error">Graph failed to load: {error}</div> : null}
      </div>
      <Legend hasLinks={links.length > 0} />
      <Details bundle={bundle} selection={selection} txById={txById} pairs={pairs} pairOfTx={pairOfTx}
        visibleTx={visibleTx} onSelect={(s) => p.onSelect(s, false)} onJumpToEvent={p.onJumpToEvent} />
    </>
  );
}

function Legend({ hasLinks }: { hasLinks: boolean }) {
  return (
    <ul className="app-legend">
      <li><i className="app-key-line app-key-line--alert" /> Alert payment</li>
      <li><i className="app-key-line app-key-line--cited" /> Cited in the draft</li>
      <li><i className="app-key-box" /> Alert party</li>
      {hasLinks ? <li><i className="app-key-line app-key-line--counterparty" /> Counterparty only</li> : null}
    </ul>
  );
}

function checkFor(bundle: Bundle, txId: number): CitationCheck | undefined {
  return bundle.report.checks.find((c) => c.tx_id === txId);
}

function TxTable({ txs, bundle, visibleTx, selected, account, onSelect, caption }: {
  txs: Tx[]; bundle: Bundle; visibleTx: Set<number>; selected?: number; account?: string;
  onSelect: (s: Selection) => void; caption: ReactNode;
}) {
  const nameOf = useNameOf();
  const cell = "govuk-table__cell";
  const heads = ["Payment", "Time", ...(account ? ["Direction"] : []), "Amount", "Method", "In the draft"];
  return (
    <div className="app-table-wrap">
      <table className="govuk-table govuk-!-font-size-16">
        <caption className="govuk-table__caption govuk-table__caption--m">{caption}</caption>
        <thead className="govuk-table__head">
          <tr className="govuk-table__row">
            {heads.map((h) => <th key={h} scope="col" className={`govuk-table__header${h === "Amount" ? " app-num" : ""}`}>{h}</th>)}
          </tr>
        </thead>
        <tbody className="govuk-table__body">
          {txs.map((t) => {
            const chk = checkFor(bundle, t.tx_id);
            const other = account ? (t.from === account ? t.to : t.from) : null;
            return (
              <tr key={t.tx_id} className={`govuk-table__row${t.tx_id === selected ? " govuk-table__row--selected" : ""}`}>
                <td className={cell}><button type="button" className="app-link-button" onClick={() => onSelect({ type: "tx", id: t.tx_id })}>{t.tx_id}</button>
                  {t.is_alert ? <strong> (alert)</strong> : null}</td>
                <td className={`${cell} app-nowrap`}>{shortDate(t.timestamp) || "?"}</td>
                {account ? (
                  <td className={`${cell} app-nowrap`}>
                    {t.from === account ? "Paid to " : "Received from "}
                    <button type="button" className="app-link-button" title={other ?? ""} onClick={() => other && onSelect({ type: "account", id: other })}>{nameOf(other)}</button>
                  </td>
                ) : null}
                <td className={`${cell} app-num`}>{txAmount(t)}{txReceived(t) ? <span className="app-secondary"> ({txReceived(t)})</span> : null}</td>
                <td className={cell}>{t.payment_format ?? ""}</td>
                <td className={cell}>
                  {!visibleTx.has(t.tx_id) ? <span className="app-secondary">Not yet retrieved</span>
                    : !t.cited ? <span className="app-secondary">No</span>
                    : chk?.status === "fail" ? <strong className="app-error">Cited wrongly</strong>
                    : "Cited"}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Details({ bundle, selection, txById, pairs, pairOfTx, visibleTx, onSelect, onJumpToEvent }: {
  bundle: Bundle;
  selection: Selection;
  txById: Map<number, Tx>;
  pairs: Map<string, Pair>;
  pairOfTx: Map<number, string>;
  visibleTx: Set<number>;
  onSelect: (s: Selection) => void;
  onJumpToEvent: (idx: number) => void;
}) {
  const nameOf = useNameOf();
  if (!selection) {
    return null;
  }
  const acctLink = (id: string) => (
    <button type="button" className="app-link-button" title={id} onClick={() => onSelect({ type: "account", id })}>{nameOf(id)}</button>
  );
  if (selection.type === "link") {
    const l = bundle.graph.links.find((x) => x.id === selection.id);
    if (!l) return <p className="govuk-body app-secondary">Link not in this case file.</p>;
    return (
      <p className="govuk-body">
        <strong>Counterparty:</strong> {acctLink(l.from)} lists {acctLink(l.to)}. No payments were retrieved.{" "}
        {l.first_seen_event != null ? (
          <button type="button" className="app-link-button" onClick={() => onJumpToEvent(l.first_seen_event as number)}>Found at step {l.first_seen_event + 1}</button>
        ) : null}
      </p>
    );
  }
  if (selection.type === "pair" || selection.type === "tx") {
    const pid = selection.type === "pair" ? selection.id : pairOfTx.get(selection.id);
    const pr = pid ? pairs.get(pid) : undefined;
    const t = selection.type === "tx" ? txById.get(selection.id) : undefined;
    if (!pr) {
      return <p className="govuk-body app-secondary">{t ? `Payment ${t.tx_id} has no account fields.` : "Not in this case file."}</p>;
    }
    const chk = t ? checkFor(bundle, t.tx_id) : undefined;
    return (
      <>
        {chk?.mismatches.length ? (
          <p className="govuk-body app-error">
            Payment {t?.tx_id}: {chk.mismatches.map((m) => `${(m.field ?? "field").replaceAll("_", " ")} cited as ${m.cited ?? "?"}, ledger says ${m.record ?? "?"}`).join("; ")}
          </p>
        ) : null}
        <TxTable txs={pr.txs} bundle={bundle} visibleTx={visibleTx} selected={t?.tx_id} onSelect={onSelect}
          caption={<>Payments from {acctLink(pr.from)} to {acctLink(pr.to)}{" "}
            <span className="govuk-body-s app-secondary">{pairLabel(pr.txs)}
              {t?.first_seen_event != null ? <>, <button type="button" className="app-link-button" onClick={() => onJumpToEvent(t.first_seen_event as number)}>retrieved at step {t.first_seen_event + 1}</button></> : null}
            </span></>} />
      </>
    );
  }
  const acct = bundle.graph.accounts.find((a) => a.id === selection.id);
  const txs = bundle.graph.transactions
    .filter((t) => t.from === selection.id || t.to === selection.id)
    .sort((a, b) => (a.timestamp ?? "").localeCompare(b.timestamp ?? ""));
  const inSum = txs.filter((t) => t.to === selection.id).length;
  const about = `${acct?.in_case ? "In the case set" : "Outside the case set"}${acct?.alert_party ? ", alert party" : ""}. ${inSum} received, ${txs.length - inSum} paid.`;
  return txs.length ? (
    <TxTable txs={txs} bundle={bundle} visibleTx={visibleTx} account={selection.id} onSelect={onSelect}
      caption={<>Account {selection.id} <span className="govuk-body-s app-secondary">{about}</span></>} />
  ) : <p className="govuk-body"><strong>Account {selection.id}.</strong> {about} No retrieved payments.</p>;
}
