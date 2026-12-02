import { RadioGroup } from "radix-ui";
import * as React from "react";
import { Rolling } from "@/lib/motion";
import { Column } from "@/components/brand";
import { Chevron } from "@/components/brand/icons";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input, Kbd, Label } from "@/components/ui/input";
import { Tip } from "@/components/ui/tooltip";
import { post, repoInfo, samePull, useFavorites } from "@/lib/api";
import { dur, money, plural, usd } from "@/lib/format";
import { parsePasted, pullCount } from "@/lib/github";
import { type Route, useStored } from "@/lib/hooks";
import { isOpen } from "@/lib/models";
import type { Site } from "@/lib/site";
import type { Again, AppState, CatalogModel, Favorite, JudgesOffer, PullList, RepoInfo } from "@/lib/types";
import { cn } from "@/lib/utils";
import { KnowledgeTasks, sampleShape } from "./KnowledgeTasks";
import { type OnFavorite, PastedPulls, PullChooser, SavedPulls } from "./PullPicker";
import { Readiness } from "./Readiness";
import { Retention } from "./Retention";

type Source = "quick" | "repo" | "knowledge";
const COMMANDS = "pr-eval-again-commands"; // a run's install and test commands, handed to the next form once
type Commands = { setup: string; test: string };
const MODELS_KEY = "pr-eval-models-4"; // a new name when the default models change, so everyone starts on them once
const JUDGES_KEY = "pr-eval-judges"; // the LLM judges switch, on unless turned off
const ESCALATE_KEY = "pr-eval-escalate"; // cheapest model first, off unless turned on
// Quick-sample attempts start together (up to state.quick.at_once), so the slowest try sets the end; an
// attempt the model fails runs again, so a run of several tries can take that long for each.
const QUICK_MINUTES = 35;
const KNOWLEDGE_AT_ONCE = 12;
const MAC = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);

