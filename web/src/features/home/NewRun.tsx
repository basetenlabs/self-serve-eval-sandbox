import { RadioGroup } from "radix-ui";
import * as React from "react";
import { Rolling } from "@/lib/motion";
import { Column } from "@/components/brand";
import { Chevron, External } from "@/components/brand/icons";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input, Kbd, Label } from "@/components/ui/input";
import { Tip } from "@/components/ui/tooltip";
import { post, repoInfo, samePull, useFavorites } from "@/lib/api";
import { dur, money, plural, usd } from "@/lib/format";
import { parsePasted, pullCount } from "@/lib/github";
import { type Route, useFocusCount, useStored } from "@/lib/hooks";
import { isOpen } from "@/lib/models";
import type { Again, AppState, CatalogModel, Favorite, PullList, RepoInfo } from "@/lib/types";
import { cn } from "@/lib/utils";
import { GitHubAccount, GitHubMark } from "./GitHubAccount";
import { KnowledgeTasks, sampleShape } from "./KnowledgeTasks";
import { type OnFavorite, PastedPulls, PullChooser, SavedPulls } from "./PullPicker";
import { Readiness } from "./Readiness";
import { Retention } from "./Retention";

type Source = "quick" | "repo" | "knowledge";
/** What a run tests: a codebase's merged pull requests (the coding site), or everyday written requests (the knowledge-work site). */
export type Kind = "coding" | "knowledge";
type Visibility = "public" | "private";
type Pick = "latest" | "choose";
const COMMANDS = "pr-eval-again-commands"; // a run's install and test commands, handed to the next form once
type Commands = { setup: string; test: string };
const LIMITS = [5, 10, 20, 40];
const MODELS_KEY = "pr-eval-models-3"; // a new name when the default models change, so everyone starts on them once
const QUICK_MINUTES = 35; // every quick-sample attempt starts at once; the slowest attempt sets the end
const KNOWLEDGE_AT_ONCE = 12; // answers asked at once in a knowledge-work run (app.py KNOWLEDGE_CONCURRENCY)
const MAC = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);

