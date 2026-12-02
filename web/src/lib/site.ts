export type Site = "coding" | "knowledge";

export const SITE: Site = typeof document !== "undefined" && document.documentElement.dataset.site === "knowledge" ? "knowledge" : "coding";

export const SITE_NAMES: Record<Site, string> = {
  coding: "Self-Serve Model Eval Sandbox",
  knowledge: "Knowledge Work Model Eval",
};

export const SITE_NAME = SITE_NAMES[SITE];
