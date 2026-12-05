'use client'

import { useState, type FormEvent } from 'react'
import { SignupShell } from '@/components/signup/Shell'
import { ApiError, signupPost } from '@/lib/api'

export default function VerifyMailbox() {
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function verify(event: FormEvent) {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      const result = await signupPost<{ next: string }>('/verify', { code })
      window.location.href = result.next
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Could not verify the code. Please try again.')
      setBusy(false)
    }
  }

  return (
    <SignupShell>
      <h2 className="first">Verify your email</h2>
      <p>Enter the code we emailed you in this browser. It expires in 10 minutes.</p>
      <form onSubmit={verify}>
        <div className="field">
          <label htmlFor="code">Verification code</label>
          <input id="code" value={code} autoComplete="one-time-code" autoCapitalize="none"
            spellCheck={false} onChange={(event) => setCode(event.target.value)} required />
        </div>
        {error && <p className="error-box" role="alert">{error}</p>}
        <button type="submit" className="button button-progressive" disabled={busy}>
          {busy ? 'Verifying…' : 'Verify email'}
        </button>
      </form>
    </SignupShell>
  )
}