/** Start a run: which pull requests, which models, then a plan with cost and time before Start. */
export function NewRun({ state, go, hurry, kind }: { state: AppState; go: (r: Route) => void; hurry: () => void; kind: Kind }) {
  const [stored, setSource] = useStored<string>("pr-eval-source", "quick");
  const knowledge = state.knowledge?.tasks ? state.knowledge : null;
  const source: Source = kind === "knowledge" && knowledge ? "knowledge"
    : stored === "repo" || stored === "suite" ? "repo" : "quick"; // "suite" was a source once: starred PRs live under Any repo now
  // Any repo, public or private: only a private repository needs the person's own GitHub sign-in.
  const [storedVisibility, setVisibility] = useStored<string>("pr-eval-visibility", "public");
  const visibility: Visibility = storedVisibility === "private" ? "private" : "public";
  const privateRepos = source === "repo" && visibility === "private";
  const [text, setText] = useStored("pr-eval-pulls", "");
  const [handed] = React.useState(takeCommands);
  React.useEffect(() => { try { sessionStorage.removeItem(COMMANDS); } catch { /* private window */ } }, []);
  const [pick, setPick] = useStored<Pick>("pr-eval-pick", "latest");
  const [limit, setLimit] = React.useState(state.default_limit);
  const [chosen, setChosen] = React.useState<number[]>([]);
  const [checked, setChecked] = React.useState<Record<string, PullList | null>>({});
  const [setup, setSetup] = React.useState(handed.setup);
  const [test, setTest] = React.useState(handed.test);
  const [info, setInfo] = React.useState<RepoInfo | null>(null);
  const [looking, setLooking] = React.useState(false);
  const usable = state.models.filter((m) => !m.missing);
  const defaults = usable.filter((m) => m.default).map((m) => m.key);
  const [storedModels, setStoredModels] = useStored<string[] | null>(MODELS_KEY, null);
  const chosenModels = (storedModels ?? defaults).filter((k) => usable.some((m) => m.key === k));
  const [error, setError] = React.useState<string | null>(null);
  const [starting, setStarting] = React.useState(false);
  const form = React.useRef<HTMLFormElement>(null);
  const gitHubSignIn = React.useRef<{ signIn: () => void }>(null);
  const signedOut = state.github.sign_in && !state.github.login;
  const publicOpen = !!state.github.public; // the page reads public repositories itself: sign-in is for private ones
  // A sign-in asked from anywhere (the Environment panel, a repository the page can't read) opens Private repos first,
  // where the GitHub box is.
  const [signInNext, setSignInNext] = React.useState(false);
  React.useEffect(() => {
    if (signInNext && gitHubSignIn.current) { setSignInNext(false); gitHubSignIn.current.signIn(); }
  }, [signInNext, source, visibility]);
  const signIn = () => {
    if (gitHubSignIn.current) gitHubSignIn.current.signIn();
    else { setSource("repo"); setVisibility("private"); setSignInNext(true); }
  };
  const [favorites, save] = useFavorites(state.favorites);
  const [saveProblem, setSaveProblem] = React.useState<string | null>(null);
  const onFavorite: OnFavorite = (pull, saved) => {
    setSaveProblem(null);
    void save(pull, saved).then((problem) => problem && setSaveProblem(`Couldn't save it. ${problem}`));
  };
  const github = state.github.login; // a GitHub sign-in can open private repositories, so look again

  // What was typed: one repository to take PRs from, or links to exact pull requests.
  const pasted = React.useMemo(() => parsePasted(text), [text]);
  const pastedRepos = Object.keys(pasted.pulls);
  const mode = source === "knowledge" ? "knowledge" : source === "quick" ? "quick" : pastedRepos.length ? "pasted" : pasted.repos.length === 1 ? "repo" : pasted.repos.length ? "many" : "empty";
  const repo = mode === "repo" ? pasted.repos[0] : null;

  // The install and test commands last started with each repository come back with it.
  const [kept, setKept] = useStored<Record<string, Commands>>("pr-eval-commands", {});
  const commandsFor = (repo ?? (mode === "pasted" && pastedRepos.length === 1 ? pastedRepos[0] : "")).toLowerCase();
  const first = React.useRef(true);
  React.useEffect(() => {
    const handedNow = first.current && !!(handed.setup || handed.test);
    first.current = false;
    const k = commandsFor && kept[commandsFor];
    if (k && !handedNow) { setSetup(k.setup); setTest(k.test); }
  }, [commandsFor]);

  // Look the repository up as it's typed: language, whether it has default commands, access. If it
  // couldn't be read, look again on coming back to this tab (say, from adding it to the GitHub App).
  const refocused = useFocusCount(!!info?.install);
  React.useEffect(() => {
    setInfo(null);
    setChosen([]);
    if (!repo) return;
    const abort = new AbortController();
    const timer = window.setTimeout(() => {
      setLooking(true);
      repoInfo(repo, abort.signal)
        .then(setInfo)
        .catch(() => {})
        .finally(() => !abort.signal.aborted && setLooking(false));
    }, 450);
    return () => { abort.abort(); window.clearTimeout(timer); setLooking(false); };
  }, [repo, github, refocused]);

  // Pasted PRs that can't be tasks (not merged, no tests) stay out of the run.
  const pastedPulls = Object.fromEntries(pastedRepos
    .map((r) => [r, pasted.pulls[r].filter((n) => !checked[r]?.prs?.find((p) => p.number === n)?.why)] as const)
    .filter(([, list]) => list.length));
  const checking = mode === "pasted" && pastedRepos.some((r) => !checked[r]);
  const lookups = mode === "pasted" ? pastedRepos.flatMap((r) => checked[r] ?? []) : info ? [info] : [];
  const lookupError = lookups.find((l) => l.error)?.error;
  const needsCommands = lookups.find((l) => l.repo && !l.error && l.defaults === false);
  const prs = mode === "knowledge" ? knowledge!.tasks : mode === "quick" ? state.quick.tasks : mode === "pasted" ? pullCount(pastedPulls)
    : mode === "repo" && !info?.error ? (pick === "choose" ? chosen.length : limit) : 0;

  // Price from a run over the same repositories when there is one: a large repository costs far more per attempt.
  const scope = (mode === "quick" ? state.quick.names ?? []
    : mode === "pasted" ? Object.keys(pastedPulls) : repo ? [repo] : [])
      .map((r) => r.toLowerCase()).sort().join(",");
  // An answer to a written request costs cents and an attempt at a PR dollars: knowledge work prices from its own runs.
  const catalog = state.models.map((m) => (mode === "knowledge"
    ? { ...m, cost_per_attempt: knowledge!.estimates?.[m.key]?.cost_per_attempt, seconds_per_attempt: knowledge!.estimates?.[m.key]?.seconds_per_attempt }
    : { ...m, ...m.by_scope?.[scope] }));
  const models = catalog.filter((m) => chosenModels.includes(m.key));
  const attempts = prs * models.length;
  const priced = models.length > 0 && models.every((m) => m.cost_per_attempt != null);
  const cost = priced ? models.reduce((s, m) => s + m.cost_per_attempt! * prs, 0) : null;
  const slowest = Math.max(0, ...models.map((m) => m.seconds_per_attempt ?? 0));
  // A run takes at least its slowest attempt, however many go at once.
  const minutes = mode === "quick" ? QUICK_MINUTES
    : mode === "knowledge" ? Math.max(2, Math.round((Math.max(slowest, (slowest * attempts) / KNOWLEDGE_AT_ONCE) + 60) / 60)) // the judges add about a minute
      : Math.max(1, Math.round(Math.max(slowest, (slowest * attempts) / 4) / 60));
  const commandsGiven = !!(setup.trim() && test.trim());
  const left = state.spend ? Math.max(0, state.spend.cap - state.spend.spent) : null;
  const over = left != null && cost != null && prs > 0 && cost > left;
  // The quick sample's tasks are already collected and public repositories are read with the page's own login, so
  // GitHub sign-in is for private repositories only.
  const needsGitHub = signedOut && (privateRepos || (mode === "quick" && !state.quick.ready));
  const blocked = !!state.blocked || needsGitHub || over || !models.length || !prs || checking || !!lookupError || (!!needsCommands && !commandsGiven)
    || (mode === "pasted" && commandsGiven && Object.keys(pastedPulls).length > 1);

  const hint = state.blocked ? state.blocked
    : needsGitHub ? (privateRepos ? "Sign in with GitHub to start: a private repository is read with your own GitHub login."
      : "Sign in with GitHub to start a run.")
    : over ? `This run would cost about ${usd(cost)}, and you have ${usd(left)} left of your ${usd(state.spend!.cap)} for the last 24 hours. Choose fewer ${mode === "knowledge" ? "models" : "pull requests or models"}.`
    : !models.length ? "Choose at least one model."
    : checking ? "Checking the pull requests on GitHub."
    : lookupError ? "Pick a repository the page can read."
    : needsCommands && !commandsGiven ? `Give the install and test commands for ${needsCommands.language}.`
    : !prs ? (mode === "knowledge" ? "The knowledge-work tasks file has no tasks." : mode === "repo" && pick === "choose" ? "Choose at least one pull request." : "Name a repository or paste pull request links.")
    : "Runs keep going if you close this page.";

  const toggleModel = (key: string, on: boolean) => {
    setError(null);
    setStoredModels(on ? [...chosenModels, key] : chosenModels.filter((k) => k !== key));
  };

  async function start(e?: React.FormEvent) {
    e?.preventDefault();
    if (blocked || starting) return;
    setError(null);
    setStarting(true);
    const which = mode === "knowledge" ? { knowledge: true } : mode === "quick" ? { quick: true }
      : mode === "pasted" ? { pulls: pastedPulls }
        : pick === "choose" ? { pulls: { [repo!]: chosen } } : { repo, limit };
    const res = await post("/api/runs", { ...which, models: chosenModels, setup, test });
    setStarting(false);
    if (res.error || !res.id) {
      setError(res.error ?? "The run didn't start.");
      return;
    }
    if (commandsFor && (setup.trim() || test.trim())) setKept({ ...kept, [commandsFor]: { setup, test } });
    hurry();
    go({ page: "run", id: res.id });
  }

  React.useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); form.current?.requestSubmit(); }
    };
    addEventListener("keydown", onKey);
    return () => removeEventListener("keydown", onKey);
  }, []);

  const removePull = (r: string, n: number) =>
    setText(text.split(/[\s,]+/).filter((t) => {
      const one = Object.entries(parsePasted(t).pulls);
      return !(one.length === 1 && one[0][1].length === 1 && samePull({ repo: one[0][0], number: one[0][1][0] }, { repo: r, number: n }));
    }).join("\n"));
  const inBox = (f: Favorite) => Object.entries(pasted.pulls).some(([r, list]) => list.some((n) => samePull({ repo: r, number: n }, f)));
  const pickSaved = (f: Favorite, on: boolean) => {
    if (!on) return removePull(f.repo, f.number);
    const kept = mode === "pasted" ? text.trim() : ""; // a repository name gives way to exact pull requests
    setText(`${kept ? `${kept}\n` : ""}https://github.com/${f.repo}/pull/${f.number}`);
  };
  const savedHere = repo ? favorites.filter((f) => f.repo.toLowerCase() === repo.toLowerCase()).length : 0;

  return (
    <form ref={form} onSubmit={start} onInput={() => setError(null)} aria-label="New run" className="layout-grid !p-0 gap-y-12">
      <div className="bt-main grid min-w-0 grid-cols-1 content-start gap-12">
        <Column heading={<Step n="01">{source === "knowledge" ? "Tasks" : "Pull requests"}</Step>}
          aside={<span className="label-mono text-muted-foreground">{source === "knowledge" && knowledge ? sampleShape(knowledge) : "Merged, with tests"}</span>}>
          {source !== "knowledge" && (
            <RadioGroup.Root value={source} onValueChange={(v) => setSource(v)} className="ev-sources" aria-label="Pull requests">
              <SourceTile value="quick" title="Quick sample" figure={plural(state.quick.tasks, "PR")} tag="No sign-in"
                text={`Real fixes from ${state.quick.names?.join(", ") || plural(state.quick.repos, "open-source repo")}, every attempt at once. About ${QUICK_MINUTES} minutes.`} />
              <SourceTile value="repo" title="Your pull requests" figure="Any repo"
                text="Use merged pull requests from a public or private GitHub repository." />
            </RadioGroup.Root>
          )}
          {saveProblem && <div role="alert" className="bt-notice error mt-3">{saveProblem}</div>}

          {source === "quick" && state.github.sign_in && (!state.quick.ready || !!state.github.login) && (
            <div className="ev-panel bt-reveal">
              <GitHubAccount ref={gitHubSignIn} github={state.github} checks={state.checks} onChange={hurry} />
            </div>
          )}

          {source === "knowledge" && knowledge && (
            <div className="ev-panel !mt-0 bt-reveal"><KnowledgeTasks knowledge={knowledge} /></div>
          )}

          {source === "repo" && (
            <div className="ev-panel bt-reveal">
              <Segmented label="Repositories" value={visibility} onChange={(v) => setVisibility(v)}
                options={[{ value: "public", label: "Public repos" }, { value: "private", label: "Private repos" }]} />
              {privateRepos && (
                <div className="ev-panel-head bt-reveal">
                  <GitHubAccount ref={gitHubSignIn} github={state.github} checks={state.checks} onChange={hurry} forPrivate />
                </div>
              )}
              <div className="bt-field gap-2">
                <Label htmlFor="pulls">GitHub repository or pull request URLs</Label>
                <p id="pulls-help" className="ev-small">
                  Paste a repository URL to browse recent merges, or paste individual pull request URLs to use those PRs.
                  {" "}Each PR must be merged and include a test change.
                  {!privateRepos && " For a private repository, choose Private repos and use a GitHub account with read access."}
                </p>
                <textarea
                  id="pulls" value={text} onChange={(e) => setText(e.target.value)} rows={1} autoComplete="off" spellCheck={false}
                  placeholder="https://github.com/owner/repo"
                  aria-invalid={mode === "many" || !!lookupError} aria-describedby="pulls-help pulls-status"
                  className="bt-input ev-pulls"
                />
                <SourceStatus id="pulls-status" mode={mode} info={info} looking={looking} pasted={pasted} pastedRepos={pastedRepos} publicOpen={publicOpen}
                  onSignIn={signedOut ? signIn : undefined} />
              </div>

              {(mode === "empty" || mode === "pasted") && (
                <SavedPulls favorites={mode === "pasted" ? favorites.filter((f) => !inBox(f)) : favorites} picked={inBox} onPick={pickSaved} onFavorite={onFavorite} />
              )}

              {/* Only once the lookup has read the repository, so a private one doesn't flash a chooser. */}
              {mode === "repo" && !!info?.repo && !info.error && (
                <div className="grid grid-cols-1 gap-4">
                  <div className="flex flex-wrap items-end gap-x-6 gap-y-3">
                    <Segmented label="Which" value={pick} onChange={(v) => setPick(v as Pick)}
                      options={[{ value: "latest", label: "Latest merged" }, { value: "choose", label: "Choose" }]} />
                    {pick === "latest" && (
                      <Segmented label="How many" value={String(limit)} onChange={(v) => setLimit(Number(v))}
                        options={LIMITS.map((n) => ({ value: String(n), label: String(n) }))} />
                    )}
                    {pick === "latest" && savedHere > 0 && (
                      <Button variant="ghost" onClick={() => setPick("choose")}>{savedHere} saved here: choose</Button>
                    )}
                  </div>
                  {pick === "choose" && (
                    <PullChooser key={`${repo}|${github ?? ""}`} repo={repo!} chosen={chosen} onChange={setChosen} max={state.max_limit}
                      favorites={favorites} onFavorite={onFavorite} />
                  )}
                </div>
              )}

              {mode === "pasted" && (
                <PastedPulls key={github ?? ""} pulls={pasted.pulls} onChecked={(r, list) => setChecked((c) => (c[r] === list ? c : { ...c, [r]: list }))} onRemove={removePull}
                  favorites={favorites} onFavorite={onFavorite} />
              )}

              {(mode === "repo" || mode === "pasted") && (
                <details className="ev-details" open={!!needsCommands}>
                  <summary>
                    <Chevron />
                    Install and test commands {needsCommands ? <Badge variant="warn">Needed for {needsCommands.language}</Badge> : <span className="text-muted-foreground">(optional for Go and Python)</span>}
                  </summary>
                  <div className="mt-4 grid gap-3 sm:grid-cols-2">
                    <div className="bt-field gap-2">
                      <Label htmlFor="setup">Install</Label>
                      <Input id="setup" value={setup} onChange={(e) => setSetup(e.target.value)} placeholder="npm ci" className="ev-code-input" spellCheck={false} />
                    </div>
                    <div className="bt-field gap-2">
                      <Label htmlFor="test">Run the PR's tests</Label>
                      <Input id="test" value={test} onChange={(e) => setTest(e.target.value)} placeholder="npx vitest run {test_files}" className="ev-code-input" spellCheck={false} />
                    </div>
                  </div>
                  {mode === "pasted" && Object.keys(pastedPulls).length > 1 && (
                    <p className="ev-small mt-2">Commands apply to one repository: paste pull requests from one at a time to use them.</p>
                  )}
                </details>
              )}
            </div>
          )}
        </Column>

        <Column heading={<Step n="02">Models</Step>} aside={<span className="label-mono text-muted-foreground">{models.length} chosen</span>}>
          <ModelPicker models={catalog} chosen={chosenModels} onToggle={toggleModel} />
        </Column>
      </div>

      <div className="bt-aside">
        <div className="grid gap-12 lg:sticky lg:top-3">
          <Column heading={<Step n="03">Start</Step>} aside={attempts > 0 && <span className="label-mono text-muted-foreground">{plural(attempts, mode === "knowledge" ? "answer" : "attempt")}</span>}>
            <div className="ev-plan">
              <div className="ev-plan-stats">
                <PlanStat label="Estimated cost" value={<Rolling value={cost == null || !prs ? "–" : `≈ ${usd(cost)}`} />}
                  tip={mode === "knowledge" ? (priced ? "From each model's cost per answer in the latest knowledge-work run. The judges' own cost is not included."
                    : "No earlier knowledge-work run to estimate from yet. Answers cost cents each.")
                    : priced ? "From each model's cost per attempt in its most recent run on these repositories, or else its most recent run."
                    : "No earlier run to estimate from yet."} />
                <PlanStat label="Estimated time" value={<Rolling value={models.length && prs ? `≈ ${minutes} min` : "–"} />}
                  tip={slowest ? `Slowest model takes about ${dur(slowest)} per ${mode === "knowledge" ? "answer" : "attempt"}.` : undefined} />
              </div>
              <dl className="bt-kv ev-plan-rows">
                <PlanRow label={mode === "knowledge" ? "Tasks" : "Pull requests"}>{prs || "–"}</PlanRow>
                <PlanRow label="Models">
                  {models.length ? [...models.filter(isOpen), ...models.filter((m) => !isOpen(m))].map((m) => (
                    <span key={m.key} className="flex min-w-0 items-center justify-end gap-2">
                      <span aria-hidden className={cn("size-2.5 shrink-0", isOpen(m) ? "bg-baseten" : "bg-rival")} />
                      <span className="truncate">{m.label}</span>
                    </span>
                  )) : "–"}
                </PlanRow>
                {mode === "knowledge" ? (
                  <PlanRow label="Answers at once" tip="Each answer is one API call to the model. No sandboxes.">
                    {!attempts ? "–" : `≤ ${KNOWLEDGE_AT_ONCE}`}
                  </PlanRow>
                ) : (
                  <PlanRow label="Sandboxes at once" tip="Each attempt uses its own sandbox for the agent, then a fresh one for the hidden tests.">
                    {!attempts ? "–" : mode === "quick" ? attempts * 2 : "≤ 16"}
                  </PlanRow>
                )}
                {state.spend && (
                  <PlanRow label="Last 24 hours" tip="What your runs spent on models in the last 24 hours, judges included, out of your limit.">
                    <span>{money(state.spend.spent)} <span className="text-muted-foreground">of {money(state.spend.cap)}</span></span>
                  </PlanRow>
                )}
              </dl>
              {error && <div role="alert" className="bt-notice error animate-enter">{error}</div>}
              {needsGitHub && !state.blocked ? (
                <Button full chevron onClick={signIn}>
                  <GitHubMark className="size-3.5" /> Sign in with GitHub to start
                </Button>
              ) : (
                <Button type="submit" full chevron={!starting} disabled={!!blocked || starting}>
                  {starting ? "Starting" : "Start run"}
                  <Kbd className="max-sm:hidden">{MAC ? "⌘" : "Ctrl"} ↵</Kbd>
                </Button>
              )}
              <p className="ev-small" aria-live="polite">{hint}</p>
            </div>
          </Column>
          <Readiness state={state} />
          <Retention state={state} />
        </div>
      </div>
    </form>
  );
}

