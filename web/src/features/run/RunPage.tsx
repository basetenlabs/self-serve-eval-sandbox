import * as React from "react";
import { Empty, Eyebrow, isActive, LiveDot, PhaseBadge, Surface } from "@/components/brand";
import { Back, Chevron, External } from "@/components/brand/icons";
import { Confirm } from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Tip } from "@/components/ui/tooltip";
import { fillAgain } from "@/features/home/NewRun";
import { Results, TaskDrawer, Tasks } from "@/features/report/ReportView";
import { post, useReport } from "@/lib/api";
import { commandsSource } from "@/lib/commands";
import { plural, when } from "@/lib/format";
import { href, type Route } from "@/lib/hooks";
import { escalationHeadline, inLadder, labelsOf } from "@/lib/escalation";
import { ordered, palette } from "@/lib/models";
import { isKnowledge } from "@/lib/kind";
import { pipeline } from "@/lib/stages";
import { takeaway } from "@/lib/stats";
import type { AppState, Run } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useReportView } from "@/lib/view";
import { LivePanel } from "./LivePanel";
import { Pipeline } from "./Pipeline";

export function RunPage({ id, tab, task, state, go, hurry }: {
  id: string; tab?: string; task?: string; state: AppState | null; go: (r: Route, replace?: boolean) => void; hurry: () => void;
}) {
  const run = state?.runs.find((r) => r.id === id);
  // report.json is rewritten as attempts finish; fetch it again whenever the count moves.
  const version = run ? `${run.progress.done}|${run.phase}|${run.report}` : null;
  const { report } = useReport(run?.report ? id : null, version);
  // The results tab's Simple or Detailed view, shared with the standalone report.
  const [view, setView] = useReportView();

  if (!state) return <Surface><div className="bt-skeleton h-96" aria-busy /></Surface>;
  if (!run) {
    return (
      <Surface>
        <Empty title="Run not found">
          No run called <code className="ev-code">{id}</code>.
          <div className="mt-4"><Button variant="outline" onClick={() => go({ page: "home" })}>All runs</Button></div>
        </Empty>
      </Surface>
    );
  }

  const active = isActive(run.phase);
  const current = tab === "results" || tab === "tasks" || tab === "board" ? tab : active || !run.report ? "board" : "results";
  const models = inLadder(run.models, run.ladder); // cheapest first on an escalation run
  const colors = palette(models);
  // An open task lives in the address, so a link can point straight at one attempt's trace.
  const open = (taskId: string | null) => go({ page: "run", id, tab: current, task: taskId ?? undefined }, true);
  const finished = report ? new Set(report.trials.map((t) => t.task_id)) : null;
  // The headline: the paired verdict, with its cost line under it.
  const t = report?.trials.length ? takeaway(ordered(report.models), report.summary, report) : null;
  // Cheapest model first: what the cheapest solved, how many the ones above it took, and what that saved.
  const climbed = report?.trials.length && report.escalation ? escalationHeadline(report.escalation, labelsOf(report.models)) : null;
  const lines = climbed ?? (t?.verdict ? { head: t.verdict.head, cost: t.verdict.cost } : null);
  const sentence = t && isKnowledge(report?.run)
    ? <>{t.headline}{t.subline && <span className="mt-2 block text-[16px] text-body">
      {t.subline.split(/(?<=\.)\s+/).map((s, i) => <span key={i} className="mr-[0.3em] inline-block">{s}</span>)}</span>}</>
    : lines
      ? <>{lines.head}{lines.cost && <span className="mt-2 block text-[16px] text-body">{lines.cost}</span>}</>
      : t?.sentence ?? null;
  const board = <TabsTrigger value="board">{active ? "Live" : "Board"}</TabsTrigger>;
  const results = <TabsTrigger value="results" disabled={!run.report}>Results</TabsTrigger>;
  return (
    // One surface: a run is one page, so no texture band splits its header, steps and views.
    <Surface className="ev-run">
      <RunHeader run={run} state={state} sentence={sentence} hurry={hurry} go={go} />
      <section aria-label="Run steps">
        <Pipeline run={run} />
        <RunNotes run={run} />
      </section>
      <div>
        <Tabs value={current} onValueChange={(v) => go({ page: "run", id, tab: v }, true)}>
          <TabsList aria-label="Run views" className="mb-10">
            {/* A finished run opens on its results, so they come first; a live run leads with the board. */}
            {!active && run.report ? <>{results}{board}</> : <>{board}{results}</>}
            <TabsTrigger value="tasks" disabled={!run.report}>Tasks{report ? <span className="count">{report.tasks.length}</span> : null}</TabsTrigger>
          </TabsList>
          <TabsContent value="board">
            <LivePanel run={run} models={models} colors={colors} onOpen={finished ? (t) => finished.has(t) && open(t) : undefined} />
            {report && current === "board" && <TaskDrawer report={report} taskId={task ?? null} onClose={() => open(null)} />}
          </TabsContent>
          <TabsContent value="results">
            {report ? <Results report={report} onOpen={open} view={view} onView={setView} /> : <Loading />}
            {report && current === "results" && <TaskDrawer report={report} taskId={task ?? null} onClose={() => open(null)} />}
          </TabsContent>
          <TabsContent value="tasks">{report ? <Tasks report={report} openId={task ?? null} onOpen={open} /> : <Loading />}</TabsContent>
        </Tabs>
      </div>
    </Surface>
  );
}

