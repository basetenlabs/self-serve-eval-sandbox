import { describe, expect, it } from "vitest";
import { retention } from "../src/features/home/Retention";
import type { AppState } from "../src/lib/types";

const JUDGES = ["Claude Opus 5.5", "GPT-6.1 Sol"];
const state = (hosted: boolean, zdr: string[], site: "coding" | "knowledge" = "knowledge"): AppState => ({
  checks: { sandboxes: true, gh: false, image: true },
  models: [], runs: [], quick: { tasks: 6, repos: 3, ready: true }, max_limit: 40, busy: false,
  github: { hosted, public: true }, favorites: [], site,
  retention: { providers: ["anthropic", "baseten", "openai"], zdr,
               judges_outside: JUDGES.filter((_, i) => !zdr.includes(["anthropic", "openai"][i])), transcripts: false },
});

describe("zero data retention", () => {
  it("tells a hosted visitor nothing is logged and who else keeps their data", () => {
    const said = retention(state(true, ["baseten"]))!;
    expect(said.badge).toBe("Baseten only");
    expect(said.ours).toBe("This page logs no prompts, documents or answers and keeps no transcripts. A run keeps only its report.");
    expect(said.theirs).toMatch(/^Open models run on Baseten Model APIs, which keep nothing\. /);
    expect(said.theirs).toMatch(/Claude and GPT calls fall under Anthropic's and OpenAI's own retention\./);
    expect(said.theirs).toMatch(/Claude Opus 5\.5 and GPT-6\.1 Sol judges read every answer/);
  });

  it("tells someone on their own keys that pr-eval can't enforce Anthropic's or OpenAI's retention", () => {
    const said = retention(state(false, ["baseten"], "coding"))!;
    expect(said.ours).toMatch(/^pr-eval logs no prompts, code or answers/);
    expect(said.theirs).toMatch(/With your own Anthropic and OpenAI keys, their retention applies: none only if your account has zero data retention, which pr-eval can't check\./);
    expect(said.theirs).toMatch(/judges read every attempt when the LLM judges are on\.$/);
  });

  it("says every provider keeps nothing only once each one is named", () => {
    const said = retention(state(true, ["anthropic", "baseten", "openai"]))!;
    expect(said.every).toBe(true);
    expect(said.theirs).toBe("Anthropic, Baseten and OpenAI keep nothing either: every key this page uses has zero data retention.");
    expect(retention(state(true, ["anthropic", "baseten"]))!.theirs).toMatch(/GPT calls fall under OpenAI's own retention\. The GPT-6\.1 Sol judge reads/);
  });
});