/** Put a run's pull requests, models and commands in the form; it reads them when it next mounts. */
export function fillAgain(again: Again) {
  const links = Object.entries(again.pulls ?? {}).flatMap(([repo, numbers]) => numbers.map((n) => `https://github.com/${repo}/pull/${n}`));
  try {
    if (!again.knowledge) localStorage.setItem("pr-eval-source", JSON.stringify(again.quick ? "quick" : "repo"));
    if (!again.quick && !again.knowledge) localStorage.setItem("pr-eval-pulls", JSON.stringify(links.join("\n")));
    localStorage.setItem(MODELS_KEY, JSON.stringify(again.models));
    sessionStorage.setItem(COMMANDS, JSON.stringify({ setup: again.setup ?? "", test: again.test ?? "" }));
  } catch { /* private window: the form stays as it was */ }
}

function takeCommands(): Commands {
  try {
    const got = JSON.parse(sessionStorage.getItem(COMMANDS) ?? "{}");
    return { setup: String(got.setup ?? ""), test: String(got.test ?? "") };
  } catch {
    return { setup: "", test: "" };
  }
}

/** A column heading with its step number in the site's mono index square. */
function Step({ n, children }: { n: string; children: React.ReactNode }) {
  return <span className="inline-flex items-center gap-3"><span className="bt-numeral">{n}</span>{children}</span>;
}

