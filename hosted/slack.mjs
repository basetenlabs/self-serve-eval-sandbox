// Posts access requests to a Slack workflow webhook (Workflow Builder, "From a webhook" trigger with one
// `text` variable; an incoming webhook takes the same body). Who gets the message is set in the workflow, so
// it changes without a deploy. The URL is a secret: only the sign-in process holds it (deploy.py hands it
// over from the Keychain).

/** A notifier for requests.mjs and access.mjs: `send({ text })` posts one message or throws. */
export function slackNotifier({ webhook, fetcher = fetch }) {
  if (!webhook) throw new Error('slackNotifier needs a webhook URL')
  return {
    async send({ text }) {
      const res = await fetcher(webhook, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text }),
        signal: AbortSignal.timeout(15_000),
      })
      if (!res.ok) throw new Error(`Slack answered ${res.status}`)
    },
  }
}
