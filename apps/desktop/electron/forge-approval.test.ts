import crypto from 'node:crypto'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { describe, expect, it } from 'vitest'

import {
  canonicalizeForge,
  type ConfirmPort,
  createForgeApprovalController,
  displayIdentifier,
  FORGE_APPROVAL_SIGNING_DOMAIN_V1,
  forgeApprovalSigningBytes,
  type ForgeReviewEnvelope,
  validateReviewEnvelope
} from './forge-approval'
import { createProductionPermitController, type SafeStoragePort } from './production-permit'

class FakeSafeStorage implements SafeStoragePort {
  constructor(private readonly available = true) {}

  isEncryptionAvailable(): boolean {
    return this.available
  }

  encryptString(value: string): Buffer {
    return Buffer.from(`encrypted:${value}`, 'utf8')
  }

  decryptString(value: Buffer): string {
    const text = value.toString('utf8')

    if (!text.startsWith('encrypted:')) {
      throw new Error('not encrypted')
    }

    return text.slice('encrypted:'.length)
  }
}

class RecordingConfirm implements ConfirmPort {
  calls: { title: string; detail: string }[] = []
  constructor(private readonly answer: boolean) {}

  confirm(review: { title: string; detail: string }): boolean {
    this.calls.push(review)

    return this.answer
  }
}

const d = (seed: string): string => crypto.createHash('sha256').update(seed).digest('hex')
const FIXED_NOW = new Date('2026-11-28T18:00:00.500Z')

function envelope(): ForgeReviewEnvelope {
  return {
    schema: 'ares.desktop-forge-review-request/v1',
    validity_ms: 120_000,
    request: {
      request_id: 'forge-request-1',
      mission_id: 'mission-café-🧠',
      task_id: 'task-1',
      source_snapshot_digest: d('source'),
      policy_version: 'policy-v1',
      policy_digest: d('policy'),
      case_id: 'case-1',
      plan_id: 'plan-1',
      target_id: 'target-1',
      scope: 'paired-patch-test',
      method: 'paired_patch',
      promotion_class: 'p2',
      candidate_digest: d('candidate'),
      input_digest: d('input'),
      artifact_digests: [d('candidate'), d('other')],
      intent_digest: d('intent'),
      budget: { max_wall_time_ms: 20_000, max_output_bytes: 4096, max_artifact_bytes: 4096 }
    }
  }
}

function freshDir(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'ares-forge-approval-'))
}

function verifyRaw(publicKeyB64: string, bytes: Buffer, signature: number[]): boolean {
  // Raw 32-byte Ed25519 key -> SPKI DER for node:crypto.
  const spki = Buffer.concat([Buffer.from('302a300506032b6570032100', 'hex'), Buffer.from(publicKeyB64, 'base64')])
  const key = crypto.createPublicKey({ key: spki, format: 'der', type: 'spki' })

  return crypto.verify(null, bytes, key, Buffer.from(signature))
}

