export type Kinded = { kind?: string | null } | null | undefined;

export const isKnowledge = (x: Kinded) => x?.kind === "knowledge";

export function say(text: string, knowledge: boolean): string {
  if (!knowledge) return text;
  return text
    .replace(/\bmerged PRs\b/g, "tasks").replace(/\bmerged PR\b/g, "task")
    .replace(/\bpull requests\b/g, "tasks").replace(/\bpull request\b/g, "task")
    .replace(/\bPull requests\b/g, "Tasks").replace(/\bPull request\b/g, "Task")
    .replace(/\bPRs\b/g, "tasks").replace(/\bPR\b/g, "task");
}
