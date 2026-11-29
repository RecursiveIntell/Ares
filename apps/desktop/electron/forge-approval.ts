import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'

import type { SafeStoragePort } from './production-permit'

/**
 * Storage port for the Forge key. `selectedBackend` is supplied on Linux only
 * (Electron `safeStorage.getSelectedStorageBackend()`); a backend that is not a
 * real OS secret store (`basic_text`, `unknown`) is refused for this authority
 * key even when `isEncryptionAvailable()` is true.
 */
export interface ForgeSafeStoragePort extends SafeStoragePort {
  selectedBackend?: () => string
}

/** Backends that do not protect the key with an OS secret store. */
export const WEAK_FORGE_STORAGE_BACKENDS: readonly string[] = ['basic_text', 'unknown']

/**
 * R03 Forge approval signer (Electron main only).
 *
 * Independent key domain from the production `write_file` signer: its own
 * encrypted key file and key-id prefix. The renderer submits only a closed
 * review envelope; main validates it with the same rules as the native Rust
 * verifier, stamps the validity window from its own clock, requires an
 * explicit main-process confirmation, and signs the exact domain-separated
 * bytes the daemon verifies:
 *
 *   FORGE_APPROVAL_SIGNING_DOMAIN_V1 || JCS({ request, key_id })
 *
 * A signed witness authorizes nothing by itself; the daemon still verifies it
 * against its separately enrolled Forge key and issues a durable one-shot
 * permit.
 */

export const FORGE_APPROVAL_REQUEST_SCHEMA_V1 = 'recursive-agent.forge-approval-request/v1'
export const FORGE_REVIEW_ENVELOPE_SCHEMA_V1 = 'ares.desktop-forge-review-request/v1'
export const FORGE_APPROVAL_SIGNING_DOMAIN_V1 = Buffer.from('recursive-agent/forge-approval/v1\0', 'utf8')

const KEY_FILE = 'forge-approval-signing-key.enc'
const KEY_ID_PREFIX = 'ares-desktop-forge-ed25519-v1:'
const MAX_VALIDITY_MS = 5 * 60 * 1000
// Signer-side policy (stricter than the verifier): whole seconds only, long
// enough to review, and a witness is never returned with less than this much
// validity left after confirmation.
const MIN_VALIDITY_MS = 30 * 1000
const MIN_REMAINING_AFTER_CONFIRM_SECONDS = 10
const MAX_WALL_TIME_MS = 30 * 60 * 1000
const MAX_OUTPUT_BYTES = 1024 * 1024
const MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
const MAX_ARTIFACTS = 64
const MAX_IDENTIFIER_BYTES = 256

export interface ForgeBudget {
  max_wall_time_ms: number
  max_output_bytes: number
  max_artifact_bytes: number
}

/** Exact reviewed request; field set mirrors `ForgeApprovalRequestV1`. */
export interface ForgeApprovalRequest {
  schema: typeof FORGE_APPROVAL_REQUEST_SCHEMA_V1
  request_id: string
  mission_id: string
  task_id: string
  source_snapshot_digest: string
  policy_version: string
  policy_digest: string
  case_id: string
  plan_id: string
  target_id: string
  scope: string
  method: 'paired_patch'
  promotion_class: string
  candidate_digest: string
  input_digest: string
  artifact_digests: string[]
  intent_digest: string
  budget: ForgeBudget
  issued_at: string
  not_before: string
  expires_at: string
}

/** What the renderer may submit. No timestamps, key id or signature. */
export interface ForgeReviewEnvelope {
  schema: typeof FORGE_REVIEW_ENVELOPE_SCHEMA_V1
  validity_ms: number
  request: Omit<ForgeApprovalRequest, 'schema' | 'issued_at' | 'not_before' | 'expires_at'>
}

export interface ForgeApprovalWitness {
  request: ForgeApprovalRequest
  key_id: string
  signature: number[]
}

/** Main-process human confirmation. Returns true only on explicit approval. */
export interface ConfirmPort {
  confirm(review: { title: string; detail: string }): boolean
}

export interface ForgeApprovalController {
  requestSignedWitness(envelope: unknown): ForgeApprovalWitness
  /**
   * Public key for a separately approved daemon enrollment. Never creates a
   * key silently: if none exists, a new key is generated only after an explicit
   * main-process confirmation, and a decline leaves nothing on disk.
   */
  publicKeyForEnrollment(): { key_id: string; public_key: string; public_key_sha256: string }
}

