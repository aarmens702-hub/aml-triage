import { type ChangeEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { parseBundle, type Bundle, type IndexEntry } from "./bundle";
import { AuditPanel } from "./components/AuditPanel";
import { CaseBoard } from "./components/CaseBoard";
import { Guide } from "./components/Guide";
import { MoneyGraph, type Selection } from "./components/MoneyGraph";
import { ReportView } from "./components/ReportView";
import { Trace } from "./components/Trace";

type ThemePref = "system" | "light" | "dark";
const THEME_KEY = "mailo-theme";
const GUIDE_KEY = "mailo-guide-hidden";
const STEP_MS = 800;
const SPEEDS = [0.5, 1, 2, 4, 8];

function readSpeed(): number {
  const q = Number(new URLSearchParams(window.location.search).get("speed"));
  return SPEEDS.includes(q) ? q : 1;
}

function readGuide(): boolean {
  const q = new URLSearchParams(window.location.search).get("guide");
  if (q === "0" || q === "1") return q === "1";
  try {
    return localStorage.getItem(GUIDE_KEY) !== "1";
  } catch {
    return true;
  }
}

/** Real recorded runs first (the default case on top), the synthetic fixture last. */
function sortIndex(list: IndexEntry[]): IndexEntry[] {
  const rank = (e: IndexEntry) => (e.default ? 0 : e.fixture ? 2 : 1);
  return [...list].sort((a, b) => rank(a) - rank(b));
}

function caseLabel(e: IndexEntry): string {
  const typ = e.typology ? ` · ${e.typology}` : "";
  if (e.fixture) return `Synthetic fixture${typ}`;
  const alert = e.alert_tx != null ? `alert tx ${e.alert_tx}` : e.case_id;
  return `Recorded run · ${alert}${typ}`;
}

function readTheme(): ThemePref {
  const q = new URLSearchParams(window.location.search).get("theme");
  if (q === "light" || q === "dark") return q;
  try {
    const v = localStorage.getItem(THEME_KEY);
    return v === "light" || v === "dark" ? v : "system";
  } catch {
    return "system";
  }
}

function useTheme() {
  const [pref, setPref] = useState<ThemePref>(readTheme);
  const [systemDark, setSystemDark] = useState(
    () => window.matchMedia?.("(prefers-color-scheme: dark)").matches ?? false,
  );
  useEffect(() => {
    const mq = window.matchMedia?.("(prefers-color-scheme: dark)");
    if (!mq) return;
    const on = (e: MediaQueryListEvent) => setSystemDark(e.matches);
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, []);
  useEffect(() => {
    const root = document.documentElement;
    if (pref === "system") root.removeAttribute("data-theme");
    else root.setAttribute("data-theme", pref);
    try {
      if (pref === "system") localStorage.removeItem(THEME_KEY);
      else localStorage.setItem(THEME_KEY, pref);
    } catch {
      /* storage blocked: the choice lasts for this visit only */
    }
  }, [pref]);
  const resolved = pref === "system" ? (systemDark ? "dark" : "light") : pref;
  return { pref, setPref, resolved };
}

export default function App() {
  const theme = useTheme();
  const [index, setIndex] = useState<IndexEntry[]>([]);
  const [current, setCurrent] = useState<string>("");
  const [bundle, setBundle] = useState<Bundle | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [cursor, setCursor] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(readSpeed);
  const [guide, setGuide] = useState(readGuide);
  const [selection, setSelection] = useState<Selection>(null);
  const [focusKey, setFocusKey] = useState(0);
  const graphRef = useRef<HTMLDivElement>(null);

  const load = useCallback((raw: unknown, label: string) => {
    try {
      const { bundle: b, warnings: w } = parseBundle(raw);
      setBundle(b);
      setWarnings(w);
      setError(null);
      // Open fully replayed (Replay starts from zero), or at ?step=N for a demo link.
      const step = Number(new URLSearchParams(window.location.search).get("step"));
      const n = b.trace.events.length;
      setCursor(Number.isFinite(step) && step > 0 ? Math.min(n, Math.floor(step)) : n);
      setPlaying(false);
      setSelection(null);
      setFocusKey(0);
      document.title = `${b.case.case_id} · Mailo Case Replay`;
    } catch (e) {
      setError(`${label}: ${e instanceof Error ? e.message : String(e)}`);
    }
  }, []);

  const loadFile = useCallback(async (file: string) => {
    setCurrent(file);
    try {
      const res = await fetch(`cases/${file}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      load(await res.json(), file);
    } catch (e) {
      setError(`Could not load cases/${file}: ${e instanceof Error ? e.message : String(e)}`);
    }
  }, [load]);

  useEffect(() => {
    (async () => {
      try {
        const res = await fetch("cases/index.json");
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = (await res.json()) as { cases?: IndexEntry[] } | IndexEntry[];
        const list = sortIndex(Array.isArray(data) ? data : (data.cases ?? []));
        setIndex(list);
        const wanted = new URLSearchParams(window.location.search).get("case");
        const pick = list.find((c) => c.case_id === wanted) ?? list[0]; // sorted: default first
        if (pick) await loadFile(pick.file);
        else setError("No cases in cases/index.json. Open a bundle file instead.");
      } catch {
        setError("No case index found (cases/index.json). Open a bundle file instead.");
      }
    })();
  }, [loadFile]);

  const n = bundle?.trace.events.length ?? 0;

  useEffect(() => {
    if (!playing) return;
    if (cursor >= n) {
      setPlaying(false);
      return;
    }
    const id = window.setTimeout(() => setCursor((c) => Math.min(n, c + 1)), STEP_MS / speed);
    return () => window.clearTimeout(id);
  }, [playing, cursor, n, speed]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || tag === "BUTTON") return;
      if (e.key === " ") {
        e.preventDefault();
        if (!playing && cursor >= n) setCursor(0);
        setPlaying((p) => !p);
      } else if (e.key === "ArrowRight") {
        setPlaying(false);
        setCursor((c) => Math.min(n, c + 1));
      } else if (e.key === "ArrowLeft") {
        setPlaying(false);
        setCursor((c) => Math.max(0, c - 1));
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [playing, cursor, n]);

  const { visibleTx, freshTx } = useMemo(() => {
    const visible = new Set<number>();
    const fresh = new Set<number>();
    for (const t of bundle?.graph.transactions ?? []) {
      // the alert is known from the start, even if a tool returns it again later
      if (t.is_alert || t.first_seen_event == null || t.first_seen_event < cursor) visible.add(t.tx_id);
      if (t.first_seen_event != null && t.first_seen_event === cursor - 1) fresh.add(t.tx_id);
    }
    return { visibleTx: visible, freshTx: fresh };
  }, [bundle, cursor]);

  const focusTx = useCallback((txId: number) => {
    if (!visibleTx.has(txId)) {
      setPlaying(false);
      setCursor(n);
    }
    setSelection({ type: "tx", id: txId });
    setFocusKey((k) => k + 1);
    const el = graphRef.current;
    if (el) {
      const r = el.getBoundingClientRect();
      if (r.top < 0 || r.bottom > window.innerHeight) el.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }, [visibleTx, n]);

  const focusAccount = useCallback((id: string) => {
    setSelection({ type: "account", id });
    setFocusKey((k) => k + 1);
  }, []);

  const onFile = async (e: ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f) return;
    try {
      load(JSON.parse(await f.text()), f.name);
      setCurrent("");
    } catch (err) {
      setError(`${f.name}: not valid JSON (${err instanceof Error ? err.message : String(err)})`);
    }
  };

  const nextTheme: Record<ThemePref, ThemePref> = { system: "light", light: "dark", dark: "system" };
  const showGuide = (on: boolean) => {
    setGuide(on);
    try {
      if (on) localStorage.removeItem(GUIDE_KEY);
      else localStorage.setItem(GUIDE_KEY, "1");
    } catch {
      /* storage blocked: the choice lasts for this visit only */
    }
  };
  const run = bundle?.case.run;

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="logo" aria-hidden>◆</span>
          <div>
            <div className="title">Mailo v2</div>
            <div className="subtitle">AML investigation replay</div>
          </div>
        </div>
        <div className="top-actions">
          {index.length > 0 ? (
            <select className="btn" value={current} aria-label="Case"
              onChange={(e) => e.target.value && loadFile(e.target.value)}>
              {current === "" ? <option value="">(opened file)</option> : null}
              {index.map((c) => (
                <option key={c.file} value={c.file} title={c.case_id}>{caseLabel(c)}</option>
              ))}
            </select>
          ) : null}
          {!guide ? (
            <button className="btn" onClick={() => showGuide(true)}>How to read this</button>
          ) : null}
          <label className="btn">
            Open bundle…
            <input type="file" accept="application/json,.json" onChange={onFile} hidden />
          </label>
          <button className="btn" onClick={() => theme.setPref(nextTheme[theme.pref])}
            title="Theme: system, light, dark" aria-label={`Theme: ${theme.pref}`}>
            {theme.pref === "system" ? "◐ Auto" : theme.pref === "light" ? "☀ Light" : "☾ Dark"}
          </button>
        </div>
      </header>

      {bundle?.fixture ? (
        <div className="banner" role="note">
          <strong>Synthetic fixture.</strong> Hand-made demo data in the shape of a real case, not a
          recorded run. No real customers, no labels.
        </div>
      ) : bundle ? (
        <div className="banner banner-real" role="note">
          <strong>Recorded run.</strong> The agent team investigated this alert
          {run?.model ? <> ({run.model}{run.n_agent_runs ? `, ${run.n_agent_runs} agent runs` : ""}
            {run.wall_s ? `, ${Math.round(run.wall_s)} s` : ""})</> : null} on the HI-Small AML
          benchmark, a synthetic bank dataset. This page replays the recorded bundle and calls no
          model. No labels are included.
        </div>
      ) : null}
      {guide && bundle ? <Guide onClose={() => showGuide(false)} /> : null}
      {error ? <div className="banner banner-bad" role="alert">{error}</div> : null}
      {warnings.map((w) => <div key={w} className="banner" role="note">{w}</div>)}

      {bundle ? (
        <main className="grid">
          <div className="area-board">
            <CaseBoard bundle={bundle} onSelectTx={focusTx} onSelectAccount={focusAccount} />
          </div>
          <div className="area-graph" ref={graphRef}>
            <MoneyGraph bundle={bundle} visibleTx={visibleTx} freshTx={freshTx} cursor={cursor}
              selection={selection}
              focusKey={focusKey} themeKey={theme.resolved}
              onSelect={(s, fromGraph) => { setSelection(s); if (!fromGraph) setFocusKey((k) => k + 1); }}
              onJumpToEvent={(idx) => { setPlaying(false); setCursor(idx + 1); }} />
          </div>
          <div className="area-audit"><AuditPanel audit={bundle.audit} /></div>
          <div className="area-trace">
            <Trace bundle={bundle} cursor={cursor} setCursor={setCursor} playing={playing}
              setPlaying={setPlaying} speed={speed} setSpeed={setSpeed} speeds={SPEEDS}
              onSelectTx={focusTx} />
          </div>
          <div className="area-report">
            <ReportView bundle={bundle} onCite={focusTx}
              selectedTx={selection?.type === "tx" ? selection.id : null} />
          </div>
        </main>
      ) : !error ? (
        <p className="loading muted">Loading case…</p>
      ) : null}

      <footer className="foot small muted">
        ML triages · agents investigate behind a policy gateway · a person decides
        {bundle?.generated_at ? <> · bundle {bundle.generated_at.slice(0, 16).replace("T", " ")}Z</> : null}
        {bundle ? <> · {bundle.schema}</> : null}
      </footer>
    </div>
  );
}
