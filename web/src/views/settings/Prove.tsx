/* Confirm access: sensitive actions (login methods, recovery codes, tokens, the app's
   address, Bastet's rules, turning Guard off for a chat) need a proof from the last
   minutes (server/celine/auth/routes.py). request() in lib/api.ts asks through
   lib/prove.ts on 403 proof_needed; ProveHost opens this dialog (the login's own ways: a
   passkey, the password, the PIN, whichever exist) and, once proved, request() retries. */
import { useEffect, useState } from 'react'
import { Fingerprint } from 'lucide-react'
import { authApi } from '../../lib/api'
import { securityApi } from '../../lib/passkey'
import { registerProveHandler } from '../../lib/prove'
import { useAction } from '../../lib/useAction'
import { useResource } from '../../lib/useResource'
import { Button, Dialog, Field, InlineError, Input, LoadingRow, PinInput, Segmented } from '../../ui'

const PIN_LENGTH = 8
const WORD = { password: 'Password', pin: 'PIN' } as const

export function ProveHost() {
  const [asking, setAsking] = useState<{ resolve: (proved: boolean) => void } | null>(null)
  useEffect(() => registerProveHandler(() => new Promise<boolean>(resolve => {
    setAsking({ resolve })
  })), [])
  if (!asking) return null
  const finish = (proved: boolean) => {
    setAsking(null)
    asking.resolve(proved)
  }
  return <Prove onDone={finish} />
}

function Prove({ onDone }: { onDone: (proved: boolean) => void }) {
  const status = useResource(() => authApi.status(), [])
  const methods = status.data?.methods ?? []
  const typed = methods.filter((m): m is 'password' | 'pin' => m !== 'passkey')
  const [picked, setPicked] = useState<'password' | 'pin' | null>(null)
  const kind = picked ?? typed[0] ?? null
  const [secret, setSecret] = useState('')
  const passkey = useAction(async () => { await securityApi.proveWithPasskey(); onDone(true) })
  const send = useAction(async () => {
    try { await securityApi.prove(kind!, secret) } catch (e) { if (kind === 'pin') setSecret(''); throw e }
    onDone(true)
  })
  const busy = passkey.busy || send.busy
  const ready = kind === 'pin' ? secret.length === PIN_LENGTH : secret.length > 0
  return (
    <Dialog title="Confirm access" size="sm" onClose={() => onDone(false)} dismissable={!busy}
            actions={<>
              <Button onClick={() => onDone(false)} disabled={busy}>Cancel</Button>
              {kind && <Button variant="primary" loading={send.busy} disabled={!ready || passkey.busy} onClick={() => void send.run()}>Confirm</Button>}
            </>}>
      {status.error && <InlineError message={status.error} onRetry={status.reload} />}
      {!status.data && status.loading && <LoadingRow />}
      {methods.includes('passkey') && (
        <Button icon={Fingerprint} loading={passkey.busy} disabled={send.busy} onClick={() => void passkey.run()}>Use passkey</Button>
      )}
      {passkey.error && <InlineError compact message={passkey.error} />}
      {typed.length > 1 && (
        <Segmented label="Login" value={kind!} onChange={k => { setPicked(k); setSecret(''); send.clear() }}
                   options={typed.map(k => ({ value: k, label: WORD[k] }))} />
      )}
      {kind && (
        <form onSubmit={e => { e.preventDefault(); if (ready) void send.run() }}>
          <Field label={WORD[kind]} error={send.error} group={kind === 'pin'}>
            {kind === 'pin'
              ? <PinInput key="pin" value={secret} onChange={setSecret} length={PIN_LENGTH} label={WORD[kind]} invalid={!!send.error} autoFocus />
              : <Input key="password" type="password" autoComplete="current-password" value={secret} invalid={!!send.error} autoFocus
                       onChange={e => setSecret(e.target.value)} />}
          </Field>
        </form>
      )}
    </Dialog>
  )
}