function SourceTile({ value, title, figure, text, tag }: { value: Source; title: string; figure: string; text: string; tag?: string }) {
  return (
    <RadioGroup.Item value={value} className="bt-lift pink ev-source">
      <span>
        <span className="top">
          <span className="label-mono">{title}</span>
          {tag && <Badge variant="solid">{tag}</Badge>}
        </span>
        <span className="figure">{figure}</span>
        <span className="text">{text}</span>
      </span>
    </RadioGroup.Item>
  );
}
/** What the box understood: a repository and whether it's ready, or how many pull requests. A problem is a line in
 * Black after a Dark Pink square: the page never colours its words. */
function SourceStatus({ id, mode, info, looking, pasted, pastedRepos, publicOpen, onSignIn }: {
  id: string; mode: string; info: RepoInfo | null; looking: boolean; pasted: ReturnType<typeof parsePasted>; pastedRepos: string[];
  publicOpen: boolean; onSignIn?: () => void;
}) {
  const Bad = ({ children }: { children: React.ReactNode }) => <span className="inline-flex items-baseline gap-2"><span aria-hidden className="ev-dot bad" />{children}</span>;
  const Ok = () => <span aria-hidden className="ev-dot" />;
  let body: React.ReactNode = null;
  if (mode === "many") body = <Bad>One repository at a time, or paste links to pull requests.</Bad>;
  else if (mode === "pasted") {
    const n = pullCount(pasted.pulls);
    body = (
      <span className="inline-flex flex-wrap items-center gap-2">
        <Ok />
        {plural(n, "pull request")}{pastedRepos.length > 1 ? ` from ${pastedRepos.length} repositories` : ` from ${pastedRepos[0]}`}
        {(pasted.unknown.length > 0 || pasted.repos.length > 0) && (
          <span className="text-muted-foreground">· ignoring {[...pasted.repos, ...pasted.unknown].slice(0, 3).join(", ")}{pasted.repos.length + pasted.unknown.length > 3 ? "…" : ""}</span>
        )}
      </span>
    );
  } else if (mode === "repo") {
    if (looking) body = <span className="inline-flex items-center gap-2 text-muted-foreground"><span aria-hidden className="ev-dot live" /> Looking it up</span>;
    // Signed out, the page reads no repository: say so, with the sign-in right here.
    else if (info?.error && info.repo && onSignIn) body = (
      <span className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <Bad>{publicOpen ? <>Can't read <code className="ev-code">{info.repo}</code>. If it's private, sign in with GitHub.</>
          : <>Sign in with GitHub so the eval can read <code className="ev-code">{info.repo}</code>.</>}</Bad>
        <Button variant="outline" onClick={onSignIn}><GitHubMark className="size-3.5" />Sign in with GitHub</Button>
      </span>
    );
    else if (info?.error) body = (
      <span className="inline-flex flex-wrap items-center gap-x-3 gap-y-2">
        <Bad>{info.error}</Bad>
        {info.install && <a className="bt-link" href={info.install} target="_blank" rel="noreferrer">Add it on GitHub <External /></a>}
      </span>
    );
    else if (info?.repo) body = (
      <span className="inline-flex flex-wrap items-center gap-2">
        <Ok />
        <code className="ev-code">{info.repo}</code>
        <Badge>{info.language}</Badge>
        {info.private && <Badge variant="warn">Private</Badge>}
        <span className="text-muted-foreground">{info.defaults ? "Ready: it has default commands." : "Give its install and test commands below."}</span>
      </span>
    );
  } else if (pasted.unknown.length) body = <Bad>Not a repository or pull request: {pasted.unknown[0]}</Bad>;
  return <div id={id} className="text-[14px] empty:hidden" aria-live="polite">{body}</div>;
}

