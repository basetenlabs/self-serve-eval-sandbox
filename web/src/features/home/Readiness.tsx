import type * as React from "react";
import { Chevron, Cross, Tick } from "@/components/brand/icons";
import { Column } from "@/components/brand";
import { Badge } from "@/components/ui/badge";
import { SITE } from "@/lib/site";
import type { AppState } from "@/lib/types";
import { joined } from "./Retention";

type Item = { ok: boolean | null; label: string; fix: string; action?: React.ReactNode };

/** What a run needs, each with the one thing to do when it's missing. Locally that's this machine's setup.
 * Hosted, visitors have no terminal and see none of the plumbing: the page's own setup is one line its admins
 * fix, and the page reads public repositories itself, so GitHub is never a thing for a visitor to fix. */
export function readiness(state: AppState): Item[] {
  const c = state.checks;
  const knowledge = (state.site ?? SITE) === "knowledge";
  const hosted = state.github.hosted;
  const baseten = state.models.find((m) => m.provider === "baseten");
  const gpt = state.models.find((m) => m.provider === "openai");
  const claude = state.models.find((m) => m.provider === "anthropic");
  const host = (local: string) => hosted ? "The page's admins need to fix this." : local;
  const github: Item = { ok: c.gh, label: "GitHub access", fix: "Run gh auth login in a terminal, then reload this page" };
  const offer = state.judges;
  const judges: Item = { ok: !!offer?.on, label: offer?.on ? `Judges: ${joined(offer.judges)}${offer.chair && offer.judges.length > 1 ? `; ${offer.chair} gives the final verdict` : ""}` : "Judges, who grade every answer",
    fix: host(`${offer?.note ?? "No judge is configured."} Then restart pr-eval serve.`) };
  if (hosted) {
    const ready = (knowledge || c.sandboxes) && !!baseten && !baseten.missing && !!claude && !claude.missing && !gpt?.missing && (!knowledge || !!offer?.on);
    return [
      ...(knowledge || state.github.public ? [] : [{ ok: null, label: "GitHub: the quick sample only", fix: "The page's admins can turn on public repos." }]),
      { ok: ready, label: ready ? (knowledge ? "Models and judges ready" : "Models ready") : "This page isn't ready to run", fix: "Its admins are fixing it." },
    ];
  }
  const coding: Item[] = [
    { ok: c.sandboxes, label: "Baseten Sandboxes, where attempts run",
      fix: `${c.sandboxes_problem || "Set BASETEN_API_KEY to a personal key or a team creator service account key."} Then restart pr-eval serve.` },
    github,
    { ok: c.image ? true : null, label: c.image ? "Trial image built" : "Trial image builds on the first run", fix: "A few minutes, once" },
  ];
  return [
    ...(knowledge ? [] : coding),
    { ok: !!baseten && !baseten.missing, label: "Baseten key, for open models", fix: host("Set BASETEN_API_KEY, then restart pr-eval serve") },
    { ok: !!claude && !claude.missing, label: "Claude key, for Claude models", fix: host("Set ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN, then restart pr-eval serve") },
    ...(gpt ? [{ ok: !gpt.missing, label: "OpenAI key, for GPT models", fix: host("Set OPENAI_API_KEY, then restart pr-eval serve") }] : []),
    ...(knowledge ? [judges] : []),
  ];
}

/** What this page needs to run, folded away once it's all there. Sign-in lives in New run, not here. */
export function Readiness({ state }: { state: AppState }) {
  const items = readiness(state);
  const knowledge = (state.site ?? SITE) === "knowledge";
  const missing = items.filter((i) => i.ok === false).length;
  if (!missing) {
    return (
      <Column heading="Environment" aside={<Badge variant="live">All set</Badge>}>
        <details className="ev-details">
          <summary>
            <Chevron />
            {state.github.hosted ? "Ready to run" : knowledge ? "Keys and judges are ready" : "Sandboxes and keys are ready"}
          </summary>
          <div className="mt-3"><Checks items={items} /></div>
        </details>
      </Column>
    );
  }
  return (
    <Column heading="Environment" aside={<Badge variant="danger">{missing} to fix</Badge>}>
      <Checks items={items} />
      {!state.github.hosted && (
        <p className="ev-small mt-6">
          {knowledge
            ? "Each model answers through its own API, with no tools. Keys are read from the environment, never saved to a file."
            : "Each attempt runs in sandboxes of its own on Baseten, deleted when it ends. Keys are read from the environment, never saved to a file."}
        </p>
      )}
    </Column>
  );
}

function Checks({ items }: { items: Item[] }) {
  return (
    <ul className="ev-checks">
      {items.map((i) => (
        <li key={i.label}>
          <span className="mark" data-ok={i.ok === true ? "yes" : i.ok === null ? "wait" : "no"} aria-label={i.ok === true ? "Ready" : i.ok === null ? "Pending" : "Missing"}>
            {i.ok === true ? <Tick /> : i.ok === null ? null : <Cross />}
          </span>
          <span className="min-w-0">
            {i.label}
            {i.ok !== true && <span className="fix">{i.fix}</span>}
            {i.ok !== true && i.action}
          </span>
        </li>
      ))}
    </ul>
  );
}