function RunHeader({ run, state, sentence, hurry, go }: {
  run: Run; state: AppState; sentence: React.ReactNode; hurry: () => void; go: (r: Route) => void;
}) {
  const [message, setMessage] = React.useState<{ tone: "error" | "success"; text: string } | null>(null);
  const [stopping, setStopping] = React.useState(false);
  const active = isActive(run.phase);
  React.useEffect(() => { if (!active) setStopping(false); }, [active]);
  const stop = async () => {
    setStopping(true);
    setMessage(null);
    const res = await post(`/api/runs/${encodeURIComponent(run.id)}/stop`);
    if (res.error) { setStopping(false); setMessage({ tone: "error", text: `Couldn't stop the run. ${res.error}` }); }
    hurry();
  };
  const resume = async () => {
    const res = await post(`/api/runs/${encodeURIComponent(run.id)}/resume`);
    setMessage(res.error ? { tone: "error", text: `Couldn't resume. ${res.error}` } : { tone: "success", text: `Resumed: unfinished ${isKnowledge(run) ? "answers" : "attempts"} run again.` });
    hurry();
  };
  const again = () => {
    fillAgain(run.again!);
    go({ page: "home" });
    requestAnimationFrame(() => document.getElementById("new-run")?.scrollIntoView());
  };
  const vs = run.ladder?.length ? `Cheapest first: ${inLadder(run.models, run.ladder).map((m) => m.label).join(" → ")}`
    : ordered(run.models).map((m) => m.label).join(" vs ");
  const knowledge = isKnowledge(run);
  const reportUrl = run.report ? `/${run.report.replace(/^\//, "")}` : null;
  return (
    <header>
      <a href={href({ page: "home" })} className="bt-link text-darkGrey2">
        <span className="chevron"><Back /></span>All runs
      </a>
      <div className="mt-6 flex flex-col gap-6 lg:flex-row lg:items-start lg:justify-between lg:gap-10">
        <div className="min-w-0 max-w-[860px] lg:flex-1">
          <Eyebrow parts={[run.tasks ? plural(run.tasks, knowledge ? "task" : "PR") : null, vs,
            knowledge ? "Judges vs checklist" : run.judged === false ? "Hidden tests only" : "Hidden tests + judges", when(run.started), run.owner ? `By ${run.owner}` : null]} />
          <div className="mt-4 flex flex-wrap items-center gap-3">
            <h1 className="ev-title">{run.title}</h1>
            <PhaseBadge phase={run.phase} step={run.step} className="mt-1" />
          </div>
          {/* A live run says what it's doing; its takeaway so far, once attempts finish, sits under that. */}
          {active && (
            <p className={cn("mt-4 flex max-w-[60ch] items-baseline gap-3 leading-snug text-balance",
              sentence ? "text-[16px] text-body" : "text-[20px] tracking-[-0.01em]")} aria-live="polite">
              <LiveDot className="-translate-y-0.5" />
              <span>{now(run)}</span>
            </p>
          )}
          {sentence && <p className={cn("max-w-[46ch] text-[24px] leading-[1.3] tracking-[-0.01em] text-balance", active ? "mt-2" : "mt-4")}>{sentence}</p>}
        </div>
        <div className="flex flex-wrap items-center gap-3">
          {active && !run.read_only && (
            <Confirm
              title="Stop this run?"
              description={knowledge ? "Answers in progress end. Finished answers stay, and Resume picks up where it left off."
                : "Attempts in progress end and their sandboxes are deleted. Finished results stay, and Resume picks up where it left off."}
              action="Stop run"
              cancel="Keep running"
              onConfirm={stop}
              trigger={<Button variant="danger" disabled={stopping}>{stopping ? "Stopping" : "Stop"}</Button>}
            />
          )}
          {run.resumable && !run.read_only && (
            <Button variant="outline" onClick={resume} disabled={!!state.blocked}>Resume</Button>
          )}
          {!active && run.again && (
            <Tip content={`A new run on the same ${knowledge ? "tasks" : "pull requests"} and models. Add a model before you start.`}>
              <Button variant="outline" onClick={again}>Run again</Button>
            </Tip>
          )}
          {reportUrl && (
            <Button asChild>
              <a href={reportUrl} target="_blank" rel="noopener">Shareable report<External /></a>
            </Button>
          )}
        </div>
      </div>
      {message && <div role={message.tone === "error" ? "alert" : "status"} className={cn("bt-notice mt-6", message.tone)}>{message.text}</div>}
    </header>
  );
}