function Segmented({ label, value, onChange, options }: {
  label: string; value: string; onChange: (v: string) => void; options: { value: string; label: string }[];
}) {
  return (
    <div className="bt-field w-auto gap-2">
      <span className="label-xs text-muted-foreground">{label}</span>
      <div className="bt-toolbar ev-chips" role="radiogroup" aria-label={label}>
        {options.map((o) => (
          <button key={o.value} type="button" role="radio" aria-checked={value === o.value} className={cn("bt-chip", value === o.value && "active")}
            onClick={() => onChange(o.value)}>{o.label}</button>
        ))}
      </div>
    </div>
  );
}

function ModelPicker({ models, chosen, onToggle }: { models: CatalogModel[]; chosen: string[]; onToggle: (k: string, on: boolean) => void }) {
  const groups = [
    { title: "Open models · served on Baseten", list: models.filter(isOpen) },
    { title: "Closed models · the comparison", list: models.filter((m) => !isOpen(m)) },
  ].filter((g) => g.list.length);
  return (
    <div className="grid grid-cols-1 gap-8 lg:grid-cols-2 lg:gap-3">
      {groups.map((g) => (
        <div key={g.title} className="min-w-0">
          <div className="label-xs mb-2 text-muted-foreground">{g.title}</div>
          <ul className="ev-models">
            {g.list.map((m) => {
              const on = chosen.includes(m.key);
              const row = (
                <label data-on={on || undefined} data-off={m.missing ? true : undefined}>
                  <Checkbox checked={on} disabled={!!m.missing} onCheckedChange={(v) => onToggle(m.key, v === true)} aria-label={m.label} />
                  <span aria-hidden className={cn("size-2.5 shrink-0", isOpen(m) ? "bg-baseten" : "bg-rival")} />
                  <span className="min-w-0 flex-1">
                    <span className="name">{m.label}</span>
                    {m.model && <span className="id">{m.model}</span>}
                  </span>
                  <span className="price">
                    {m.missing ? "Needs its API key"
                      : [m.cost_per_attempt != null ? usd(m.cost_per_attempt) : "No price yet",
                         m.seconds_per_attempt != null ? dur(m.seconds_per_attempt) : null].filter(Boolean).join(" · ")}
                  </span>
                </label>
              );
              return <li key={m.key}>{m.missing ? <Tip content={m.missing}>{row}</Tip> : row}</li>;
            })}
          </ul>
        </div>
      ))}
    </div>
  );
}

function PlanStat({ label, value, tip }: { label: string; value: React.ReactNode; tip?: string }) {
  const body = (
    <div className="ev-plan-stat">
      <div className="label-xs text-muted-foreground">{label}</div>
      <div className="value">{value}</div>
    </div>
  );
  return tip ? <Tip content={tip}>{body}</Tip> : body;
}

/** One line of the plan: a mono label on the left, its value on the right. */
function PlanRow({ label, tip, children }: { label: string; tip?: string; children: React.ReactNode }) {
  const dt = <dt>{label}</dt>;
  return (
    <>
      {tip ? <Tip content={tip}>{dt}</Tip> : dt}
      <dd className="grid min-w-0 justify-items-end gap-1 text-right">{children}</dd>
    </>
  );
}