interface StoredKey {
  key_id: string
  private_key_pkcs8: string
  public_key_spki: string
}

function validateStoredKey(value: unknown): StoredKey {
  const stored = requireExactKeys(value, ['key_id', 'private_key_pkcs8', 'public_key_spki'], 'stored Forge key')

  if (
    typeof stored.key_id !== 'string' ||
    typeof stored.private_key_pkcs8 !== 'string' ||
    typeof stored.public_key_spki !== 'string' ||
    !stored.key_id.startsWith(KEY_ID_PREFIX)
  ) {
    refuse('forge key material malformed')
  }

  const privateDer = Buffer.from(stored.private_key_pkcs8, 'base64')
  const publicDer = Buffer.from(stored.public_key_spki, 'base64')

  if (
    privateDer.length === 0 ||
    publicDer.length === 0 ||
    privateDer.toString('base64') !== stored.private_key_pkcs8 ||
    publicDer.toString('base64') !== stored.public_key_spki
  ) {
    refuse('forge key material malformed')
  }

  let privateKey: crypto.KeyObject
  let publicKey: crypto.KeyObject

  try {
    privateKey = crypto.createPrivateKey({ key: privateDer, format: 'der', type: 'pkcs8' })
    publicKey = crypto.createPublicKey({ key: publicDer, format: 'der', type: 'spki' })
  } catch {
    return refuse('forge key material malformed')
  }

  const derivedSpki = crypto.createPublicKey(privateKey).export({ format: 'der', type: 'spki' })

  if (
    privateKey.asymmetricKeyType !== 'ed25519' ||
    publicKey.asymmetricKeyType !== 'ed25519' ||
    !Buffer.from(derivedSpki).equals(publicDer)
  ) {
    refuse('forge private/public key mismatch')
  }

  if (stored.key_id !== `${KEY_ID_PREFIX}${sha256Hex(publicDer)}`) {
    refuse('forge key id does not bind public key')
  }

  return {
    key_id: stored.key_id,
    private_key_pkcs8: stored.private_key_pkcs8,
    public_key_spki: stored.public_key_spki
  }
}

const REQUEST_FIELDS = [
  'request_id',
  'mission_id',
  'task_id',
  'source_snapshot_digest',
  'policy_version',
  'policy_digest',
  'case_id',
  'plan_id',
  'target_id',
  'scope',
  'method',
  'promotion_class',
  'candidate_digest',
  'input_digest',
  'artifact_digests',
  'intent_digest',
  'budget'
] as const

const IDENTIFIER_FIELDS = [
  'request_id',
  'mission_id',
  'task_id',
  'policy_version',
  'case_id',
  'plan_id',
  'target_id',
  'scope',
  'promotion_class'
] as const

const DIGEST_FIELDS = [
  'source_snapshot_digest',
  'policy_digest',
  'candidate_digest',
  'input_digest',
  'intent_digest'
] as const

function refuse(reason: string): never {
  throw new Error(`forge approval refused: ${reason}`)
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return (
    typeof value === 'object' &&
    value !== null &&
    !Array.isArray(value) &&
    Object.getPrototypeOf(value) === Object.prototype
  )
}

function requireExactKeys(value: unknown, keys: readonly string[], where: string): Record<string, unknown> {
  if (!isPlainObject(value)) {
    refuse(`${where} must be an object`)
  }

  const actual = Object.keys(value).sort()
  const expected = [...keys].sort()

  if (actual.length !== expected.length || actual.some((key, index) => key !== expected[index])) {
    refuse(`${where} fields must be exactly ${expected.join(',')}`)
  }

  return value
}

function validIdentifier(value: unknown): value is string {
  return (
    typeof value === 'string' &&
    value.length > 0 &&
    Buffer.byteLength(value, 'utf8') <= MAX_IDENTIFIER_BYTES &&
    // Rust strings cannot represent unpaired UTF-16 surrogates. Electron IPC
    // can carry them in JS strings, but a later JSON/Rust roundtrip cannot.
    !hasUnpairedSurrogate(value) &&
    // Rust rejects `char::is_control()` (Cc) and `char::is_whitespace()`.
    !/[\p{Cc}\p{White_Space}]/u.test(value)
  )
}

function hasUnpairedSurrogate(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const unit = value.charCodeAt(index)

    if (unit >= 0xd800 && unit <= 0xdbff) {
      const next = value.charCodeAt(index + 1)

      if (!(next >= 0xdc00 && next <= 0xdfff)) {
        return true
      }

      index += 1

      continue
    }

    if (unit >= 0xdc00 && unit <= 0xdfff) {
      return true
    }
  }

  return false
}

