// Who may sign in to the hosted eval page and how its sign-in page reads.

// Two sites share this code (eval_sandbox/app.py SITES), each in a sandbox of its own: deploy.py sets PR_EVAL_SITE
// to "knowledge" for the knowledge-work page, which gets its own name, line and link card.
const knowledge = process.env.PR_EVAL_SITE === 'knowledge'
/** The site's short name, for the "asked for access" email (requests.mjs). */
export const shortName = knowledge ? 'Knowledge Work Eval' : 'Eval Sandbox'

/** @type {import('@blaxel/sign-in/types').SiteConfig} */
export default {
  // Blaxel accounts with a verified email that data/access.json allows: its admins, single invited
  // addresses and whole domains. Admins edit it on the page; the sign-in re-reads it on every change.
  // server.mjs creates it on first start (see SEED in access.mjs). Hosted, deploy.py names the one on the volume
  // in AUTH_ACCESS_FILE instead, so the path, and with it every session, stays the same across releases.
  access: { file: '../data/access.json' },
  brand: {
    name: knowledge ? 'Knowledge Work Model Eval' : 'Self-Serve Model Eval Sandbox',
    askForAccess: `Ask ${knowledge ? 'a' : 'an'} ${shortName} admin to add you.`,
    company: 'Baseten',
    tagline: knowledge
      ? 'Give open models and a closed model the same everyday requests and compare what they get right and what it costs.'
      : 'Run coding models on real pull requests and compare what they solve and what it costs.',
    // The /baseten-design skill's assets/logo files, unchanged: /auth/brand/logo-light and /auth/brand/mark serve them.
    logo: 'brand/baseten-logo.svg',
    mark: 'brand/favicon.png',
    // Link previews (Slack, X, iMessage): 2400 x 1260 (1200 x 630 at 2x), public, since crawlers never sign in.
    card: knowledge ? 'card-knowledge.png' : 'card.png',
  },
  security: {
    // The page's writes are JSON from this origin, which the page checks again; it sends no CSRF token.
    csrf: 'origin',
    // The page is one built file with inline scripts and styles, so the strict default would block it.
    contentSecurityPolicy: "base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'",
  },
  // The page sets no cookies, and its largest request (a run's settings) is a few KB.
  proxy: { appCookies: false, maxBodyMb: 0.0625 },
}
