import { describe, expect, it } from 'vitest'
import { localRoomReturn } from './room-navigation'

describe('localRoomReturn', () => {
  it('keeps a local result and typed source selector', () => {
    const path = '/rooms/o/a/threads/t?result=answer&source=note%3Ahandbook'
    expect(localRoomReturn(path)).toBe(path)
  })

  it('preserves encoded delimiters and literal percent signs in opaque IDs', () => {
    const path = '/rooms/o%23x/r%3F/threads/50%25?result=a%23&source=note%3A50%25'
    expect(localRoomReturn(path)).toBe(path)
  })

  it.each([
    '//elsewhere.test/rooms/a',
    'https://elsewhere.test/rooms',
    '/rooms/../../console',
    '/rooms/o/%2e%2e',
    '/rooms/o/%5cfoo',
    '/rooms/o/r/threads/t?next=https://example.com',
    '/rooms?result=x',
    '/rooms/o/r/threads/t?source=session:x',
    '/rooms/o/r/threads/t?result=a&result=b',
  ])('rejects %s', (path) => {
    expect(localRoomReturn(path)).toBeNull()
  })
})
