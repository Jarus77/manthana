'use client'

/**
 * Chrome for the onboarding pages, on the encyclopedia stylesheet.
 *
 * Deliberately not the wiki rail and not a marketing header: someone in the
 * middle of signing up has exactly one thing to do, and every extra link is an
 * invitation to leave. Just the wordmark over a hairline rule.
 *
 * No theme toggle. The encyclopedia sheet is light only — a white page is part
 * of what makes the product read as a reference work rather than a dashboard —
 * so there is nothing for a toggle to switch between.
 */

import Link from 'next/link'

export function SignupShell({
  children,
  wide = false,
}: {
  children: React.ReactNode
  wide?: boolean
}) {
  return (
    <div className="signup-shell">
      <header className="signup-header">
        <Link className="brand" href="/">
          Manthana
        </Link>
      </header>
      {/* Narrow pages get the bordered card the old sign-in page used; the wide
          ones (choosing an org, the welcome hand-off) carry too much for a
          380px column and read as a page instead. */}
      <div className={wide ? 'signup-wide' : 'login-wrap'}>
        {wide ? children : <div className="login-card">{children}</div>}
      </div>
    </div>
  )
}

/**
 * Google's button, as a progressive action.
 *
 * Vector has exactly one emphasised button style and this is it — the same
 * treatment "Create organization" and "Sign in" get, because they are the same
 * kind of act. The mark keeps its own geometry so the button is still
 * recognisable at a glance.
 */
export function GoogleButton({ invite }: { invite?: string }) {
  const href = invite ? `/ui/auth/google?invite=${encodeURIComponent(invite)}` : '/ui/auth/google'
  return (
    <a href={href} className="button button-progressive button-wide">
      <svg viewBox="0 0 18 18" width="14" height="14" aria-hidden>
        <path
          fill="currentColor"
          d="M17.64 9.2c0-.64-.06-1.25-.16-1.84H9v3.48h4.84a4.14 4.14 0 0 1-1.8 2.72v2.26h2.92c1.7-1.57 2.68-3.88 2.68-6.62Z"
        />
        <path
          fill="currentColor"
          d="M9 18c2.43 0 4.47-.8 5.96-2.18l-2.92-2.26c-.8.54-1.84.86-3.04.86-2.34 0-4.32-1.58-5.03-3.7H.96v2.33A9 9 0 0 0 9 18Z"
          opacity=".85"
        />
        <path
          fill="currentColor"
          d="M3.97 10.72a5.4 5.4 0 0 1 0-3.44V4.95H.96a9 9 0 0 0 0 8.1l3.01-2.33Z"
          opacity=".7"
        />
        <path
          fill="currentColor"
          d="M9 3.58c1.32 0 2.5.45 3.44 1.35l2.58-2.59C13.46.9 11.43 0 9 0A9 9 0 0 0 .96 4.95l3.01 2.33C4.68 5.16 6.66 3.58 9 3.58Z"
          opacity=".9"
        />
      </svg>
      Sign in with Google
    </a>
  )
}

/** Slack's button: the same progressive treatment as Google's, its own mark. */
export function SlackButton({ invite }: { invite?: string }) {
  const href = invite ? `/ui/auth/slack?invite=${encodeURIComponent(invite)}` : '/ui/auth/slack'
  return (
    <a href={href} className="button button-progressive button-wide">
      <svg viewBox="0 0 18 18" width="14" height="14" aria-hidden>
        <path fill="currentColor" d="M3.8 11.4a1.9 1.9 0 1 1-1.9-1.9h1.9v1.9Zm.95 0a1.9 1.9 0 0 1 3.8 0v4.7a1.9 1.9 0 1 1-3.8 0v-4.7Z" />
        <path fill="currentColor" opacity=".85" d="M6.65 3.8a1.9 1.9 0 1 1 1.9-1.9v1.9h-1.9Zm0 .95a1.9 1.9 0 0 1 0 3.8H1.9a1.9 1.9 0 1 1 0-3.8h4.75Z" />
        <path fill="currentColor" opacity=".7" d="M14.2 6.65a1.9 1.9 0 1 1 1.9 1.9h-1.9v-1.9Zm-.95 0a1.9 1.9 0 0 1-3.8 0V1.9a1.9 1.9 0 1 1 3.8 0v4.75Z" />
        <path fill="currentColor" opacity=".9" d="M11.35 14.2a1.9 1.9 0 1 1-1.9 1.9v-1.9h1.9Zm0-.95a1.9 1.9 0 0 1 0-3.8h4.75a1.9 1.9 0 1 1 0 3.8h-4.75Z" />
      </svg>
      Sign in with Slack
    </a>
  )
}

export type Provider = 'google' | 'slack'

/**
 * Every sign-in button this deployment actually supports, in a fixed order. The
 * server lists only providers with a configured client, so none of these 404s,
 * and an invitation code rides along whichever one the person picks.
 */
export function ProviderButtons({
  providers,
  invite,
}: {
  providers: readonly Provider[]
  invite?: string
}) {
  if (providers.length === 0) return null
  return (
    <div className="provider-buttons">
      {providers.includes('google') && <GoogleButton invite={invite} />}
      {providers.includes('slack') && <SlackButton invite={invite} />}
    </div>
  )
}

export function Muted({ children }: { children: React.ReactNode }) {
  return <p className="signup-muted">{children}</p>
}