function validDigest(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{64}$/.test(value)
}

function boundedInteger(value: unknown, max: number): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 && value <= max
}

/** Exact shape the Rust verifier accepts; refuse anything else before signing. */
export function validateReviewEnvelope(envelope: unknown): ForgeReviewEnvelope {
  const outer = requireExactKeys(envelope, ['schema', 'validity_ms', 'request'], 'envelope')

  if (outer.schema !== FORGE_REVIEW_ENVELOPE_SCHEMA_V1) {
    refuse('unsupported envelope schema')
  }

  if (
    !boundedInteger(outer.validity_ms, MAX_VALIDITY_MS) ||
    outer.validity_ms < MIN_VALIDITY_MS ||
    outer.validity_ms % 1000 !== 0
  ) {
    refuse('validity_ms out of bounds')
  }

  const request = requireExactKeys(outer.request, REQUEST_FIELDS, 'request')

  for (const field of IDENTIFIER_FIELDS) {
    if (!validIdentifier(request[field])) {
      refuse(`invalid identifier ${field}`)
    }
  }

  for (const field of DIGEST_FIELDS) {
    if (!validDigest(request[field])) {
      refuse(`non-canonical digest ${field}`)
    }
  }

  if (request.method !== 'paired_patch') {
    refuse('unsupported method')
  }

  const artifacts = request.artifact_digests

  if (!Array.isArray(artifacts) || artifacts.length === 0 || artifacts.length > MAX_ARTIFACTS) {
    refuse('artifact digest count out of bounds')
  }

  const artifactsAreDenseAndCanonical =
    Object.keys(artifacts).length === artifacts.length && artifacts.every(validDigest)

  if (!artifactsAreDenseAndCanonical || new Set(artifacts).size !== artifacts.length) {
    refuse('artifact digests must be unique canonical digests')
  }

  const budget = requireExactKeys(
    request.budget,
    ['max_wall_time_ms', 'max_output_bytes', 'max_artifact_bytes'],
    'budget'
  )

  if (
    !boundedInteger(budget.max_wall_time_ms, MAX_WALL_TIME_MS) ||
    !boundedInteger(budget.max_output_bytes, MAX_OUTPUT_BYTES) ||
    !boundedInteger(budget.max_artifact_bytes, MAX_ARTIFACT_BYTES)
  ) {
    refuse('budget out of bounds')
  }

  return envelope as ForgeReviewEnvelope
}

/** RFC 8785 subset used by the native owner: keys sorted by UTF-8 bytes. */
export function canonicalizeForge(value: unknown): string {
  if (value === null || typeof value === 'boolean') {
    return JSON.stringify(value)
  }

  if (typeof value === 'string') {
    // Rust escapes every `char::is_control()` (U+0000–U+001F, U+007F–U+009F);
    // JSON.stringify does not escape U+007F–U+009F. Valid Forge payloads never
    // contain them, so refuse rather than risk a byte divergence.
    if (/[\u007f-\u009f]/u.test(value)) {
      refuse('string contains a C1/DEL control character')
    }

    return JSON.stringify(value)
  }

  if (typeof value === 'number') {
    if (!Number.isSafeInteger(value)) {
      refuse('payload numbers must be safe integers')
    }

    return JSON.stringify(value)
  }

  if (Array.isArray(value)) {
    return `[${value.map(canonicalizeForge).join(',')}]`
  }

  if (isPlainObject(value)) {
    const entries = Object.entries(value).sort(([a], [b]) =>
      Buffer.compare(Buffer.from(a, 'utf8'), Buffer.from(b, 'utf8'))
    )

    return `{${entries.map(([key, item]) => `${canonicalizeForge(key)}:${canonicalizeForge(item)}`).join(',')}}`
  }

  return refuse('unsupported payload value')
}

/** Exact bytes the daemon verifies for (request, key_id). */
export function forgeApprovalSigningBytes(request: ForgeApprovalRequest, keyId: string): Buffer {
  return Buffer.concat([
    FORGE_APPROVAL_SIGNING_DOMAIN_V1,
    Buffer.from(canonicalizeForge({ request, key_id: keyId }), 'utf8')
  ])
}

function sha256Hex(value: Buffer): string {
  return crypto.createHash('sha256').update(value).digest('hex')
}

