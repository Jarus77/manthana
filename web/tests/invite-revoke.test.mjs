import assert from 'node:assert/strict'
import test from 'node:test'
import { revokeConsoleInvite } from '../lib/api.ts'

for (const [shape, invite, identifier] of [
  ['v0.7.9 code', { code: 'legacy-code' }, { code: 'legacy-code' }],
  ['handle', { revoke_id: 'handle' }, { revoke_id: 'handle' }],
  ['handle with code', { revoke_id: 'handle', code: 'secret' }, { revoke_id: 'handle' }],
]) {
  test(`revokes a listed invite using its ${shape}`, async (t) => {
    t.mock.method(globalThis, 'fetch', async (url, request) => {
      assert.equal(url, '/ui/api/console/invites/revoke')
      assert.equal(request.method, 'POST')
      assert.deepEqual(JSON.parse(request.body), { org_id: 'one', ...identifier })
      return Response.json({ revoked: identifier.revoke_id ?? identifier.code })
    })
    await revokeConsoleInvite('one', invite)
  })
}

test('reports an unconfirmed revoke when an old replica receives a handle', async (t) => {
  t.mock.method(globalThis, 'fetch', async (_url, request) => {
    // v0.7.9 ignores revoke_id and echoes the code it received (defaulting to empty).
    return Response.json({ revoked: JSON.parse(request.body).code ?? '' })
  })
  await assert.rejects(revokeConsoleInvite('one', { revoke_id: 'handle' }), /confirm/i)
})

test('rejects confirmation for a different invite', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => Response.json({ revoked: 'other' }))
  await assert.rejects(revokeConsoleInvite('one', { code: 'legacy-code' }), /confirm/i)
})
