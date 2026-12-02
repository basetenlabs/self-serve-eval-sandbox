import { Chevron, External } from "@/components/brand/icons";
import * as React from "react";
import { Eyebrow, Swatch } from "@/components/brand";
import { Badge } from "@/components/ui/badge";
import { Sheet, SheetContent, SheetDescription, SheetTitle } from "@/components/ui/sheet";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { compact, day, dur, plural, usd } from "@/lib/format";
import { isKnowledge } from "@/lib/kind";
import type { Swatch as SwatchT } from "@/lib/models";
import type { EarlierTry, Model, Report, Task, Trial, Vote } from "@/lib/types";
import { cn } from "@/lib/utils";
import { taskState, type TrialsFor } from "./TasksTable";
import { TraceView } from "./TraceView";

/** One task: what the agent was asked, then each model's attempts with diffs, tests and the judge. */
export function TaskSheet({ task, report, ranked, colors, trialsFor, onClose }: {
  task: Task | null; report: Report; ranked: Model[]; colors: Record<string, SwatchT>; trialsFor: TrialsFor; onClose: () => void;
}) {
  return (
    <Sheet open={!!task} onOpenChange={(o) => !o && onClose()}>
      <SheetContent aria-describedby={undefined}>
        {task && <Body task={task} report={report} ranked={ranked} colors={colors} trialsFor={trialsFor} />}
      </SheetContent>
    </Sheet>
  );
}

function Body({ task: t, report, ranked, colors, trialsFor }: { task: Task; report: Report; ranked: Model[]; colors: Record<string, SwatchT>; trialsFor: TrialsFor }) {
  if (isKnowledge(report.run)) return <KnowledgeBody task={t} report={report} ranked={ranked} colors={colors} trialsFor={trialsFor} />;
  const scope = !t.test_scope ? "the PR's tests" : t.test_scope.startsWith("the ") ? t.test_scope : `the ${t.test_scope}`;
  const unsolved = taskState(t, ranked, trialsFor).unsolved;
  return (
    <>
      <div className="border-b border-lightGrey2 px-6 pt-6 pb-5 pr-16">
        <Eyebrow parts={[`${t.repo} #${t.pr ?? ""}`, t.language, t.size && `${t.size}${t.lines_changed ? `, ${t.lines_changed} lines in ${t.files_changed} files` : ""}`, t.merged_at && `Merged ${day(t.merged_at)}`]} />
        <SheetTitle className="mt-3 text-[24px] leading-[1.3] font-normal tracking-[-0.01em]">{t.title}</SheetTitle>
        <SheetDescription className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[14px] text-muted-foreground">
          <span>Graded with {scope}{!report.run.judge ? "" : `${report.run.judge.review ? ", reviewed by" : ", then"} ${(report.run.judge.panel?.length ?? 1) > 1 ? "a panel of judges" : "the judge"}`}.</span>
          {t.url && (
            <a href={t.url} target="_blank" rel="noopener" className="bt-link text-black">
              Merged PR <External />
            </a>
          )}
        </SheetDescription>
      </div>
      <div className="flex-1 overflow-y-auto px-6 py-6">
        <details className="ev-details mb-6 bg-lightGrey1 px-4 py-3">
          <summary>
            <Chevron /> What the agent was asked to do
          </summary>
          <pre className="mt-3 max-h-80 overflow-auto font-sans text-[14px] leading-relaxed whitespace-pre-wrap">{t.instruction || ""}</pre>
        </details>
        {unsolved && (
          <div className="bt-notice warning mb-6 block">
            <span className="label-mono mr-2">No model solved this</span>
            Check the task before blaming the models: PR tests sometimes assert details, such as an exact error message, that the request never states.
          </div>
        )}
        <div className="grid grid-cols-[minmax(0,1fr)] gap-6">
          {ranked.flatMap((m) => trialsFor(t.id, m.key).map((r) => (
            <Attempt key={`${m.key}-${r.attempt}`} t={t} r={r} m={m} swatch={colors[m.key]} runId={report.run.run_id} />
          )))}
        </div>
      </div>
    </>
  );
}

