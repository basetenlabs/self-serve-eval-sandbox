/**
 * Two kinds of run share these pages: replays of merged pull requests, and knowledge-work tasks (everyday
 * requests with their documents, answered once through each model's API and graded by the judges against a
 * checklist). Only their words for a task differ: a knowledge-work run says "task" where a replay says "PR".
 */
export type Kinded = { kind?: string | null } | null | undefined;

export const isKnowledge = (x: Kinded) => x?.kind === "knowledge";

/** A sentence about pull requests, said about knowledge-work tasks instead when `knowledge`. */
export function say(text: string, knowledge: boolean): string {
  if (!knowledge) return text;
  return text
    .replace(/\bmerged PRs\b/g, "tasks").replace(/\bmerged PR\b/g, "task")
    .replace(/\bpull requests\b/g, "tasks").replace(/\bpull request\b/g, "task")
    .replace(/\bPull requests\b/g, "Tasks").replace(/\bPull request\b/g, "Task")
    .replace(/\bPRs\b/g, "tasks").replace(/\bPR\b/g, "task");
}