describe('Forge approval Electron signer', () => {
  it('signs the exact domain-separated bytes after explicit confirmation', () => {
    const dir = freshDir()
    const confirm = new RecordingConfirm(true)
    const controller = createForgeApprovalController(dir, new FakeSafeStorage(), confirm, () => FIXED_NOW)
    const witness = controller.requestSignedWitness(envelope())
    const enrollment = controller.publicKeyForEnrollment()

    expect(witness.signature).toHaveLength(64)
    expect(witness.key_id).toBe(enrollment.key_id)
    expect(witness.key_id.startsWith('ares-desktop-forge-ed25519-v1:')).toBe(true)
    // Main stamps whole-second times from its own clock.
    expect(witness.request.issued_at).toBe('2026-11-28T18:00:00Z')
    expect(witness.request.not_before).toBe('2026-11-28T18:00:00Z')
    expect(witness.request.expires_at).toBe('2026-11-28T18:02:00Z')
    expect(witness.request.schema).toBe('recursive-agent.forge-approval-request/v1')

    const bytes = forgeApprovalSigningBytes(witness.request, witness.key_id)
    expect(bytes.subarray(0, FORGE_APPROVAL_SIGNING_DOMAIN_V1.length).equals(FORGE_APPROVAL_SIGNING_DOMAIN_V1)).toBe(
      true
    )
    expect(verifyRaw(enrollment.public_key, bytes, witness.signature)).toBe(true)
    // Not valid over the undomained payload: domain separation is real.
    const undomained = Buffer.from(canonicalizeForge({ request: witness.request, key_id: witness.key_id }), 'utf8')
    expect(verifyRaw(enrollment.public_key, undomained, witness.signature)).toBe(false)

    // The operator saw every reviewed field and the exact signing-bytes hash.
    expect(confirm.calls).toHaveLength(1)
    const detail = confirm.calls[0].detail

    for (const value of [
      'recursive-agent.forge-approval-request/v1',
      'forge-request-1',
      // Non-ASCII identifiers are displayed escaped, never raw.
      'mission-caf\\u{E9}-\\u{1F9E0}',
      'task-1',
      'target-1',
      'paired-patch-test',
      'paired_patch',
      'p2',
      'case-1',
      'plan-1',
      'policy-v1',
      d('policy'),
      d('source'),
      d('candidate'),
      d('input'),
      d('other'),
      d('intent'),
      'wall 20000 ms, output 4096 B, artifacts 4096 B',
      '2026-11-28T18:00:00Z .. 2026-11-28T18:02:00Z',
      witness.key_id,
      crypto.createHash('sha256').update(bytes).digest('hex')
    ]) {
      expect(detail).toContain(value)
    }
  })

  it('declined confirmation produces no witness and creates no key', () => {
    const dir = freshDir()

    const controller = createForgeApprovalController(
      dir,
      new FakeSafeStorage(),
      new RecordingConfirm(false),
      () => FIXED_NOW
    )

    expect(() => controller.requestSignedWitness(envelope())).toThrow('operator declined')
    expect(fs.readdirSync(dir)).toEqual([])
  })

  it('refuses if the reviewed window expires while the native dialog is open', () => {
    const dir = freshDir()
    const times = [FIXED_NOW, new Date(FIXED_NOW.getTime() + 120_000)]

    const controller = createForgeApprovalController(
      dir,
      new FakeSafeStorage(),
      new RecordingConfirm(true),
      () => times.shift() ?? new Date(FIXED_NOW.getTime() + 120_000)
    )

    expect(() => controller.requestSignedWitness(envelope())).toThrow('validity window elapsed')
    expect(fs.readdirSync(dir)).toEqual([])
  })

  it('uses an independent key domain from the production signer', () => {
    const dir = freshDir()
    const storage = new FakeSafeStorage()
    const production = createProductionPermitController(dir, storage)
    const productionKey = production.publicKeyForEnrollment()
    const productionFile = path.join(dir, 'production-permit-signing-key.enc')
    const productionBytes = fs.readFileSync(productionFile)

    const forge = createForgeApprovalController(dir, storage, new RecordingConfirm(true), () => FIXED_NOW)
    const forgeKey = forge.publicKeyForEnrollment()

    expect(forgeKey.key_id).not.toBe(productionKey.key_id)
    expect(forgeKey.public_key).not.toBe(productionKey.verifier_enrollment.public_key)
    expect(fs.existsSync(path.join(dir, 'forge-approval-signing-key.enc'))).toBe(true)
    expect(fs.readFileSync(productionFile).equals(productionBytes)).toBe(true)
    expect((fs.statSync(path.join(dir, 'forge-approval-signing-key.enc')).mode & 0o777).toString(8)).toBe('600')
  })

  it('fails closed without encrypted safeStorage and writes nothing', () => {
    const dir = freshDir()

    const controller = createForgeApprovalController(
      dir,
      new FakeSafeStorage(false),
      new RecordingConfirm(true),
      () => FIXED_NOW
    )

    expect(() => controller.requestSignedWitness(envelope())).toThrow('safeStorage unavailable')
    expect(fs.readdirSync(dir)).toEqual([])
  })

  it('refuses stored key material whose id does not bind its public key', () => {
    const dir = freshDir()
    const storage = new FakeSafeStorage()
    const first = createForgeApprovalController(dir, storage, new RecordingConfirm(true), () => FIXED_NOW)
    first.publicKeyForEnrollment()

    const filename = path.join(dir, 'forge-approval-signing-key.enc')

    const stored = JSON.parse(storage.decryptString(fs.readFileSync(filename))) as {
      key_id: string
      private_key_pkcs8: string
      public_key_spki: string
    }

    stored.key_id = `ares-desktop-forge-ed25519-v1:${'0'.repeat(64)}`
    fs.writeFileSync(filename, storage.encryptString(JSON.stringify(stored)), { mode: 0o600 })

    const reopened = createForgeApprovalController(dir, storage, new RecordingConfirm(true), () => FIXED_NOW)

    expect(() => reopened.publicKeyForEnrollment()).toThrow('forge key id does not bind public key')
  })

  it('refuses renderer-built witnesses and smuggled authority fields', () => {
    const controller = createForgeApprovalController(
      freshDir(),
      new FakeSafeStorage(),
      new RecordingConfirm(true),
      () => FIXED_NOW
    )

    const base = envelope()

    const cases: unknown[] = [
      { ...base, signature: [1, 2, 3] },
      { ...base, key_id: 'attacker' },
      { request: { ...base.request }, key_id: 'k', signature: [1] },
      { ...base, request: { ...base.request, issued_at: '2026-01-01T00:00:00Z' } },
      { ...base, request: { ...base.request, expires_at: '2099-01-01T00:00:00Z' } },
      { ...base, request: { ...base.request, schema: 'recursive-agent.forge-approval-request/v1' } },
      { ...base, request: { ...base.request, budget: { ...base.request.budget, extra: 1 } } },
      { ...base, request: { ...base.request, unknown: true } },
      { ...base, schema: 'recursive-agent.desktop-production-approval-request/v1' }
    ]

    for (const input of cases) {
      expect(() => controller.requestSignedWitness(input)).toThrow('forge approval refused')
    }
  })

  it('refuses every validation bound the native verifier enforces', () => {
    const mutate = (change: (e: ForgeReviewEnvelope) => void): ForgeReviewEnvelope => {
      const e = structuredClone(envelope())
      change(e)

      return e
    }

    const bad: ForgeReviewEnvelope[] = [
      mutate(e => (e.validity_ms = 0)),
      mutate(e => (e.validity_ms = 300_001)),
      mutate(e => (e.validity_ms = 29_000)),
      mutate(e => (e.validity_ms = 60_500)),
      mutate(e => (e.request.request_id = '')),
      mutate(e => (e.request.scope = 'has space')),
      mutate(e => (e.request.case_id = 'tab\tchar')),
      mutate(e => (e.request.mission_id = '\ud800')),
      mutate(e => (e.request.target_id = 'x'.repeat(257))),
      mutate(e => (e.request.policy_digest = d('p').toUpperCase())),
      mutate(e => (e.request.candidate_digest = 'abc')),
      mutate(e => (e.request.artifact_digests = [])),
      mutate(e => (e.request.artifact_digests = Array(1) as unknown as string[])),
      mutate(e => (e.request.artifact_digests = [d('a'), d('a')])),
      mutate(e => (e.request.artifact_digests = Array.from({ length: 65 }, (_, i) => d(`a${i}`)))),
      mutate(e => ((e.request as { method: string }).method = 'oracle')),
      mutate(e => (e.request.budget.max_wall_time_ms = 0)),
      mutate(e => (e.request.budget.max_wall_time_ms = 30 * 60 * 1000 + 1)),
      mutate(e => (e.request.budget.max_output_bytes = 1024 * 1024 + 1)),
      mutate(e => (e.request.budget.max_artifact_bytes = 16 * 1024 * 1024 + 1)),
      mutate(e => (e.request.budget.max_output_bytes = 1.5))
    ]

    for (const input of bad) {
      expect(() => validateReviewEnvelope(input)).toThrow('forge approval refused')
    }

    expect(() => validateReviewEnvelope(envelope())).not.toThrow()
  })

  it('refuses C1/DEL control characters instead of diverging from Rust JCS', () => {
    expect(() => canonicalizeForge({ a: 'x\u0085y' })).toThrow('control character')
    expect(() => canonicalizeForge({ a: 'x\u007fy' })).toThrow('control character')
    // Same UTF-8 key ordering as the production canonicalizer.
    expect(canonicalizeForge({ '😀': 1, Z: 2 })).toBe('{"Z":2,"😀":1}')
  })

  it('emits a parity fixture for the native Rust verifier', () => {
    const out = process.env.FORGE_PARITY_FIXTURE_DIR

    if (!out) {
      return
    }

    const dir = freshDir()
    const storage = new FakeSafeStorage()
    const forge = createForgeApprovalController(dir, storage, new RecordingConfirm(true), () => new Date())
    const witness = forge.requestSignedWitness(envelope())
    const enrollment = forge.publicKeyForEnrollment()
    // A production-domain signature over the same Forge payload (undomained
    // bytes, production key) must be refused by the Forge verifier.
    const production = createProductionPermitController(dir, storage)
    const productionKey = production.publicKeyForEnrollment()

    const privatePkcs8 = JSON.parse(
      storage.decryptString(fs.readFileSync(path.join(dir, 'production-permit-signing-key.enc')))
    ).private_key_pkcs8 as string

    const productionSig = crypto.sign(
      null,
      Buffer.from(canonicalizeForge({ request: witness.request, key_id: witness.key_id }), 'utf8'),
      crypto.createPrivateKey({ key: Buffer.from(privatePkcs8, 'base64'), format: 'der', type: 'pkcs8' })
    )

    fs.mkdirSync(out, { recursive: true })
    fs.writeFileSync(
      path.join(out, 'forge-parity.json'),
      JSON.stringify({
        witness,
        enrollment,
        signing_bytes_hex: forgeApprovalSigningBytes(witness.request, witness.key_id).toString('hex'),
        production_key: productionKey.verifier_enrollment,
        production_signed_witness: { ...witness, signature: [...productionSig] }
      })
    )
  })

  it('pins the signing bytes to a golden vector reproduced by the Rust owner', () => {
    // Same bytes and SHA-256 were produced by the committed Rust
    // `forge_approval_signing_bytes` (evidence/r03/d-parity golden bin).
    const request = {
      schema: 'recursive-agent.forge-approval-request/v1' as const,
      ...envelope().request,
      request_id: 'golden-1',
      issued_at: '2026-11-28T18:00:00Z',
      not_before: '2026-11-28T18:00:00Z',
      expires_at: '2026-11-28T18:02:00Z'
    }

    const bytes = forgeApprovalSigningBytes(request, `ares-desktop-forge-ed25519-v1:${'0'.repeat(64)}`)

    expect(bytes.length).toBe(1222)
    expect(crypto.createHash('sha256').update(bytes).digest('hex')).toBe(
      '835276b6d008fb66b830e3e1d1eb07f7576dd48f755789879ecbf65fcbd6b5b6'
    )
  })

  it('renders identifiers unambiguously in the native review text', () => {
    expect(displayIdentifier('plain-id_1.2')).toBe('plain-id_1.2')
    expect(displayIdentifier('a\u202eb')).toBe('a\\u{202E}b')
    expect(displayIdentifier('a\u200bb')).toBe('a\\u{200B}b')
    expect(displayIdentifier('café')).toBe('caf\\u{E9}')
    expect(displayIdentifier('x\\y')).toBe('x\\u{5C}y')

    const confirm = new RecordingConfirm(true)
    const controller = createForgeApprovalController(freshDir(), new FakeSafeStorage(), confirm, () => FIXED_NOW)
    const input = envelope()
    input.request.target_id = 'safe\u202etxt.exe'
    const witness = controller.requestSignedWitness(input)
    const detail = confirm.calls[0].detail

    expect(witness.request.target_id).toBe('safe\u202etxt.exe')
    expect(detail).toContain('target_id: safe\\u{202E}txt.exe')
    expect(detail).not.toContain('\u202e')
    // The binding hash leads so platform truncation cannot hide it.
    expect(detail.startsWith('signing bytes sha256: ')).toBe(true)
  })

  it('never returns a witness with less than the minimum remaining validity', () => {
    const dir = freshDir()
    const times = [FIXED_NOW, new Date(FIXED_NOW.getTime() + 111_000)]

    const controller = createForgeApprovalController(
      dir,
      new FakeSafeStorage(),
      new RecordingConfirm(true),
      () => times.shift() ?? new Date(FIXED_NOW.getTime() + 111_000)
    )

    expect(() => controller.requestSignedWitness(envelope())).toThrow('validity window elapsed')
    expect(fs.readdirSync(dir)).toEqual([])
  })

  it('leaves no temporary key file behind when the final rename fails', () => {
    const dir = freshDir()
    const target = path.join(dir, 'forge-approval-signing-key.enc')

    // Encrypting happens after the existence check; occupying the target with
    // a non-empty directory at that moment makes the atomic rename fail.
    class RenameBlockingStorage extends FakeSafeStorage {
      encryptString(value: string): Buffer {
        fs.mkdirSync(path.join(target, 'occupied'), { recursive: true })

        return super.encryptString(value)
      }
    }

    const controller = createForgeApprovalController(
      dir,
      new RenameBlockingStorage(),
      new RecordingConfirm(true),
      () => FIXED_NOW
    )

    expect(() => controller.publicKeyForEnrollment()).toThrow()
    expect(fs.readdirSync(dir)).toEqual(['forge-approval-signing-key.enc'])
  })

  it('publicKeyForEnrollment never creates a key without explicit confirmation', () => {
    const dir = freshDir()
    const confirm = new RecordingConfirm(false)
    const controller = createForgeApprovalController(dir, new FakeSafeStorage(), confirm, () => FIXED_NOW)

    expect(() => controller.publicKeyForEnrollment()).toThrow('operator declined key creation')
    expect(confirm.calls).toHaveLength(1)
    expect(confirm.calls[0].title).toBe('Create a new Forge approval signing key?')
    expect(fs.readdirSync(dir)).toEqual([])
  })

  it('publicKeyForEnrollment returns an existing key without asking again', () => {
    const dir = freshDir()
    const storage = new FakeSafeStorage()
    const creator = createForgeApprovalController(dir, storage, new RecordingConfirm(true), () => FIXED_NOW)
    const created = creator.publicKeyForEnrollment()

    const confirm = new RecordingConfirm(false)
    const reopened = createForgeApprovalController(dir, storage, confirm, () => FIXED_NOW)

    expect(reopened.publicKeyForEnrollment()).toEqual(created)
    expect(confirm.calls).toHaveLength(0)
  })

  it.each(['basic_text', 'unknown'])('refuses the weak %s safeStorage backend and writes nothing', backend => {
    const dir = freshDir()

    class WeakBackendStorage extends FakeSafeStorage {
      selectedBackend(): string {
        return backend
      }
    }

    const confirm = new RecordingConfirm(true)
    const controller = createForgeApprovalController(dir, new WeakBackendStorage(), confirm, () => FIXED_NOW)

    expect(() => controller.requestSignedWitness(envelope())).toThrow(`safeStorage backend ${backend}`)
    expect(() => controller.publicKeyForEnrollment()).toThrow(`safeStorage backend ${backend}`)
    expect(confirm.calls).toHaveLength(0)
    expect(fs.readdirSync(dir)).toEqual([])
  })

  it('accepts a real OS secret-store backend', () => {
    class KeyringStorage extends FakeSafeStorage {
      selectedBackend(): string {
        return 'gnome_libsecret'
      }
    }

    const controller = createForgeApprovalController(
      freshDir(),
      new KeyringStorage(),
      new RecordingConfirm(true),
      () => FIXED_NOW
    )

    expect(controller.requestSignedWitness(envelope()).signature).toHaveLength(64)
  })

  it('refuses a second confirmation while one is already open', () => {
    const dir = freshDir()
    let nested: unknown

    // The native dialog pumps a nested loop: simulate a re-entrant request
    // arriving while the first confirmation is still open.
    const reentrant: ConfirmPort = {
      confirm: () => {
        try {
          controller.requestSignedWitness(envelope())
        } catch (error) {
          nested = error
        }

        return false
      }
    }

    const controller = createForgeApprovalController(dir, new FakeSafeStorage(), reentrant, () => FIXED_NOW)

    expect(() => controller.requestSignedWitness(envelope())).toThrow('operator declined')
    expect(String(nested)).toContain('another Forge confirmation is already open')
    expect(fs.readdirSync(dir)).toEqual([])
  })

  it('treats a non-true confirm result and a throwing confirm as refusal', () => {
    for (const answer of [1, 'yes', undefined, null] as unknown[]) {
      const dir = freshDir()
      const port = { confirm: () => answer } as unknown as ConfirmPort
      const controller = createForgeApprovalController(dir, new FakeSafeStorage(), port, () => FIXED_NOW)

      expect(() => controller.requestSignedWitness(envelope())).toThrow('operator declined')
      expect(fs.readdirSync(dir)).toEqual([])
    }

    const dir = freshDir()

    const throwing: ConfirmPort = {
      confirm: () => {
        throw new Error('dialog crashed')
      }
    }

    const controller = createForgeApprovalController(dir, new FakeSafeStorage(), throwing, () => FIXED_NOW)

    expect(() => controller.requestSignedWitness(envelope())).toThrow('dialog crashed')
    expect(fs.readdirSync(dir)).toEqual([])
    // The single-flight guard is released after a throw.
    expect(() => controller.requestSignedWitness(envelope())).toThrow('dialog crashed')
  })
})
