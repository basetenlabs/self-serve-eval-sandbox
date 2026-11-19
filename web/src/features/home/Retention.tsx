import { Column } from "@/components/brand";
import { Badge } from "@/components/ui/badge";
import { SITE } from "@/lib/site";
import type { AppState } from "@/lib/types";

const COMPANIES: Record<string, string> = { baseten: "Baseten", anthropic: "Anthropic", openai: "OpenAI" };
const MODELS: Record<string, string> = { baseten: "open models", anthropic: "Claude", openai: "GPT" };

/** "A", "A and B", "A, B and C". */
function joined(words: string[]) {
  return words.length < 2 ? words.join("") : `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
}

/**
 * Zero data retention, said plainly on the hosted page and on your own: what pr-eval keeps (a run's report, never
 * a transcript or a log of what was sent), and which providers keep nothing. Baseten's Model APIs never keep
 * anything; Anthropic and OpenAI keep nothing only under an agreement on the key's organization, which the page
 * can't see from the key, so it says so only for providers its admins name (PR_EVAL_ZDR_PROVIDERS). The judges
 * read every answer whichever models you pick, so a judge outside zero data retention is named.
 */
/** What the block says, worked out from the page's state: what pr-eval keeps, then what the providers keep. */
export function retention(state: AppState) {
  const r = state.retention;
  if (!r) return null;
  const hosted = state.github.sign_in;
  const knowledge = (state.site ?? SITE) === "knowledge";
  const outside = r.providers.filter((p) => !r.zdr.includes(p));
  const names = (ps: string[]) => joined(ps.map((p) => COMPANIES[p] ?? p));
  const who = hosted ? "This page" : "pr-eval";
  const ours = r.transcripts
    ? `${who} logs no prompts, ${knowledge ? "documents" : "code"} or answers. Transcripts stay on this machine, because PR_EVAL_KEEP_TRANSCRIPTS is set.`
    : `${who} logs no prompts, ${knowledge ? "documents" : "code"} or answers and keeps no transcripts. A run keeps only its report.`;
  if (!outside.length) {
    return { every: true, badge: "Every provider", ours,
             theirs: `${names(r.zdr)} keep nothing either: every key ${hosted ? "this page uses" : "here"} has zero data retention.` };
  }
  const kept = r.zdr.includes("baseten") ? "Open models run on Baseten Model APIs, which keep nothing. " : "";
  const models = joined(outside.map((p) => MODELS[p] ?? p));
  const judges = r.judges_outside.length
    ? ` The ${joined(r.judges_outside)} ${r.judges_outside.length > 1 ? "judges read" : "judge reads"} every answer, whichever models you pick.`
    : "";
  const theirs = hosted
    ? `${kept}${models} calls fall under ${joined(outside.map((p) => `${COMPANIES[p] ?? p}'s`))} own retention.${judges}`
    : `${kept}With your own ${names(outside)} keys, their retention applies: none only if your account has zero data retention, which pr-eval can't check.${judges}`;
  return { every: false, badge: `${names(r.zdr)} only`, ours, theirs };
}

export function Retention({ state }: { state: AppState }) {
  const said = retention(state);
  if (!said) return null;
  return (
    <Column heading="Zero data retention" className="mt-10"
            aside={<Badge variant={said.every ? "live" : undefined}>{said.badge}</Badge>}>
      <p className="ev-small mt-3">{said.ours}</p>
      <p className="ev-small mt-2">{said.theirs}</p>
    </Column>
  );
}