function KnowledgeBody({ task: t, report, ranked, colors, trialsFor }: { task: Task; report: Report; ranked: Model[]; colors: Record<string, SwatchT>; trialsFor: TrialsFor }) {
  const unsolved = taskState(t, ranked, trialsFor).unsolved;
  const documents = t.documents ?? [], checklist = t.checklist ?? [];
  const panel = (report.run.judge?.panel?.length ?? 1) > 1;
  return (
    <>
      <div className="border-b border-lightGrey2 px-6 pt-6 pb-5 pr-16">
        <Eyebrow parts={[t.category, plural(documents.length, "document"), plural(checklist.length, "checklist point")]} />
        <SheetTitle className="mt-3 text-[24px] leading-[1.3] font-normal tracking-[-0.01em]">{t.title}</SheetTitle>
        <SheetDescription className="mt-2 text-[14px] text-muted-foreground">
          Graded by {panel ? "a panel of judges" : "the judge"} against the checklist below. Solved means every point is met and nothing is wrong or made up.
        </SheetDescription>
      </div>
      <div className="flex-1 overflow-y-auto px-6 py-6">
        <section className="mb-6 bg-lightGrey1 px-4 py-3" aria-label="The request">
          <div className="label-xs text-muted-foreground">The request</div>
          <p className="mt-2 text-[14px] leading-relaxed whitespace-pre-wrap">{t.instruction || ""}</p>
        </section>
        {documents.length > 0 && (
          <details className="ev-details mb-6">
            <summary><Chevron /> {plural(documents.length, "document")} the model read</summary>
            <div className="mt-3 grid gap-3">
              {documents.map((d) => (
                <div key={d.name} className="column-rule pt-2">
                  <div className="label-mono text-foreground">{d.name}</div>
                  <pre className="mt-2 max-h-72 overflow-auto font-sans text-[14px] leading-relaxed whitespace-pre-wrap text-body">{d.text}</pre>
                </div>
              ))}
            </div>
          </details>
        )}
        <section className="mb-6" aria-label="Checklist">
          <div className="label-xs text-muted-foreground">What the judges check</div>
          <ol className="mt-2 grid gap-px bg-lightGrey2">
            {checklist.map((c, i) => (
              <li key={i} className="flex gap-3 bg-background py-2 text-[14px] leading-snug">
                <span className="num w-6 shrink-0 font-mono text-[12px] text-muted-foreground">{String(i + 1).padStart(2, "0")}</span>
                <span>{c}</span>
              </li>
            ))}
          </ol>
        </section>
        {unsolved && (
          <div className="bt-notice warning mb-6 block">
            <span className="label-mono mr-2">No model solved this</span>
            Check the checklist before blaming the models: a point may ask for something the documents don't settle.
          </div>
        )}
        <div className="grid grid-cols-[minmax(0,1fr)] gap-6">
          {ranked.flatMap((m) => trialsFor(t.id, m.key).map((r) => (
            <Answer key={`${m.key}-${r.attempt}`} r={r} m={m} swatch={colors[m.key]} many={(report.run.attempts || 1) > 1} />
          )))}
        </div>
      </div>
    </>
  );
}