/** What a live run is doing right now, in one sentence. */
function now(run: Run): string {
  const step = pipeline(run).find((s) => s.state === "now")?.key;
  const { done, total } = run.progress;
  const sofar = total ? ` ${done} of ${total} ${isKnowledge(run) ? "answers" : "attempts"} finished.` : "";
  if (run.step === "commands" && run.detail) return run.detail.replace(/\.?$/, ".");
  if (isKnowledge(run)) {
    if (step === "find") return "Loading the tasks and their documents.";
    if (step === "code") return `Models answering, one API call each.${sofar}`;
    if (step === "grade") return `The judges are grading each answer against its checklist.${sofar}`;
  }
  if (step === "find") return "Finding merged pull requests that came with tests.";
  if (step === "check") return "Checking that each pull request's tests fail before the fix and pass after.";
  if (step === "code") return `Models coding, each attempt in its own sandbox.${sofar}`;
  if (step === "grade") return `Grading with the hidden tests${run.judged === false ? "" : ", then the judges"}.${sofar}`;
  return `${run.detail ? run.detail.replace(/\.?$/, ".") : "Starting."}${sofar}`;
}

/** Why a run stopped, what was left out and the log's tail when something broke. */
function RunNotes({ run }: { run: Run }) {
  const p = run.progress, k = run.checking;
  const knowledge = isKnowledge(run), unit = knowledge ? "answer" : "attempt";
  let line: string | null = null;
  if (run.phase === "stopped") line = `Stopped${p.total ? ` with ${p.done} of ${p.total} ${unit}s finished` : ""}.${run.read_only ? "" : " Resume to carry on where it left off."}`;
  else if (run.phase === "done" && run.resumable) line = `${plural(run.lost, unit)} ${run.lost === 1 ? "was" : "were"} lost to ${knowledge ? "provider or judge" : "sandbox, setup or provider"} problems, not the models.${run.read_only ? "" : ` Resume runs ${run.lost === 1 ? "it" : "them"} again.`}`;
  // While a repository's commands are worked out, the Setup panel on the board says what's happening.
  else if ((run.phase === "collecting" && run.step !== "commands") || run.phase === "failed" || (run.phase === "checking" && !k.total)) line = run.detail;
  const used = Object.entries(run.commands ?? {});
  if (!line && !run.left_out.length && !run.note && !run.log && !used.length) return null;
  return (
    <div className="mt-8 border-t border-lightGrey2">
      {line && <Note label={run.phase === "failed" ? "Failed" : "Status"}>{line}</Note>}
      {run.note && <Note label="Note">{run.note}</Note>}
      {used.length > 0 && (
        <Note label="Commands">
          <div className="grid gap-3">
            {used.map(([repo, c]) => (
              <div key={repo} className="grid gap-1">
                <span>{used.length > 1 ? `${repo}: ` : ""}{commandsSource(c)}</span>
                <span className="label-xs text-muted-foreground">Install</span>
                <code className="ev-code break-all">{c.setup}</code>
                <span className="label-xs text-muted-foreground">Test</span>
                <code className="ev-code break-all">{c.test}</code>
              </div>
            ))}
          </div>
        </Note>
      )}
      {run.left_out.length > 0 && (
        <Note label="Left out">
          <details className="ev-details">
            <summary>
              <Chevron />
              {plural(run.left_out.length, "PR")} failed the check (setup, not the models)
            </summary>
            <ul className="mt-3 grid gap-1 pl-4 text-[14px]">
              {run.left_out.map((t) => <li key={t.id}><span className="ev-code">#{t.pr}</span> {t.why}</li>)}
            </ul>
          </details>
        </Note>
      )}
      {run.log && (
        <Note label="Log">
          <details className="ev-details" open={run.phase === "failed"}>
            <summary>
              <Chevron />Last lines of the run's log
            </summary>
            <pre className="ev-terminal mt-3 max-h-72">{run.log}</pre>
          </details>
        </Note>
      )}
    </div>
  );
}

function Note({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex flex-col gap-1 border-b border-lightGrey2 py-3 sm:flex-row sm:gap-4">
      <span className="label-xs w-24 shrink-0 pt-1 text-black">{label}</span>
      <div className="min-w-0 flex-1 text-[14px] text-body">{children}</div>
    </div>
  );
}

function Loading() {
  return <div className="grid gap-6" aria-busy>{[180, 260, 200].map((h, i) => <div key={i} className="bt-skeleton" style={{ height: h }} />)}</div>;
}
