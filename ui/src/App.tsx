import { type ChangeEvent, type ReactNode, useCallback, useEffect, useState } from "react";
import { getHealth, type Health } from "./api";
import { parseBundle, type Bundle, type IndexEntry } from "./bundle";
import { CaseView } from "./CaseView";
import { go } from "./nav";
import { useDecisions } from "./useDecisions";
import { CaseFileView, CasesView, LiveRunView, QueueView } from "./workspace";

type ThemePref = "system" | "light" | "dark";
const THEME_KEY = "mailo-theme";

/** Real recorded runs first (the default case on top), the synthetic fixture last. */
function sortIndex(list: IndexEntry[]): IndexEntry[] {
  const rank = (e: IndexEntry) => (e.default ? 0 : e.fixture ? 2 : 1);
  return [...list].sort((a, b) => rank(a) - rank(b));
}

function caseLabel(e: IndexEntry): string {
  const typ = e.typology ? `, ${e.typology}` : "";
  if (e.fixture) return `Fixture (synthetic)${typ}`;
  const alert = e.alert_tx != null ? `Alert ${e.alert_tx}` : e.case_id;
  return `${alert}${typ}`;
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

type Route =
  | { view: "replay" }
  | { view: "queue" }
  | { view: "cases" }
  | { view: "run"; id: string }
  | { view: "case"; id: string };

function readRoute(): Route | null {
  const h = window.location.hash.replace(/^#\/?/, "");
  const [head, id] = h.split("/");
  if (head === "replay") return { view: "replay" };
  if (head === "queue") return { view: "queue" };
  if (head === "cases") return { view: "cases" };
  if (head === "runs" && id) return { view: "run", id: decodeURIComponent(id) };
  if (head === "case" && id) return { view: "case", id: decodeURIComponent(id) };
  return null;
}

function useRoute(): Route | null {
  const [route, setRoute] = useState(readRoute);
  useEffect(() => {
    const on = () => setRoute(readRoute());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

/** The static replay page (docs/dashboard.md): recorded bundles from cases/index.json. */
function ReplayView({ themeKey, toolbar, workspace }: { themeKey: string; toolbar: (node: ReactNode) => void; workspace: boolean }) {
  const [index, setIndex] = useState<IndexEntry[]>([]);
  const [current, setCurrent] = useState<string>("");
  const [bundle, setBundle] = useState<Bundle | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loadKey, setLoadKey] = useState(0);

  const load = useCallback((raw: unknown, label: string) => {
    try {
      const { bundle: b, warnings: w } = parseBundle(raw);
      setBundle(b);
      setWarnings(w);
      setError(null);
      setLoadKey((k) => k + 1);
      document.title = `${b.case.case_id} – Mailo`;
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

  useEffect(() => {
    toolbar(
      <>
        {index.length > 0 ? (
          <select className="btn" style={{ width: "100%" }} value={current} aria-label="Case"
            onChange={(e) => e.target.value && loadFile(e.target.value)}>
            {current === "" ? <option value="">(opened file)</option> : null}
            {index.map((c) => (
              <option key={c.file} value={c.file} title={c.case_id}>{caseLabel(c)}</option>
            ))}
          </select>
        ) : null}
        <label className="btn" style={{ width: "100%" }}>
          Open a case file…
          <input type="file" accept="application/json,.json" onChange={onFile} hidden />
        </label>
      </>,
    );
    return () => toolbar(null);
  }, [index, current, loadFile, toolbar]);

  const step = Number(new URLSearchParams(window.location.search).get("step"));
  const decisions = useDecisions(bundle?.case.case_id ?? null, workspace ? null : "Decisions need the workspace (scripts/serve.py).");
  return (
    <>
      {error ? <div className="notice bad" role="alert">{error}</div> : null}
      {warnings.map((w) => <div key={w} className="notice" role="note">{w}</div>)}
      {bundle ? (
        <CaseView key={loadKey} bundle={bundle} themeKey={themeKey}
          source={bundle.fixture ? "Synthetic fixture" : "Recorded run"}
          crumbs={<span>Recorded runs</span>} decisions={decisions}
          startAt={Number.isFinite(step) && step > 0 ? step : undefined} />
      ) : !error ? (
        <p className="loading">Loading case…</p>
      ) : null}
    </>
  );
}

export default function App() {
  const theme = useTheme();
  const route = useRoute();
  const [health, setHealth] = useState<Health | null | undefined>(undefined);
  const [toolbar, setToolbarNode] = useState<ReactNode>(null);
  const setToolbar = useCallback((n: ReactNode) => setToolbarNode(n), []);

  useEffect(() => {
    let stop = false;
    const poll = async () => {
      const h = await getHealth();
      if (!stop) setHealth(h);
    };
    void poll();
    const id = window.setInterval(() => void poll(), 5000);
    return () => { stop = true; window.clearInterval(id); };
  }, []);

  // No backend (the static GitHub Pages build): the replay page is all there is.
  const workspace = health != null;
  const view: Route = route ?? (workspace ? { view: "queue" } : { view: "replay" });
  useEffect(() => {
    if (view.view === "queue") document.title = "Alerts – Mailo";
    else if (view.view === "cases") document.title = "Case files – Mailo";
    else if (view.view === "run") document.title = `Investigation ${view.id} – Mailo`;
  }, [view]);

  const nextTheme: Record<ThemePref, ThemePref> = { system: "light", light: "dark", dark: "system" };

  const icon = (d: string) => (
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden><path d={d} /></svg>
  );
  const nav = (label: string, hash: string, d: string, on: boolean) => (
    <button className={`nav-item ${on ? "on" : ""}`} aria-current={on ? "page" : undefined} onClick={() => go(hash)}>
      {icon(d)}{label}
    </button>
  );

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="org">Mailo</div>
        {workspace ? <>
          {nav("Alerts", "#/queue", "M2 4h12M2 8h12M2 12h8", view.view === "queue" || view.view === "run")}
          {nav("Case files", "#/cases", "M2 3.5h4l1.5 1.5H14v8H2z", view.view === "cases" || view.view === "case")}
        </> : null}
        {nav("Recorded runs", "#/replay", "M5 3.5v9l7-4.5z", view.view === "replay")}
        <div className="side-foot">
          {view.view === "replay" ? toolbar : null}
          {health?.runner === "replay" ? <span title="Investigations replay recorded runs; no model is called.">Demo mode</span> : null}
          <button className="linkish" style={{ color: "var(--muted)" }} onClick={() => theme.setPref(nextTheme[theme.pref])}
            title="Theme: system, light, dark">
            Theme: {theme.pref === "system" ? "system" : theme.pref}
          </button>
        </div>
      </aside>

      <main className="page">
        {health === undefined && route && route.view !== "replay" ? (
          <p className="loading">Connecting…</p>
        ) : !workspace && view.view !== "replay" ? (
          <div className="notice bad" role="alert">
            The workspace backend is not running (<code>scripts/serve.py</code>).{" "}
            <button className="linkish" onClick={() => go("#/replay")}>Open recorded runs</button>
          </div>
        ) : view.view === "replay" ? (
          <ReplayView themeKey={theme.resolved} toolbar={setToolbar} workspace={workspace} />
        ) : view.view === "queue" && health ? (
          <QueueView health={health} />
        ) : view.view === "cases" ? (
          <CasesView />
        ) : view.view === "run" ? (
          <LiveRunView runId={view.id} themeKey={theme.resolved} />
        ) : view.view === "case" ? (
          <CaseFileView caseId={view.id} themeKey={theme.resolved} />
        ) : null}
      </main>
    </div>
  );
}
