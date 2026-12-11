// The hosted eval page: "Continue with Baseten" (@blaxel/sign-in, Baseten provider) in front of `pr-eval serve`.
//
// `pr-eval serve` only answers 127.0.0.1, so this server is the one public door. A signed-in,
// allowed person's requests reach the page with their email in X-Forwarded-Email (whatever the
// browser sent in it is dropped first), and every write has already passed the exact-origin check.
// /api/admin/access is answered here, not by the page: it edits who may sign in (access.mjs).
// With a mail key (PR_EVAL_MAIL_API_KEY) or a Slack webhook (PR_EVAL_SLACK_WEBHOOK), the refused page offers
// "Request access", which emails the admins and posts to Slack (requests.mjs); without either it shows no
// button. With the webhook, requests staff submit on the Access page are posted to Slack too.
import { mkdir, readdir, readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { accessHandlers, seedAccess } from './access.mjs'
import { visitorCounts } from './visitors.mjs'
import { resendMailer } from './mailer.mjs'
import { accessRequests, slackStaffText } from './requests.mjs'
import { slackNotifier } from './slack.mjs'
import { baseHeaders, createSiteServer, listen, loadConfig, proxySite, runMain, stopOnSignals } from '@blaxel/sign-in'
import { renderLogin } from './login-page.mjs'
import { publicAssets, servePublicAssets } from './public.mjs'
import { shortName } from './site.config.mjs'

// The page's open source repository, linked under "Continue with Baseten".
const SOURCE = 'https://github.com/basetenlabs/self-serve-eval-sandbox'

/** Whether a `pr-eval run` process is going in this sandbox (the page starts them as `python -m eval_sandbox run`). */
async function running() {
  for (const pid of await readdir('/proc').catch(() => [])) {
    if (!/^\d+$/.test(pid)) continue
    const args = (await readFile(`/proc/${pid}/cmdline`, 'utf8').catch(() => '')).split('\0')
    if (args[1] === '-m' && args[2] === 'eval_sandbox' && args[3] === 'run') return true
  }
  return false
}

/**
 * A sandbox can go to standby soon after its last connection. While a run is going, hold a
 * keep-alive process through the sandbox-api process API (the image's entrypoint), so closing the
 * tab doesn't freeze it.
 */
function keepAwake(sandboxApi) {
  let held
  const call = (path, init) => fetch(sandboxApi + path, { ...init, signal: AbortSignal.timeout(10_000) })
  setInterval(async () => {
    try {
      const busy = await running()
      if (busy && !held) {
        held = `pr-eval-keepalive-${Date.now()}` // bounded: a missed release still ends after 6 hours
        await call('/process', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: held, command: 'sleep 21600', keepAlive: true, timeout: 21600, waitForCompletion: false }) })
        console.log('[eval] a run is going; keeping the sandbox awake')
      } else if (!busy && held) {
        const name = held
        held = undefined
        await call(`/process/${name}/kill`, { method: 'DELETE' })
        console.log('[eval] no run is going; the sandbox may sleep')
      }
    } catch (error) { console.warn(`[eval] keep-alive: ${error.message}`) }
  }, 15_000).unref()
}

runMain(async () => {
  const page = Number(process.env.PR_EVAL_PORT ?? 8765)
  const config = await loadConfig({ file: fileURLToPath(new URL('./site.config.mjs', import.meta.url)) })
  const upstream = proxySite(`http://127.0.0.1:${page}`, { websockets: false, ...config.proxy })
  // The access list lives on the volume beside the runs; admins change it from the page's Access tab.
  if (config.policy.file) await seedAccess(config.policy.file)
  await mkdir(config.stateDir, { recursive: true, mode: 0o700 })
  const visitors = visitorCounts(join(config.stateDir, 'visitors.sqlite'))
  const webhook = process.env.PR_EVAL_SLACK_WEBHOOK
  delete process.env.PR_EVAL_SLACK_WEBHOOK
  const slack = webhook ? slackNotifier({ webhook }) : undefined
  const access = config.policy.file && accessHandlers({
    file: config.policy.file, visitors, secret: process.env.PR_EVAL_ACCESS_TOKEN, ownerEmail: process.env.PR_EVAL_ACCESS_OWNER,
    notify: slack && (request => slack.send({ text: slackStaffText({ origin: config.origin, request, name: shortName }) })),
  })
  delete process.env.PR_EVAL_ACCESS_TOKEN
  const app = async (req, res, ctx) => {
    // createSiteServer calls the app only after verifying the session and checking its access.
    visitors.record(ctx.session.user.email)
    if (!access || await access.api(req, res, ctx) === false) await upstream(req, res, ctx)
  }
  const key = process.env.PR_EVAL_MAIL_API_KEY
  delete process.env.PR_EVAL_MAIL_API_KEY
  const mailer = key ? resendMailer({ key, from: process.env.PR_EVAL_MAIL_FROM }) : undefined
  const requestAccess = (mailer || slack) && config.policy.file
    ? accessRequests({ file: config.policy.file, origin: config.origin, name: shortName, mailer, slack })
    : undefined
  const server = await createSiteServer({ config, app, requestAccess, renderLogin: page => renderLogin({ ...page, source: SOURCE }) })
  server.once('close', () => visitors.close())
  servePublicAssets(server, await publicAssets(), baseHeaders({ https: config.origin.startsWith('https:') }))
  access?.attach(server)
  await listen(server, config, ` in front of 127.0.0.1:${page}`)
  stopOnSignals(server)
  if (process.env.BL_SANDBOX_API) keepAwake(process.env.BL_SANDBOX_API)
})
