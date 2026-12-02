import { describe, expect, it } from "vitest";
import { readiness } from "../src/features/home/Readiness";
import type { AppState } from "../src/lib/types";

const state = (hosted: boolean, pub = true): AppState => ({
  checks: { sandboxes: true, gh: false, image: true },
  models: [], runs: [], quick: { tasks: 6, repos: 3, ready: true }, max_limit: 40, busy: false,
  github: { hosted, public: pub }, favorites: [],
});

describe("readiness", () => {
  it("never asks a hosted visitor to fix GitHub from a terminal, or to sign in with GitHub", () => {
    const items = readiness(state(true));
    expect(items.find((i) => i.label.startsWith("GitHub"))).toBeUndefined(); // the page reads public repos itself
    expect(items.map((i) => i.fix).join(" ")).not.toMatch(/gh auth|terminal|pr-eval serve|[Ss]ign in/);
    expect(items.map((i) => `${i.label} ${i.fix}`).join(" ")).not.toMatch(/Sandboxes|CLI|image|_KEY|--judge/);
    const quickOnly = readiness(state(true, false)).find((i) => i.label.startsWith("GitHub"))!;
    expect(quickOnly.ok).toBeNull(); // the admins' to fix, not the visitor's
    expect(quickOnly.fix).not.toMatch(/[Ss]ign in/);
  });

  it("asks a knowledge-work page for keys and judges, never sandboxes or GitHub", () => {
    const off = { ...state(false), site: "knowledge" as const, judges: { on: false, judges: [], left_out: [], note: "Set ANTHROPIC_API_KEY.", cost_per_attempt: 0 } };
    const items = readiness(off);
    expect(items.map((i) => i.label).join(" ")).not.toMatch(/Sandboxes|GitHub|image/);
    expect(items.at(-1)).toMatchObject({ ok: false, label: "Judges, who grade every answer" });
    const hosted = { ...off, github: { hosted: true, public: true } };
    expect(readiness(hosted)).toEqual([{ ok: false, label: "This page isn't ready to run", fix: "Its admins are fixing it." }]);
  });

  it("keeps the gh check locally", () => {
    const github = readiness(state(false)).find((i) => i.label === "GitHub access")!;
    expect(github.ok).toBe(false);
    expect(github.fix).toMatch(/gh auth login/);
  });
});
