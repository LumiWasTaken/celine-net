/* Confirm access prompt bus: request() in lib/api.ts asks here on 403 proof_needed and
   ProveHost (views/settings/Prove.tsx) opens the dialog. Concurrent callers share one
   prompt and one answer. */
export const PROOF_NEEDED = 'proof_needed'

type ProveHandler = () => Promise<boolean>

let handler: ProveHandler | null = null
let pending: Promise<boolean> | null = null

export function registerProveHandler(fn: ProveHandler | null): () => void {
  handler = fn
  return () => { if (handler === fn) handler = null }
}

export function askProof(): Promise<boolean> {
  if (!handler) return Promise.resolve(false)
  if (!pending) {
    pending = handler().finally(() => { pending = null })
  }
  return pending
}
