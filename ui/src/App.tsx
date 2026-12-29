import { type ChangeEvent, type ReactNode, useCallback, useEffect, useState } from "react";
import { getHealth, type Health } from "./api";
import { parseBundle, type Bundle, type IndexEntry } from "./bundle";
import { CaseView } from "./CaseView";
import { Guide } from "./components/Guide";
import { CaseFileView, CasesView, LiveRunView, QueueView, go } from "./workspace";

type ThemePref = "system" | "light" | "dark";
const THEME_KEY = "mailo-theme";
const GUIDE_KEY = "mailo-guide-hidden";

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
function ReplayView({ themeKey, toolbar }: { themeKey: string; toolbar: (node: ReactNode) => void }) {
  const [index, setIndex] = useState<IndexEntry[]>([]);
  const [current, setCurrent] = useState<string>("");
  const [bundle, setBundle] = useState<Bundle | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [guide, setGuide] = useState(readGuide);
  const [loadKey, setLoadKey] = useState(0);

  const load = useCallback((raw: unknown, label: string) => {
    try {
      const { bundle: b, warnings: w } = parseBundle(raw);
      setBundle(b);
      setWarnings(w);
      setError(null);
      setLoadKey((k) => k + 1);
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

  const showGuide = (on: boolean) => {
    setGuide(on);
    try {
      if (on) localStorage.removeItem(GUIDE_KEY);
      else localStorage.setItem(GUIDE_KEY, "1");
    } catch {
      /* storage blocked: the choice lasts for this visit only */
    }
  };

  useEffect(() => {
    toolbar(
      <>
        {index.length > 0 ? (
          <select className="btn" value={current} aria-label="Case"
            onChange={(e) => e.target.value && loadFile(e.target.value)}>
            {current === "" ? <option value="">(opened file)</option> : null}
            {index.map((c) => (
              <option key={c.file} value={c.file} title={c.case_id}>{caseLabel(c)}</option>
            ))}
          </select>
        ) : null}
        {!guide ? <button className="btn" onClick={() => showGuide(true)}>How to read this</button> : null}
        <label className="btn">
          Open bundle…
          <input type="file" accept="application/json,.json" onChange={onFile} hidden />
        </label>
      </>,
    );
    return () => toolbar(null);
  }, [index, current, guide, loadFile, toolbar]);

  const run = bundle?.case.run;
  const step = Number(new URLSearchParams(window.location.search).get("step"));
  return (
    <>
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
        <CaseView key={loadKey} bundle={bundle} themeKey={themeKey}
          startAt={Number.isFinite(step) && step > 0 ? step : undefined} />
      ) : !error ? (
        <p className="loading muted">Loading case…</p>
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
    if (view.view === "queue") document.title = "Queue · Mailo workspace";
    else if (view.view === "cases") document.title = "Case files · Mailo workspace";
    else if (view.view === "run") document.title = `Live · ${view.id} · Mailo workspace`;
  }, [view]);

  const nextTheme: Record<ThemePref, ThemePref> = { system: "light", light: "dark", dark: "system" };
  const tab = (v: Route["view"], label: string, hash: string) => (
    <button className={`tab ${view.view === v || (v === "cases" && view.view === "case") ? "tab-on" : ""}`}
      aria-current={view.view === v ? "page" : undefined} onClick={() => go(hash)}>{label}</button>
  );

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="logo" aria-hidden>◆</span>
          <div>
            <div className="title">Mailo v2</div>
            <div className="subtitle">{workspace ? "AML analyst workspace" : "AML investigation replay"}</div>
          </div>
        </div>
        {workspace ? (
          <nav className="tabs" aria-label="Workspace">
            {tab("queue", "Queue", "#/queue")}
            {tab("cases", "Case files", "#/cases")}
            {tab("replay", "Replay", "#/replay")}
          </nav>
        ) : null}
        <div className="top-actions">
          {view.view === "replay" ? toolbar : null}
          <button className="btn" onClick={() => theme.setPref(nextTheme[theme.pref])}
            title="Theme: system, light, dark" aria-label={`Theme: ${theme.pref}`}>
            {theme.pref === "system" ? "◐ Auto" : theme.pref === "light" ? "☀ Light" : "☾ Dark"}
          </button>
        </div>
      </header>

      {health === undefined && route && route.view !== "replay" ? (
        <p className="loading muted">Connecting to the workspace…</p>
      ) : !workspace && view.view !== "replay" ? (
        <div className="banner banner-bad" role="alert">
          The workspace backend is not running (start it with <code>scripts/serve.py</code>).{" "}
          <button className="linkish" onClick={() => go("#/replay")}>Open the replay page</button>
        </div>
      ) : view.view === "replay" ? (
        <ReplayView themeKey={theme.resolved} toolbar={setToolbar} />
      ) : view.view === "queue" && health ? (
        <QueueView health={health} />
      ) : view.view === "cases" ? (
        <CasesView />
      ) : view.view === "run" ? (
        <LiveRunView runId={view.id} themeKey={theme.resolved} />
      ) : view.view === "case" ? (
        <CaseFileView caseId={view.id} themeKey={theme.resolved} />
      ) : null}

      <footer className="foot small muted">
        ML triages · agents investigate behind a policy gateway · a person decides
        {health ? <> · runner {health.runner} · review {health.review}</> : null}
      </footer>
    </div>
  );
}
