import { Chevron } from "@/components/brand/icons";
import { plural } from "@/lib/format";
import type { AppState } from "@/lib/types";

type Knowledge = NonNullable<AppState["knowledge"]>;
type Item = NonNullable<Knowledge["items"]>[number];

/** How every knowledge-work task is graded, in three short facts. */
const FACTS: [string, string][] = [
  ["The model gets", "A written request and the documents it needs, like a policy, a contract or meeting notes."],
  ["It answers", "Once, through its own API, with no tools and no web access."],
  ["Solved when", "The judges find every point on the task's checklist met and nothing made up."],
];

const itemsOf = (k: Knowledge): Item[] => k.items ?? k.titles.map((title) => ({ id: title, title, category: "" }));

/** The tasks grouped by subject, in the order the sample lists them, numbered across the whole sample. */
function bySubject(items: Item[]): [string, { t: Item; n: number }[]][] {
  const groups = new Map<string, { t: Item; n: number }[]>();
  items.forEach((t, i) => groups.set(t.category, [...(groups.get(t.category) ?? []), { t, n: i + 1 }]));
  return [...groups];
}

/** "5 subjects · 2 tasks each" when every subject has as many tasks, else the task count. */
export function sampleShape(k: Knowledge): string {
  const groups = bySubject(itemsOf(k)), sizes = new Set(groups.map(([, g]) => g.length));
  return groups.length > 1 && sizes.size === 1 && groups[0][0]
    ? `${plural(groups.length, "subject")} · ${groups[0][1].length} tasks each` : plural(k.tasks, "task");
}

/** The knowledge-work sample on the form: how a task is graded, then every task by subject, each opening to its request,
 *  the documents that come with it and what the judges check. */
export function KnowledgeTasks({ knowledge }: { knowledge: Knowledge }) {
  return (
    <div className="grid gap-6">
      <dl className="ev-kfacts">
        {FACTS.map(([term, text]) => <div key={term}><dt className="label-xs">{term}</dt><dd>{text}</dd></div>)}
      </dl>
      <ol className="ev-subjects" aria-label="Knowledge-work tasks by subject">
        {bySubject(itemsOf(knowledge)).map(([subject, tasks]) => (
          <li key={subject || "tasks"} className="ev-subject">
            <h3 className="label-mono">{subject || "Tasks"}</h3>
            <ol>{tasks.map(({ t, n }) => <li key={t.id}><Task t={t} n={n} /></li>)}</ol>
          </li>
        ))}
      </ol>
    </div>
  );
}

function Task({ t, n }: { t: Item; n: number }) {
  const docs = t.documents ?? [], checks = t.checklist ?? [];
  const meta = [docs.length ? plural(docs.length, "document") : "", checks.length ? plural(checks.length, "check") : ""].filter(Boolean).join(" · ");
  const head = <><span className="bt-numeral">{String(n).padStart(2, "0")}</span><span className="title">{t.title}</span>{meta && <span className="meta label-xs">{meta}</span>}</>;
  if (!t.request) return <div className="ev-ktask"><div className="head">{head}</div></div>; // a server that sends titles only
  return (
    <details className="ev-ktask">
      <summary className="head">{head}<Chevron /></summary>
      <div className="body">
        <section><h4 className="label-xs">The request</h4><p className="request">{t.request}</p></section>
        {docs.length > 0 && <section><h4 className="label-xs">Comes with</h4><ul className="docs">{docs.map((d) => <li key={d}>{d}</li>)}</ul></section>}
        {checks.length > 0 && <section><h4 className="label-xs">The judges check</h4><ol className="checks">{checks.map((c) => <li key={c}>{c}</li>)}</ol></section>}
      </div>
    </details>
  );
}