/** Whole-second UTC RFC 3339 in chrono's serde form (`...:SSZ`). */
function rustSecondDateTime(epochSeconds: number): string {
  return `${new Date(epochSeconds * 1000).toISOString().slice(0, 19)}Z`
}

/**
 * Unambiguous display form for an identifier. Identifiers may legally hold
 * any non-control, non-whitespace Unicode, including bidi overrides (U+202E),
 * zero-width and confusable characters that would let the native dialog show
 * text other than what is signed. Anything outside printable ASCII is shown
 * as an explicit `\u{XXXX}` escape, so the reviewed text is a faithful,
 * reversible rendering of the signed bytes.
 */
export function displayIdentifier(value: string): string {
  let out = ''

  for (const char of value) {
    const code = char.codePointAt(0) ?? 0

    out += code >= 0x21 && code <= 0x7e && char !== '\\' ? char : `\\u{${code.toString(16).toUpperCase()}}`
  }

  return out
}

function reviewText(
  request: ForgeApprovalRequest,
  keyId: string,
  signingSha256: string
): { title: string; detail: string } {
  const id = displayIdentifier

  // The signing-bytes hash leads: it binds every field even if a platform
  // dialog truncates the long tail (up to 64 artifact digests).
  const lines = [
    `signing bytes sha256: ${signingSha256}`,
    `signing key: ${id(keyId)}`,
    `request schema: ${request.schema}`,
    `request_id: ${id(request.request_id)}`,
    `mission_id: ${id(request.mission_id)}`,
    `task_id: ${id(request.task_id)}`,
    `target_id: ${id(request.target_id)}`,
    `scope: ${id(request.scope)}`,
    `method: ${request.method}`,
    `promotion_class: ${id(request.promotion_class)}`,
    `case_id / plan_id: ${id(request.case_id)} / ${id(request.plan_id)}`,
    `policy: ${id(request.policy_version)} ${request.policy_digest}`,
    `source snapshot: ${request.source_snapshot_digest}`,
    `candidate: ${request.candidate_digest}`,
    `staged input: ${request.input_digest}`,
    `intent: ${request.intent_digest}`,
    `budget: wall ${request.budget.max_wall_time_ms} ms, output ${request.budget.max_output_bytes} B, artifacts ${request.budget.max_artifact_bytes} B`,
    `valid: ${request.not_before} .. ${request.expires_at}`,
    `artifacts (${request.artifact_digests.length}): ${request.artifact_digests.join(', ')}`
  ]

  return {
    title: 'Approve one Forge paired-patch execution?',
    detail: lines.join('\n')
  }
}