function Answer({ r, m, swatch, many }: { r: Trial; m: Model; swatch?: SwatchT; many: boolean }) {
  const a = r.agent ?? {};
  const notScored = r.outcome === "invalid";
  const o = OUTCOME[r.outcome];
  return (
    <article className="column-rule">
      <header className="flex flex-wrap items-center gap-x-4 gap-y-2 pt-3 pb-3">
        <span className="inline-flex items-center gap-2 text-[16px] font-medium"><Swatch swatch={swatch} size={12} />{m.label}</span>
        {many && <span className="label-mono text-muted-foreground">Answer {r.attempt}</span>}
        <Badge variant={o.variant} style={r.outcome === "solved" && swatch ? { background: swatch.fill, color: swatch.ink } : undefined}>{o.label}</Badge>
        <span className="ml-auto flex flex-wrap gap-x-4 font-mono text-[12px] text-muted-foreground">
          <span>{usd(a.cost_usd)}</span>
          <span>{dur(a.seconds)}{a.api_retries ? ` · ${plural(a.api_retries, "retry", "retries")}` : ""}</span>
          <span>{compact(a.tokens?.input)} in · {compact(a.tokens?.output)} out</span>
        </span>
      </header>
      <dl className="mb-3 grid gap-px bg-lightGrey2">
        {notScored && (
          <div className="grid gap-1 bg-background py-2 sm:grid-cols-[9rem_1fr] sm:gap-4">
            <dt className="label-xs pt-0.5 text-muted-foreground">Why not scored</dt>
            <dd className="text-[13.5px] leading-snug [overflow-wrap:anywhere]">{r.cause || r.invalid_reason || "unknown"}</dd>
          </div>
        )}
        {r.judge && (
          <div className="grid gap-1 bg-background py-2 sm:grid-cols-[9rem_1fr] sm:gap-4">
            <dt className="label-xs pt-0.5 text-muted-foreground">{(r.judge.panel?.length ?? 1) > 1 ? "Judges" : "Judge"}</dt>
            <dd className="text-[13.5px] leading-snug [overflow-wrap:anywhere]">{r.judge.error ? `Error: ${r.judge.error}` : <Verdicts judge={r.judge} />}</dd>
          </div>
        )}
      </dl>
      <div className="label-xs mb-2 text-muted-foreground">{notScored && !a.final_message ? "Log" : "The answer"}</div>
      {a.final_message?.trim()
        ? <div className="max-h-[520px] overflow-auto bg-lightGrey1 px-4 py-3 text-[14px] leading-relaxed whitespace-pre-wrap [overflow-wrap:anywhere]">{a.final_message}</div>
        : <Code text={r.log} diff={false} empty="No answer was kept." />}
    </article>
  );
}

const OUTCOME = {
  solved: { label: "Solved", variant: "solid" as const },
  failed: { label: "Not solved", variant: "default" as const },
  invalid: { label: "Not scored", variant: "warn" as const },
};