/** Start a run: which pull requests, which models, then a plan with cost and time before Start. */
export function NewRun({ state, go, hurry, kind }: { state: AppState; go: (r: Route) => void; hurry: () => void; kind: Site }) {
  const [stored, setSource] = useStored<string>("pr-eval-source", "quick");
  const knowledge = state.knowledge?.tasks ? state.knowledge : null;
  const source: Source = kind === "knowledge" && knowledge ? "knowledge"
    : stored === "repo" || stored === "suite" ? "repo" : "quick"; // "suite" was a source once: starred PRs live under Any repo now
  const [text, setText] = useStored("pr-eval-pulls", "");
  const [handed] = React.useState(takeCommands);
  React.useEffect(() => { try { sessionStorage.removeItem(COMMANDS); } catch { /* private window */ } }, []);
  const tries = state.tries ?? 1;
  const quickMinutes = QUICK_MINUTES * tries;
  const quickMix = Object.entries(state.quick.sizes ?? {}).map(([size, n]) => `${n} ${size}`).join(", ");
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
  // The LLM judges review each attempt beside its tests. The server says which can run here; with none, it's off.
  const offer = state.judges;
  const [judgesWanted, setJudges] = useStored<boolean>(JUDGES_KEY, true);
  const judgesOn = !!offer?.on && judgesWanted && source !== "knowledge";
  // Cheapest model first: each PR goes up to the next model only when the ones below didn't solve it.
  const [escalateWanted, setEscalate] = useStored<boolean>(ESCALATE_KEY, false);
  const escalateOn = escalateWanted && chosenModels.length >= 2 && source !== "knowledge";
  const [error, setError] = React.useState<string | null>(null);
  const [starting, setStarting] = React.useState(false);
  const form = React.useRef<HTMLFormElement>(null);
  const hosted = state.github.hosted; // hosted, the page runs public repositories only
  const [favorites, save] = useFavorites(state.favorites);
  const [saveProblem, setSaveProblem] = React.useState<string | null>(null);
  const onFavorite: OnFavorite = (pull, saved) => {
    setSaveProblem(null);
    void save(pull, saved).then((problem) => problem && setSaveProblem(`Couldn't save it. ${problem}`));
  };

  // What was typed: one repository to take PRs from, or links to exact pull requests.
  const pasted = React.useMemo(() => parsePasted(text), [text]);
  const pastedRepos = Object.keys(pasted.pulls);
  const mode = source === "knowledge" ? "knowledge" : source === "quick" ? "quick" : pastedRepos.length ? "pasted" : pasted.repos.length === 1 ? "repo" : pasted.repos.length ? "many" : "empty";
  const repo = mode === "repo" ? pasted.repos[0] : null;

  // The install and test commands last started with each repository come back with it. Another
  // repository's never stay behind: left empty, the run works them out.
  const [kept, setKept] = useStored<Record<string, Commands>>("pr-eval-commands", {});
  const commandsFor = (repo ?? (mode === "pasted" && pastedRepos.length === 1 ? pastedRepos[0] : "")).toLowerCase();
  const first = React.useRef(true);
  React.useEffect(() => {
    const handedNow = first.current && !!(handed.setup || handed.test);
    first.current = false;
    if (handedNow) return;
    const k = commandsFor ? kept[commandsFor] : undefined;
    setSetup(k?.setup ?? "");
    setTest(k?.test ?? "");
  }, [commandsFor]);

  // Look the repository up as it's typed: language, whether it has default commands, access.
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
  }, [repo]);

  // Commands an earlier run worked out for the repository fill the fields while they're empty.
  React.useEffect(() => {
    const saved = info?.commands;
    if (saved && !setup.trim() && !test.trim()) { setSetup(saved.setup); setTest(saved.test); }
  }, [info]);

  // Pasted PRs that can't be tasks (not merged, no tests) stay out of the run.
  const pastedPulls = Object.fromEntries(pastedRepos
    .map((r) => [r, pasted.pulls[r].filter((n) => !checked[r]?.prs?.find((p) => p.number === n)?.why)] as const)
    .filter(([, list]) => list.length));
  const checking = mode === "pasted" && pastedRepos.some((r) => !checked[r]);
  const lookups = mode === "pasted" ? pastedRepos.flatMap((r) => checked[r] ?? []) : info ? [info] : [];
  const lookupError = lookups.find((l) => l.error)?.error;
  const prs = mode === "knowledge" ? knowledge!.tasks : mode === "quick" ? state.quick.tasks : mode === "pasted" ? pullCount(pastedPulls)
    : mode === "repo" && !info?.error ? chosen.length : 0;

  // Price from a run over the same repositories when there is one: a large repository costs far more per attempt.
  const scope = (mode === "quick" ? state.quick.names ?? []
    : mode === "pasted" ? Object.keys(pastedPulls) : repo ? [repo] : [])
      .map((r) => r.toLowerCase()).sort().join(",");
  const catalog = state.models.map((m) => (mode === "knowledge"
    ? { ...m, cost_per_attempt: knowledge!.estimates?.[m.key]?.cost_per_attempt, seconds_per_attempt: knowledge!.estimates?.[m.key]?.seconds_per_attempt }
    : { ...m, ...m.by_scope?.[scope] }));
  const models = catalog.filter((m) => chosenModels.includes(m.key));
  const attempts = prs * models.length;
  const quickAtOnce = Math.min(attempts, state.quick.at_once ?? attempts);
  const priced = models.length > 0 && models.every((m) => m.cost_per_attempt != null);
  const judging = judgesOn ? offer!.cost_per_attempt * attempts : 0; // one review per attempt, its last try's
  const cost = priced ? models.reduce((s, m) => s + m.cost_per_attempt! * prs, 0) + judging : null;
  const slowest = Math.max(0, ...models.map((m) => m.seconds_per_attempt ?? 0));
  // A run takes at least its slowest attempt, however many go at once. Cheapest model first runs a PR's models one
  // after another, so at most every model's attempt in turn: an upper bound, like its cost.
  const chain = models.reduce((s, m) => s + (m.seconds_per_attempt ?? 0), 0);
  const minutes = mode === "quick" ? quickMinutes * (escalateOn ? models.length : 1)
    : mode === "knowledge" ? Math.max(2, Math.round((Math.max(slowest, (slowest * attempts) / KNOWLEDGE_AT_ONCE) + 60) / 60))
    : Math.max(1, Math.round(Math.max(escalateOn ? chain : slowest, (slowest * attempts) / 4) / 60));
  const commandsGiven = !!(setup.trim() && test.trim());
  const left = state.spend ? Math.max(0, state.spend.cap - state.spend.spent) : null;
  const over = left != null && cost != null && prs > 0 && cost > left;
  const blocked = !!state.blocked || over || !models.length || !prs || checking || !!lookupError
    || (mode === "pasted" && commandsGiven && Object.keys(pastedPulls).length > 1);

  const hint = state.blocked ? state.blocked
    : over ? `This run would cost about ${usd(cost)}, and you have ${usd(left)} left of your ${usd(state.spend!.cap)} for the last 24 hours. Choose fewer ${mode === "knowledge" ? "models" : "pull requests or models"}.`
    : !models.length ? "Choose at least one model."
    : checking ? "Checking the pull requests on GitHub."
    : lookupError ? "Pick a repository the page can read."
    : !prs ? (mode === "knowledge" ? "The knowledge-work tasks file has no tasks." : mode === "repo" ? "Choose at least one pull request." : "Name a repository or paste pull request links.")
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
        : { pulls: { [repo!]: chosen } };
    const res = await post("/api/runs", { ...which, models: chosenModels, setup, test, ...(offer && mode !== "knowledge" ? { judges: judgesOn } : {}),
      ...(escalateOn ? { escalate: true } : {}) });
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

  return (
    <form ref={form} onSubmit={start} onInput={() => setError(null)} aria-label="New run" className="layout-grid !p-0 gap-y-12">
      <div className="bt-main grid min-w-0 grid-cols-1 content-start gap-12">
        <Column heading={<Step n="01">{source === "knowledge" ? "Tasks" : "Pull requests"}</Step>}
          aside={<span className="label-mono text-muted-foreground">{source === "knowledge" && knowledge ? sampleShape(knowledge) : "Merged, with tests"}</span>}>
          {source !== "knowledge" && (
            <RadioGroup.Root value={source} onValueChange={(v) => setSource(v)} className="ev-sources" aria-label="Pull requests">
              <SourceTile value="quick" title="Quick sample" figure={plural(state.quick.tasks, "PR")}
                text={`Real fixes, features and security changes from ${state.quick.names?.join(", ") || plural(state.quick.repos, "open-source repo")}${quickMix ? `: ${quickMix}` : ""}. ${tries > 1 ? "Up to about" : "About"} ${quickMinutes} minutes.`} />
              <SourceTile value="repo" title="Your pull requests" figure="Any repo"
                text={`Use merged pull requests from a ${hosted ? "public" : "public or private"} GitHub repository.`} />
            </RadioGroup.Root>
          )}
          {saveProblem && <div role="alert" className="bt-notice error mt-3">{saveProblem}</div>}

          {source === "knowledge" && knowledge && (
            <div className="ev-panel !mt-0 bt-reveal"><KnowledgeTasks knowledge={knowledge} /></div>
          )}

          {source === "repo" && (
            <div className="ev-panel bt-reveal">
              <div className="bt-field gap-2">
                <Label htmlFor="pulls">GitHub repository or pull request URLs</Label>
                <p id="pulls-help" className="ev-small">
                  Paste a repository URL to browse its merged PRs, with a mix of security changes, fixes and features chosen for you,
                  {" "}or paste individual pull request URLs to use those PRs.
                  {" "}A PR can be a task when it is merged, changes both code and tests, and has at most
                  {" "}{(state.pr_size?.lines ?? 1000).toLocaleString()} changed lines ({(state.pr_size?.pasted_lines ?? 3000).toLocaleString()} for one you paste);
                  {" "}a greyed-out PR says which of these it misses. Models finish PRs under about 300 lines most often, so start there.
                  {hosted ? " This page runs public repositories only." : " A private repository needs a GitHub CLI login here that can read it."}
                </p>
                <textarea
                  id="pulls" value={text} onChange={(e) => setText(e.target.value)} rows={1} autoComplete="off" spellCheck={false}
                  placeholder="https://github.com/owner/repo"
                  aria-invalid={mode === "many" || !!lookupError} aria-describedby="pulls-help pulls-status"
                  className="bt-input ev-pulls"
                />
                <SourceStatus id="pulls-status" mode={mode} info={info} looking={looking} pasted={pasted} pastedRepos={pastedRepos} />
              </div>

              {(mode === "empty" || mode === "pasted") && (
                <SavedPulls favorites={mode === "pasted" ? favorites.filter((f) => !inBox(f)) : favorites} picked={inBox} onPick={pickSaved} onFavorite={onFavorite} />
              )}

              {/* Only once the lookup has read the repository, so a private one doesn't flash a chooser. */}
              {mode === "repo" && !!info?.repo && !info.error && (
                <PullChooser key={repo!} repo={repo!} chosen={chosen} onChange={setChosen} max={state.max_limit}
                  favorites={favorites} onFavorite={onFavorite} />
              )}

              {mode === "pasted" && pastedRepos.length === 1 && (
                <Button variant="outline" className="w-fit" onClick={() => setText(`https://github.com/${pastedRepos[0]}`)}>
                  Browse all merged PRs in {pastedRepos[0]}
                </Button>
              )}

              {mode === "pasted" && (
                <PastedPulls pulls={pasted.pulls} onChecked={(r, list) => setChecked((c) => (c[r] === list ? c : { ...c, [r]: list }))} onRemove={removePull}
                  favorites={favorites} onFavorite={onFavorite} />
              )}

              {(mode === "repo" || mode === "pasted") && (
                <details className="ev-details">
                  <summary>
                    <Chevron />
                    Install and test commands <span className="text-muted-foreground">(optional)</span>
                  </summary>
                  <p className="ev-small mt-3">
                    Left empty, the run works them out when it starts: a guess from the repository's files, proved on one of its
                    {" "}pull requests, and a small model that reads the output and tries again when the guess fails. What works is
                    {" "}kept for the repository's next run. Commands you give here are used as they are.
                  </p>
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
          <Column heading={<Step n="03">Start</Step>} aside={attempts > 0 && <span className="label-mono text-muted-foreground">{escalateOn ? "Up to " : ""}{plural(attempts, mode === "knowledge" ? "answer" : "attempt")}</span>}>
            <div className="ev-plan">
              <div className="ev-plan-stats">
                <PlanStat label="Estimated cost" value={<Rolling value={cost == null || !prs ? "–" : `${escalateOn ? "≤" : "≈"} ${usd(cost)}`} />}
                  tip={mode === "knowledge" ? (priced ? "From each model's cost per answer in the latest knowledge-work run. The judges' own cost is not included."
                    : "No earlier knowledge-work run to estimate from yet. Answers cost cents each.")
                    : priced ? `From each model's cost per attempt in its most recent run on these repositories, or else its most recent run${tries > 1 ? ", with the tries it's likely to take" : ""}${judgesOn ? ", and the judges' review of each attempt" : ""}.${escalateOn ? " Cheapest model first costs less: this is the most it can, if every PR went up to every model." : ""}`
                    : "No earlier run to estimate from yet."} />
                <PlanStat label="Estimated time" value={<Rolling value={models.length && prs ? `${escalateOn ? "≤" : "≈"} ${minutes} min` : "–"} />}
                  tip={mode === "knowledge" ? (slowest ? `Slowest model takes about ${dur(slowest)} per answer.` : undefined)
                    : escalateOn ? "Cheapest model first runs a PR's models one after another: this is the longest it can take, if every PR went up to every model."
                    : mode === "quick" && tries > 1 ? `${quickAtOnce < attempts ? `Up to ${quickAtOnce} attempts run` : "Every attempt starts"} at once, and one the model fails runs again: the slowest sets the end.`
                    : slowest ? `Slowest model takes about ${dur(slowest)} per attempt${tries > 1 ? ", its tries included" : ""}.` : undefined} />
              </div>
              {offer && mode !== "knowledge" && <JudgesSwitch offer={offer} on={judgesOn} onChange={(v) => { setError(null); setJudges(v); }} />}
              {mode !== "knowledge" && <EscalateSwitch on={escalateOn} can={chosenModels.length >= 2} onChange={(v) => { setError(null); setEscalate(v); }} />}
              <dl className="bt-kv ev-plan-rows">
                <PlanRow label={mode === "knowledge" ? "Tasks" : "Pull requests"}>{prs || "–"}</PlanRow>
                {tries > 1 && mode !== "knowledge" && (
                  <PlanRow label="Tries" tip="A try the model fails runs again from scratch, without seeing why it failed. The attempt is solved if any try solves it, and its cost and time include every try.">
                    Up to {tries} per attempt
                  </PlanRow>
                )}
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
                    {!attempts ? "–" : mode === "quick" ? quickAtOnce * 2 : "≤ 16"}
                  </PlanRow>
                )}
                {state.spend && (
                  <PlanRow label="Last 24 hours" tip="What your runs spent on models in the last 24 hours, judges included, out of your limit.">
                    <span>{money(state.spend.spent)} <span className="text-muted-foreground">of {money(state.spend.cap)}</span></span>
                  </PlanRow>
                )}
              </dl>
              {error && <div role="alert" className="bt-notice error animate-enter">{error}</div>}
              <Button type="submit" full chevron={!starting} disabled={!!blocked || starting}>
                {starting ? "Starting" : "Start run"}
                <Kbd className="max-sm:hidden">{MAC ? "⌘" : "Ctrl"} ↵</Kbd>
              </Button>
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

/** Put a run's pull requests, models, commands and switches in the form; it reads them when it next mounts. */
export function fillAgain(again: Again) {
  const links = Object.entries(again.pulls ?? {}).flatMap(([repo, numbers]) => numbers.map((n) => `https://github.com/${repo}/pull/${n}`));
  try {
    if (!again.knowledge) localStorage.setItem("pr-eval-source", JSON.stringify(again.quick ? "quick" : "repo"));
    if (!again.quick && !again.knowledge) localStorage.setItem("pr-eval-pulls", JSON.stringify(links.join("\n")));
    localStorage.setItem(MODELS_KEY, JSON.stringify(again.models));
    if (again.judges !== undefined) localStorage.setItem(JUDGES_KEY, JSON.stringify(again.judges));
    if (!again.knowledge) localStorage.setItem(ESCALATE_KEY, JSON.stringify(!!again.escalate));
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

function SourceTile({ value, title, figure, text }: { value: Source; title: string; figure: string; text: string }) {
  return (
    <RadioGroup.Item value={value} className="bt-lift pink ev-source">
      <span>
        <span className="top">
          <span className="label-mono">{title}</span>
        </span>
        <span className="figure">{figure}</span>
        <span className="text">{text}</span>
      </span>
    </RadioGroup.Item>
  );
}
/** What the box understood: a repository and whether it's ready, or how many pull requests. A problem is a line in
 * Black after a Dark Pink square: the page never colours its words. */
function SourceStatus({ id, mode, info, looking, pasted, pastedRepos }: {
  id: string; mode: string; info: RepoInfo | null; looking: boolean; pasted: ReturnType<typeof parsePasted>; pastedRepos: string[];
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
    else if (info?.error) body = <Bad>{info.error}</Bad>;
    else if (info?.repo) body = (
      <span className="inline-flex flex-wrap items-center gap-2">
        <Ok />
        <code className="ev-code">{info.repo}</code>
        <Badge>{info.language}</Badge>
        {info.private && <Badge variant="warn">Private</Badge>}
        <span className="text-muted-foreground">{info.commands ? "Ready: install and test commands saved from an earlier run."
          : info.defaults ? "Ready: it has default commands." : "Ready: its install and test commands are worked out when the run starts."}</span>
      </span>
    );
  } else if (pasted.unknown.length) body = <Bad>Not a repository or pull request: {pasted.unknown[0]}</Bad>;
  return <div id={id} className="text-[14px] empty:hidden" aria-live="polite">{body}</div>;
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

/** The LLM judges switch: on unless turned off, and off and disabled when no judge has a key here. The line under
 * it is the server's (which judges review, who has the final word, or why none can), or what off means. */
function JudgesSwitch({ offer, on, onChange }: { offer: JudgesOffer; on: boolean; onChange: (on: boolean) => void }) {
  const label = <span id="judges-label" className="label-xs text-muted-foreground">LLM judges</span>;
  return (
    <div className="ev-judges">
      <Tip content="The judges review each attempt beside its hidden tests: what's wrong with the change, then a verdict. Only the tests decide solved.">
        {label}
      </Tip>
      <button type="button" role="switch" className="bt-switch" aria-checked={on} aria-labelledby="judges-label"
        aria-describedby="judges-note" disabled={!offer.on} onClick={() => onChange(!on)} />
      <p id="judges-note" className="ev-small" aria-live="polite">
        {!offer.on || on ? offer.note : "Off: the hidden tests alone, and no judge is paid for."}
      </p>
    </div>
  );
}

/** Cheapest model first: off unless turned on, and only with two models or more to go up through. */
function EscalateSwitch({ on, can, onChange }: { on: boolean; can: boolean; onChange: (on: boolean) => void }) {
  return (
    <div className="ev-judges">
      <Tip content="The models go cheapest first, by what an attempt cost them in earlier runs, else by token price. Each PR gets one attempt per model, with its tries.">
        <span id="escalate-label" className="label-xs text-muted-foreground">Cheapest model first</span>
      </Tip>
      <button type="button" role="switch" className="bt-switch" aria-checked={on} aria-labelledby="escalate-label"
        aria-describedby="escalate-note" disabled={!can} onClick={() => onChange(!on)} />
      <p id="escalate-note" className="ev-small">
        Each task starts on the cheapest model you picked; only the tasks it fails move up to the next.{can ? "" : " Pick two models or more to turn it on."}
      </p>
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
