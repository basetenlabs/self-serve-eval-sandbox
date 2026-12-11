// "Request access" on the refused sign-in page: @blaxel/sign-in calls the hook below with the email
// Baseten verified (never one the person typed), once per email until it signs in. The hook emails
// each admin in the access file as it is right now, and nobody else: never the person asking.
import { readFile } from 'node:fs/promises'
import { checkAccessList } from '@blaxel/sign-in'

/** The Access page with `email` filled in for the invite list. */
export const inviteLink = (origin, email) => `${origin}/#/access?invite=${encodeURIComponent(email)}`

/** The message one admin gets. Plain text: it carries an address and a link, nothing else. */
export function requestMessage({ origin, email, to, name = 'Eval Sandbox' }) {
  const link = inviteLink(origin, email)
  return {
    to,
    subject: `${name}: ${email} asked for access`,
    text: [
      `${email} signed in to ${name} with a verified Baseten account that isn't on the list, and asked for access.`,
      '',
      `Review the request: ${link}`,
      '',
      'The link opens the Access page with their address filled in. Enter the reason and submit it for approval.',
      '',
      `You get this as ${/^[AEIOU]/.test(name) ? 'an' : 'a'} ${name} admin: ${origin}`,
    ].join('\n'),
  }
}

/** The Slack message for a refused person's request: their verified address and the same link. */
export const slackRequestText = ({ origin, email, name = 'Eval Sandbox' }) =>
  `${email} asked for access to ${name}: they signed in with a verified Baseten account that isn't on the list.\nAdd them: ${inviteLink(origin, email)}`

/** The Slack message for a request staff submitted on the Access page. */
export const slackStaffText = ({ origin, request, name = 'Eval Sandbox' }) =>
  `${request.requestedBy} asked access to ${name} for ${request.target}.\nReason: ${request.reason}\nAdd them: ${inviteLink(origin, request.target)}`

/**
 * The `requestAccess` hook for createSiteServer. `mailer.send({ to, subject, text })` emails one admin and
 * `slack.send({ text })` posts one message; either may be absent, not both. It throws when the access file
 * can't be read or lists no admin (with no Slack to fall back on), or when nobody could be reached, so the
 * sign-in records nothing and the person can ask again.
 */
export function accessRequests({ file, origin, mailer, slack, name, log = console }) {
  if (!mailer && !slack) throw new Error('accessRequests needs a mailer or a Slack notifier')
  return async ({ email }) => {
    let admins = []
    if (mailer) {
      try {
        admins = checkAccessList(JSON.parse(await readFile(file, 'utf8'))).admins
      } catch (error) {
        throw new Error(`the access file can't be read: ${error.message}`)
      }
      if (!admins.length && !slack) throw new Error('the access file lists no admin')
    }
    const targets = [...admins.map(to => [to, () => mailer.send(requestMessage({ origin, email, to, name }))])]
    if (slack) targets.push(['Slack', () => slack.send({ text: slackRequestText({ origin, email, name }) })])
    const results = await Promise.allSettled(targets.map(([, go]) => go()))
    const failed = results.flatMap((result, i) => result.status === 'rejected' ? [`${targets[i][0]}: ${result.reason?.message ?? result.reason}`] : [])
    for (const line of failed) log.warn?.(`[access] request notice to ${line}`)
    if (failed.length === targets.length) throw new Error('no admin could be emailed or messaged')
    log.info?.(`[access] ${email} asked for access; reached ${targets.length - failed.length} of ${targets.length} (admin emails, Slack)`)
  }
}