export function createForgeApprovalController(
  userDataDir: string,
  storage: ForgeSafeStoragePort,
  confirm: ConfirmPort,
  clock: () => Date = () => new Date()
): ForgeApprovalController {
  let cached: StoredKey | undefined
  // A synchronous native dialog pumps a nested event loop on some platforms;
  // never stack a second Forge confirmation behind an open one.
  let confirmationOpen = false

  const filename = path.join(userDataDir, KEY_FILE)

  const requireSecureStorage = (): void => {
    if (!storage.isEncryptionAvailable()) {
      refuse('safeStorage unavailable')
    }

    const backend = storage.selectedBackend?.()

    if (backend !== undefined && WEAK_FORGE_STORAGE_BACKENDS.includes(backend)) {
      refuse(`safeStorage backend ${backend} is not an OS secret store`)
    }
  }

  const confirmOnce = (review: { title: string; detail: string }): boolean => {
    if (confirmationOpen) {
      refuse('another Forge confirmation is already open')
    }

    confirmationOpen = true

    try {
      return confirm.confirm(review) === true
    } finally {
      confirmationOpen = false
    }
  }

  const readStored = (): StoredKey => {
    return validateStoredKey(JSON.parse(storage.decryptString(fs.readFileSync(filename))))
  }

  const persistStored = (stored: StoredKey): void => {
    fs.mkdirSync(userDataDir, { recursive: true, mode: 0o700 })
    const temporary = `${filename}.tmp-${process.pid}-${crypto.randomBytes(8).toString('hex')}`

    try {
      fs.writeFileSync(temporary, storage.encryptString(JSON.stringify(stored)), { mode: 0o600, flag: 'wx' })
      fs.renameSync(temporary, filename)
    } finally {
      fs.rmSync(temporary, { force: true })
    }

    fs.chmodSync(filename, 0o600)
    cached = stored
  }

  const generateStored = (): StoredKey => {
    const pair = crypto.generateKeyPairSync('ed25519')
    const privateKey = pair.privateKey.export({ format: 'der', type: 'pkcs8' })
    const publicKey = pair.publicKey.export({ format: 'der', type: 'spki' })

    return {
      key_id: `${KEY_ID_PREFIX}${sha256Hex(publicKey)}`,
      private_key_pkcs8: privateKey.toString('base64'),
      public_key_spki: publicKey.toString('base64')
    }
  }

  const loadOrConfirmCreate = (): StoredKey => {
    requireSecureStorage()

    if (cached) {
      return cached
    }

    if (fs.existsSync(filename)) {
      cached = readStored()

      return cached
    }

    const stored = generateStored()

    const approved = confirmOnce({
      title: 'Create a new Forge approval signing key?',
      detail: [
        'No Forge approval key exists. Creating one does not enroll it anywhere;',
        'enrollment with a daemon is a separate operator action.',
        '',
        `key id: ${stored.key_id}`
      ].join('\n')
    })

    if (!approved) {
      refuse('operator declined key creation')
    }

    if (fs.existsSync(filename)) {
      refuse('forge key was concurrently created; retry')
    }

    persistStored(stored)

    return stored
  }

  const prepareSigningKey = (): { stored: StoredKey; persistIfNew: () => void } => {
    requireSecureStorage()

    if (cached) {
      return { stored: cached, persistIfNew: () => undefined }
    }

    if (fs.existsSync(filename)) {
      cached = readStored()

      return { stored: cached, persistIfNew: () => undefined }
    }

    // A new signing key stays in memory until the native confirmation is
    // accepted. Declined review must not leave a dormant authority key behind.
    const stored = generateStored()

    return {
      stored,
      persistIfNew: () => {
        if (fs.existsSync(filename)) {
          refuse('forge key was concurrently created; retry review')
        }

        persistStored(stored)
      }
    }
  }

  return {
    requestSignedWitness(input) {
      const envelope = validateReviewEnvelope(input)
      const { stored, persistIfNew } = prepareSigningKey()
      const nowSeconds = Math.floor(clock().getTime() / 1000)
      const validitySeconds = Math.floor(envelope.validity_ms / 1000)

      if (validitySeconds <= 0) {
        refuse('validity_ms must be at least one second')
      }

      const issued = rustSecondDateTime(nowSeconds)

      const request: ForgeApprovalRequest = {
        schema: FORGE_APPROVAL_REQUEST_SCHEMA_V1,
        ...envelope.request,
        artifact_digests: [...envelope.request.artifact_digests],
        budget: { ...envelope.request.budget },
        issued_at: issued,
        not_before: issued,
        expires_at: rustSecondDateTime(nowSeconds + validitySeconds)
      }

      const bytes = forgeApprovalSigningBytes(request, stored.key_id)

      if (!confirmOnce(reviewText(request, stored.key_id, sha256Hex(bytes)))) {
        refuse('operator declined')
      }

      // A synchronous native dialog can remain open beyond the validity
      // window. Never return a witness whose reviewed interval has elapsed
      // while the operator was deciding.
      const confirmedAtSeconds = Math.floor(clock().getTime() / 1000)

      if (
        confirmedAtSeconds < nowSeconds ||
        confirmedAtSeconds > nowSeconds + validitySeconds - MIN_REMAINING_AFTER_CONFIRM_SECONDS
      ) {
        refuse('approval validity window elapsed during confirmation')
      }

      persistIfNew()

      const privateKey = crypto.createPrivateKey({
        key: Buffer.from(stored.private_key_pkcs8, 'base64'),
        format: 'der',
        type: 'pkcs8'
      })

      return { request, key_id: stored.key_id, signature: [...crypto.sign(null, bytes, privateKey)] }
    },
    publicKeyForEnrollment() {
      const stored = loadOrConfirmCreate()
      const spki = Buffer.from(stored.public_key_spki, 'base64')
      const jwk = crypto.createPublicKey({ key: spki, format: 'der', type: 'spki' }).export({ format: 'jwk' })

      if (typeof jwk.x !== 'string') {
        refuse('forge key cannot be exported as raw Ed25519 bytes')
      }

      const raw = Buffer.from(jwk.x, 'base64url')

      if (raw.length !== 32) {
        refuse('forge verifier key has unexpected length')
      }

      return { key_id: stored.key_id, public_key: raw.toString('base64'), public_key_sha256: sha256Hex(spki) }
    }
  }
}