function Attempt({ t, r, m, swatch, runId }: { t: Task; r: Trial; m: Model; swatch?: SwatchT; runId: string }) {
  const a = r.agent ?? {};
  const notScored = r.outcome === "invalid";
  const [view, setView] = React.useState(notScored ? "log" : "diff");
  const tools = a.tool_calls ? Object.entries(a.tool_calls).sort((x, y) => y[1] - x[1]).map(([k, v]) => `${k} ${v}`).join(", ") :"";
  const setAside = (r.tests?.set_aside ?? []).filter((f) => !CACHE.test(f));
  const patch = React.useMemo(() => withoutCaches(r.patch), [r.patch]);
  const views = [
    // A not-scored attempt opens on the log that shows why.
    ...(notScored ? [{ key: "log", label: "Log", text: r.log }] : []),
    { key: "diff", label: "Agent's diff", text: patch.text },
    { key: "trace", label: "Trace", text: null },
    { key: "merged", label: "Merged diff", text: t.reference_patch },
    { key: "tests", label: "Test output", text: r.verifier_tail },
    { key: "message", label: "Last message", text: a.final_message },
  ];
  const rows: [string, React.ReactNode][] = [];
  if (notScored) rows.push(["Why not scored", r.cause || r.invalid_reason || "unknown"]);
  if (r.earlier_tries?.length) rows.push(["Tries", <Tries r={r} earlier={r.earlier_tries} />]);
  if (a.timed_out) rows.push(["Time limit", `Stopped at ${dur(a.seconds)}; graded on what it had changed by then.`]);
  if (r.tests) rows.push(["Hidden tests", <Lead word={r.tests.passed ? "Passed" : "Failed"} rest={`${r.tests.summary ? ` · ${r.tests.summary}` : ""}${setAside.length ? ` · on the agent's code alone, its edits to ${plural(setAside.length, "test file")} set aside` : ""}`} />]);
  if (r.judge) rows.push([(r.judge.panel?.length ?? 1) > 1 ? "Judges" : "Judge", r.judge.error ? `Error: ${r.judge.error}` : <Verdicts judge={r.judge} />]);
  // The file count of an older run's diff counts its cache files too, so it's left out there.
  if (r.diff) rows.push(["Change", `${patch.hidden ? "" : `${plural(r.diff.files, "file")}, `}+${r.diff.added} −${r.diff.removed}${tools ? ` · tools: ${tools}` : ""}`]);
  const o = OUTCOME[r.outcome];
  return (
    <article className="column-rule">
      <header className="flex flex-wrap items-center gap-x-4 gap-y-2 pt-3 pb-3">
        <span className="inline-flex items-center gap-2 text-[16px] font-medium"><Swatch swatch={swatch} size={12} />{m.label}</span>
        <span className="label-mono text-muted-foreground">Attempt {r.attempt}{(r.try ?? 1) > 1 ? ` · try ${r.try}` : ""}</span>
        <Badge variant={o.variant} style={r.outcome === "solved" && swatch ? { background: swatch.fill, color: swatch.ink } : undefined}>{o.label}</Badge>
        <span className="ml-auto flex flex-wrap gap-x-4 font-mono text-[12px] text-muted-foreground">
          <span title={a.cost_source?.startsWith("rebuilt") ? "Stopped at the time limit; cost rebuilt from the agent's log" : undefined}>
            {a.cost_source === "rebuilt-partial" ? "≥ " : ""}{usd(a.cost_usd)}
          </span>
          <span title={a.retry_wait_seconds ? `${dur(a.seconds)} including ${dur(a.retry_wait_seconds)} waiting on provider retries` : undefined}>
            {dur(a.working_seconds ?? a.seconds)}{a.api_retries ? ` (+${dur(a.retry_wait_seconds)} waits)` : ""}
          </span>
          {a.num_turns != null && <span>{a.num_turns} turns</span>}
          <span>{compact(a.tokens?.output)} out</span>
        </span>
      </header>
      {rows.length > 0 && (
        <dl className="mb-3 grid gap-px bg-lightGrey2">
          {rows.map(([k, v]) => (
            <div key={k} className="grid gap-1 bg-background py-2 sm:grid-cols-[9rem_1fr] sm:gap-4">
              <dt className="label-xs pt-0.5 text-muted-foreground">{k}</dt>
              <dd className="text-[13.5px] leading-snug [overflow-wrap:anywhere]">{v}</dd>
            </div>
          ))}
        </dl>
      )}
      <Tabs value={view} onValueChange={setView}>
        <TabsList className="gap-5">
          {views.map((v) => <TabsTrigger key={v.key} value={v.key} className="h-9 text-[12px]">{v.label}</TabsTrigger>)}
        </TabsList>
        {views.map((v) => (
          <TabsContent key={v.key} value={v.key} className="mt-2">
            {v.key === "trace" ? <TraceView runId={runId} trial={r.trial} active={view === "trace"} />
              : <Code text={v.text} diff={v.key === "diff" || v.key === "merged"}
                  empty={v.key === "log" ? "No log was kept for this attempt."
                    : v.key === "diff" && patch.hidden ? "This older run saved cache files in place of the change. The trace shows the agent's edits." : undefined} />}
          </TabsContent>
        ))}
      </Tabs>
    </article>
  );
}

/** Which try ended the attempt and what all of them cost, then each try the model failed before it.
 *  The figures in the attempt's header, its diff and its trace are the last try's. */
function Tries({ r, earlier }: { r: Trial; earlier: EarlierTry[] }) {
  const agents = [...earlier.map((e) => e.agent ?? {}), r.agent ?? {}];
  const cost = agents.every((a) => a.cost_usd != null) ? agents.reduce((s, a) => s + a.cost_usd!, 0) : null;
  const seconds = agents.reduce((s, a) => s + (a.working_seconds ?? a.seconds ?? 0), 0);
  const word = r.outcome === "solved" ? `Solved on try ${r.try}` : r.outcome === "failed" ? `Not solved in ${r.try} tries` : `Try ${r.try} not scored`;
  return (
    <>
      <Lead word={word} rest={` · ${usd(cost)} and ${dur(seconds)} over every try`} />
      <ul className="mt-2 grid gap-1.5 border-l border-lightGrey2 pl-3 text-[14px] leading-snug" aria-label="Earlier tries">
        {earlier.map((e) => (
          <li key={e.try} className="text-muted-foreground">
            <span className="text-foreground">Try {e.try}</span>
            {" · "}{e.tests?.passed ? `tests passed, judges said no${e.judge?.reason ? `: ${e.judge.reason}` : ""}` : `tests failed${e.tests?.summary ? ` (${e.tests.summary})` : ""}`}
            {e.agent?.timed_out ? " · hit the time limit" : ""}
            {" · "}{usd(e.agent?.cost_usd)} · {dur(e.agent?.working_seconds ?? e.agent?.seconds)}
          </li>
        ))}
      </ul>
    </>
  );
}

/** The final verdict with the chair's overview and the problems found, then each judge's own vote. */
function Verdicts({ judge: j }: { judge: NonNullable<Trial["judge"]> }) {
  const votes: Vote[] = (j.panel?.length ?? 0) > 1 ? j.panel! : [];
  return (
    <>
      <Lead word={j.verdict === "pass" ? "Pass" : "Fail"} rest={j.reason ? ` · ${j.reason}` : ""} />
      {j.chair?.label && <span className="text-muted-foreground"> ({j.chair.label}, chair)</span>}
      {(j.problems?.length ?? 0) > 0 && (
        <ul className="mt-2 grid list-disc gap-1 pl-5 text-[14px] leading-snug" aria-label="Problems the judges found">
          {j.problems!.map((p, i) => <li key={i}>{p}</li>)}
        </ul>
      )}
      {votes.length > 0 && (
        <ul className="mt-2 grid gap-1.5 border-l border-lightGrey2 pl-3 text-[14px] leading-snug" aria-label="Each judge's vote">
          {votes.map((v, i) => (
            <li key={i} className="grid grid-cols-[3.75rem_minmax(0,1fr)] gap-2">
              <span className={cn("label-xs pt-px", v.verdict === "pass" ? "text-foreground" : "text-muted-foreground")}>
                {v.error ? "No vote" : v.verdict === "pass" ? "Pass" : "Fail"}
              </span>
              <span className="text-muted-foreground"><span className="text-foreground">{v.label}</span> · {v.error ? `didn't answer: ${v.error}` : v.reason}</span>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

/** A verdict word the eye can find down a column of attempts, then the details. */
function Lead({ word, rest }: { word: string; rest: string }) {
  return <><span className="font-medium">{word}</span>{rest}</>;
}

// Runs from before the runner left caches out of the agent's diff carry every .pyc its test runs
// wrote (runner.CACHES), burying the change under binary patches and inflating the set-aside tests.
const CACHE = /(^|\/)(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache)\/|\.py[co]$/;

/** The agent's diff without cache files, and how many files that took out. */
function withoutCaches(patch?: string | null) {
  if (!patch) return { text: patch, hidden: 0 };
  const files = patch.split(/^(?=diff --git )/m);
  const kept = files.filter((f) => !CACHE.test(/^diff --git a\/(\S+)/.exec(f)?.[1] ?? ""));
  return { text: kept.join(""), hidden: files.length - kept.length };
}

function Code({ text, diff, empty }: { text?: string | null; diff: boolean; empty?: string }) {
  if (!text?.trim()) {
    return empty ? <div className="placeholder-cell px-4 py-6 text-center text-[14px] text-muted-foreground">{empty}</div>
      : <div className="placeholder-cell px-4 py-6 text-center label-mono text-muted-foreground">Empty</div>;
  }
  const lines = text.split("\n");
  return (
    <pre className="max-h-[460px] overflow-auto bg-code py-2 font-mono text-[12px] leading-[1.6]">
      {lines.map((line, i) => {
        const kind = !diff ? "" : line.startsWith("diff --git") ? "file" : line.startsWith("@@") ? "hunk"
          : line.startsWith("+") && !line.startsWith("+++") ? "add" : line.startsWith("-") && !line.startsWith("---") ? "del" : "";
        return (
          <span key={i} className={cn("block min-w-max px-4",
            kind === "add" && "bg-diff-add", kind === "del" && "bg-diff-del",
            kind === "file" && "mt-2 bg-node font-medium first:mt-0", kind === "hunk" && "text-muted-foreground")}>
            {line || " "}
          </span>
        );
      })}
    </pre>
  );
}
