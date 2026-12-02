import { dur, elapsed, harness, pct, usd } from "@/lib/format";
import type { Model, Report } from "@/lib/types";

/** The ranking as a Markdown table, for pasting into a doc or a PR. */
export function benchMarkdown(report: Report, ranked: Model[]): string {
  const S = report.summary, run = report.run;
  const repos = new Set(report.tasks.map((t) => t.repo)).size;
  const multi = (run.attempts || 1) > 1;
  const tries = run.tries ?? 1;
  const cols = ["Model", "Solved / pass rate", ...(multi ? [`Solved in ${run.attempts} attempts (pass@${run.attempts})`] : []),
    "Time per task (median)", "Total wall clock", "Cost per solved task"];
  const rows = ranked.map((m) => {
    const s = S[m.key];
    return [m.model ? `${m.label} (\`${m.model}\`)` : m.label, `${s.solved}/${s.valid} ${pct(s.pass_at_1)}`,
      ...(multi ? [`${s.tasks_solved}/${s.tasks} ${s.tasks ? pct(s.tasks_solved / s.tasks) : "–"}`] : []),
      dur(s.median_seconds), elapsed(s.timing?.elapsed_seconds), usd(s.cost_per_solved)];
  });
  return [
    `| ${cols.join(" | ")} |`,
    `| ${cols.map(() => "----").join(" | ")} |`,
    ...rows.map((r) => `| ${r.join(" | ")} |`),
    "",
    run.kind === "knowledge"
      ? `Knowledge work: ${report.tasks.length} written requests with their documents, ${run.attempts} answer(s) each through each model's API, ` +
        "graded by judges against each task's checklist. Time per task: median per answer. Total wall clock: start to last result. " +
        "Cost: the models' cost for all valid answers / solved answers (the judges' cost is not included)."
      : `${harness(run)}, ${report.tasks.length} merged PRs from ${repos} ${repos === 1 ? "repo" : "repos"}, ` +
        `${run.attempts} attempt(s) each${tries > 1 ? `, up to ${tries} tries per attempt (a failed try runs again from scratch; solved if any try solves it)` : ""}. ` +
        `Time per task: median agent time${tries > 1 ? " over every try" : ""}. Total wall clock: start to last result, ` +
        `leaving out time the run sat stopped before a resume. Cost: all valid attempts${tries > 1 ? ", every try," : ""} / solved attempts.`,
  ].join("\n").replace(/ {2,}/g, " ");
}
