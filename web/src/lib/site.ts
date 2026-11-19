/**
 * Two sites share this code, each hosted on its own: the coding page replays merged pull requests, and the
 * knowledge-work page gives the models everyday written requests. The server marks the page it serves with
 * `<html data-site>` (`pr-eval serve --site`, hosted PR_EVAL_SITE), so the right home shows before the first
 * state arrives. A shareable report names the site of its own run.
 */
export type Site = "coding" | "knowledge";

export const SITE: Site = typeof document !== "undefined" && document.documentElement.dataset.site === "knowledge" ? "knowledge" : "coding";

export const SITE_NAMES: Record<Site, string> = {
  coding: "Self-Serve Model Eval Sandbox",
  knowledge: "Knowledge Work Model Eval",
};

export const SITE_NAME = SITE_NAMES[SITE];
