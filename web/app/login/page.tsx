'use client'

/**
 * The one sign-in page.
 *
 * There used to be two — a server-rendered `/ui/login` with the Google button and
 * this one with the token box — set against the same cookie and drifting apart.
 * Now: Google first, because that is the path almost everyone should take, and the
 * token box below it for the operator's admin token and the engineer wiki logins
 * minted before self-serve existed.
 *
 * WHERE YOU LAND depends on who you are. The login response carries the role, so
 * founders and the operator go to the console and engineers go to the wiki —
 * rather than everyone landing somewhere generic and being bounced.
 *
 * The Google button is drawn only when the deployment actually has an OAuth
 * client. A self-hosted server has none, and a button that 404s is worse than no
 * button.
 */

import { Suspense, useEffect, useState } from 'react'
import { useSearchParams } from 'next/navigation'
import { localRoomReturn, markProviderSignIn, rememberRoomReturn } from '@/lib/room-navigation'
import useSWR from 'swr'
import { GoogleButton, Muted, SignupShell } from '@/components/signup/Shell'
import { ApiError, getFrom, post } from '@/lib/api'
import { notifySessionChange } from '@/lib/session-change'
import type { Me } from '@/lib/types'

type PublicConfig = { signup_enabled: boolean; providers?: Array<'google' | 'slack'> }

const publicConfigFetcher = async (path: string): Promise<PublicConfig> => {
  const resp = await fetch(path, { headers: { accept: 'application/json' } })
  if (!resp.ok) throw new ApiError(resp.status, resp.statusText)
  return resp.json()
}

/** Engineers hold a wiki login; everyone else manages the org. */
function landingFor(role: string): string {
  return role === 'engineer' ? '/home' : '/console'
}

function LoginForm() {
  const params = useSearchParams()
  const returnTo = localRoomReturn(params.get('return_to'))
  const [token, setToken] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [authAttempt, setAuthAttempt] = useState<{ popup: Window | null } | null>(null)
  // Failure here is not worth surfacing: it only decides whether one button is
  // drawn, and the token box works regardless.
  const { data: config } = useSWR<PublicConfig>('/ui/api/config', publicConfigFetcher, {
    revalidateOnFocus: false,
    shouldRetryOnError: false,
  })

  const providers = config?.providers ?? (config?.signup_enabled ? ['google'] : [])
  function startProvider(event: React.MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    const popup = window.open('about:blank', '_blank', 'popup,width=600,height=720')
    if (!popup) {
      rememberRoomReturn(returnTo)
      if (returnTo) {
        // Native link activation can still open a tab when scripted popups are blocked.
        event.currentTarget.target = '_blank'
        event.currentTarget.rel = 'noopener'
        setError('')
        setAuthAttempt({ popup: null })
      } else markProviderSignIn()
      return
    }
    event.preventDefault()
    authAttempt?.popup?.close()
    // The provider cannot navigate the original tab. It stays on the local room URL handoff.
    popup.opener = null
    popup.location.replace(event.currentTarget.href)
    setError('')
    setAuthAttempt({ popup })
  }

  useEffect(() => {
    if (!authAttempt) return
    let current = true
    let reading = false
    const { popup } = authAttempt
    const check = async () => {
      if (!current || reading) return
      // OAuth redirects away and back. Legacy callbacks can finish at server-rendered /ui.
      if (popup && !popup.closed) {
        try {
          const { origin, pathname } = popup.location
          if (
            origin !== location.origin ||
            !(
              /^\/(?:home|console|welcome|rooms)(?:\/|$)/.test(pathname) ||
              /^\/ui(?:\/?|\/home\/?|\/welcome\/?)$/.test(pathname)
            )
          )
            return
        } catch {
          return
        }
      }
      reading = true
      try {
        const viewer = await getFrom<Me>('/ui/api/wiki', '/me', 'no-store')
        if (returnTo) await getFrom('/ui/api', '/projects', 'no-store')
        if (!current) return
        popup?.close()
        rememberRoomReturn(null)
        notifySessionChange()
        window.location.replace(returnTo ?? landingFor(viewer.role))
      } catch {
        // Some providers sever the WindowProxy before the callback completes. Keep checking the cookie.
      } finally {
        reading = false
      }
    }
    const interval = setInterval(check, 1500)
    const timeout = setTimeout(() => {
      setAuthAttempt(null)
      setError('Sign-in timed out. Try again.')
    }, 900_000)
    window.addEventListener('focus', check)
    void check()
    return () => {
      current = false
      clearInterval(interval)
      clearTimeout(timeout)
      window.removeEventListener('focus', check)
    }
  }, [authAttempt, returnTo])

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      const { role } = await post<{ role: string }>('/login', { token })
      // A full navigation, not router.push: the session cookie was just set and
      // every cached SWR key was fetched as a signed-out user.
      rememberRoomReturn(null)
      notifySessionChange()
      window.location.href = returnTo ?? landingFor(role)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Could not sign in')
      setBusy(false)
    }
  }

  return (
    <SignupShell>
      <h2 className="first">Sign in</h2>

      {authAttempt && (
        <div role="status">
          <p>Complete sign-in in the other window.</p>
          <button
            type="button"
            className="button"
            onClick={() => {
              authAttempt.popup?.close()
              setAuthAttempt(null)
            }}
          >
            Cancel sign-in
          </button>
        </div>
      )}
      {providers.length > 0 && (
        <>
          {providers.includes('google') && <GoogleButton returnTo={returnTo} onClick={startProvider} />}
          {providers.includes('slack') && (
            <a
              className="button button-progressive button-wide"
              href={
                '/ui/auth/slack' + (returnTo ? '?' + new URLSearchParams({ return_to: returnTo }) : '')
              }
              onClick={startProvider}
            >
              Sign in with Slack
            </a>
          )}
          {returnTo && <Muted>Sign in to open this room.</Muted>}
          <div className="or-rule">or use a token</div>
        </>
      )}

      {error && <div className="error-box">{error}</div>}

      <form onSubmit={submit}>
        <div className="field">
          <label htmlFor="token">Your Manthana token</label>
          <input
            id="token"
            type="password"
            autoFocus={!providers.length}
            value={token}
            onChange={(e) => setToken(e.target.value)}
            placeholder="eyJhbGciOi…"
          />
        </div>
        <button
          type="submit"
          className="button button-progressive button-wide"
          disabled={busy || !token}
        >
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
      </form>

      {!returnTo && (
        <p className="faint">
          Founders and the operator land on the console; engineers land on the team wiki.
        </p>
      )}
    </SignupShell>
  )
}

export default function LoginPage() {
  return (
    <Suspense>
      <LoginForm />
    </Suspense>
  )
}
