export interface DeviceKeyIdentity {
  readonly publicKeyB64u: string;
  readonly fingerprintSha256: string;
  readonly persistent?: boolean;
  readonly signBytes: (message: Uint8Array) => Promise<string>;
}

export type StepUpAssertionProvider = (params: {
  readonly companyId: string;
  readonly challengeId: string;
  readonly canonicalDigestSha256: string;
}) => Promise<string>;

export type StepUpCredentialKind = "webauthn_uv" | "local_dev_key" | "none";

export interface StepUpCredentialEnrollment {
  readonly kind: StepUpCredentialKind;
  readonly credentialId: string | null;
  readonly publicKeyCoseB64u: string | null;
}

export type StepUpEnrollmentProvider = (
  transportPublicKeyB64u: string,
) => Promise<StepUpCredentialEnrollment>;

const LEGACY_STORAGE_PUB_KEY = "sourdough.device.pub.v2";
const LEGACY_STORAGE_PRIV_PKCS8 = "sourdough.device.pkcs8.v2";
const IDB_NAME = "sourdough-sovereign-keys";
const IDB_STORE = "device_keys";
const IDB_PRIMARY_KEY = "primary";
const IDB_STEP_UP_KEY = "step_up_enrollment";

interface StoredKeyRecord {
  readonly publicKeyB64u: string;
  readonly privateKey: CryptoKey;
}

interface StoredStepUpRecord {
  readonly kind: "webauthn_uv" | "local_dev_key";
  readonly credentialId: string;
  readonly publicKeyCoseB64u: string;
  readonly privateKey?: CryptoKey;
}

export function bytesToBase64Url(bytes: Uint8Array): string {
  let binary = "";
  for (const b of bytes) {
    binary += String.fromCharCode(b);
  }
  return btoa(binary).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}

export function base64UrlToBytes(b64u: string): Uint8Array {
  const padded = b64u.replaceAll("-", "+").replaceAll("_", "/");
  const padLen = (4 - (padded.length % 4)) % 4;
  const binary = atob(padded + "=".repeat(padLen));
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    out[i] = binary.charCodeAt(i);
  }
  return out;
}

const COSE_ED25519_PREFIX = new Uint8Array([164, 1, 1, 3, 39, 32, 6, 33, 88, 32]);
const COSE_ES256_PREFIX = new Uint8Array([165, 1, 2, 3, 38, 32, 1, 33, 88, 32]);
const COSE_ES256_MID = new Uint8Array([34, 88, 32]);

/** Encode WebAuthn SPKI DER public key (`alg=-8` Ed25519 or `alg=-7` ES256 P-256) into CBOR COSE_Key Base64URL. */
export function encodeSpkiToCoseKeyB64u(spkiDer: Uint8Array, coseAlg: number): string | null {
  if (coseAlg === -8 && spkiDer.byteLength >= 44) {
    const raw32 = spkiDer.slice(spkiDer.byteLength - 32);
    const out = new Uint8Array(COSE_ED25519_PREFIX.byteLength + 32);
    out.set(COSE_ED25519_PREFIX, 0);
    out.set(raw32, COSE_ED25519_PREFIX.byteLength);
    return bytesToBase64Url(out);
  }
  if (coseAlg === -7 && spkiDer.byteLength >= 91 && spkiDer[spkiDer.byteLength - 65] === 0x04) {
    const x32 = spkiDer.slice(spkiDer.byteLength - 64, spkiDer.byteLength - 32);
    const y32 = spkiDer.slice(spkiDer.byteLength - 32);
    const out = new Uint8Array(COSE_ES256_PREFIX.byteLength + 32 + COSE_ES256_MID.byteLength + 32);
    let offset = 0;
    out.set(COSE_ES256_PREFIX, offset);
    offset += COSE_ES256_PREFIX.byteLength;
    out.set(x32, offset);
    offset += 32;
    out.set(COSE_ES256_MID, offset);
    offset += COSE_ES256_MID.byteLength;
    out.set(y32, offset);
    return bytesToBase64Url(out);
  }
  return null;
}

function bytesToHex(bytes: Uint8Array): string {
  let out = "";
  for (const b of bytes) {
    out += b.toString(16).padStart(2, "0");
  }
  return out;
}

export async function sha256Hex(input: string | Uint8Array): Promise<string> {
  const raw = typeof input === "string" ? new TextEncoder().encode(input) : input;
  const copy = new Uint8Array(new ArrayBuffer(raw.byteLength));
  copy.set(raw);
  const digest = await crypto.subtle.digest("SHA-256", copy);
  return bytesToHex(new Uint8Array(digest));
}

export function randomNonceB64u(numBytes = 16): string {
  const buf = new Uint8Array(numBytes);
  crypto.getRandomValues(buf);
  return bytesToBase64Url(buf);
}

export function buildCanonicalHttpPayload(params: {
  readonly scope: string;
  readonly method: string;
  readonly pathAndQuery: string;
  readonly timestampS: string;
  readonly nonce: string;
  readonly bodySha256: string;
}): Uint8Array {
  const joined = [
    "sourdough-http-v1",
    params.scope,
    params.method.toUpperCase(),
    params.pathAndQuery,
    params.timestampS,
    params.nonce,
    params.bodySha256.toLowerCase(),
  ].join("\n");
  return new TextEncoder().encode(joined);
}

function isCryptoKeyPair(val: CryptoKey | CryptoKeyPair): val is CryptoKeyPair {
  return "privateKey" in val && "publicKey" in val;
}

function isStoredKeyRecord(val: unknown): val is StoredKeyRecord {
  if (typeof val !== "object" || val === null) return false;
  if (!("publicKeyB64u" in val) || !("privateKey" in val)) return false;
  return typeof val.publicKeyB64u === "string" && val.privateKey instanceof CryptoKey;
}

function openKeyDatabase(): Promise<IDBDatabase | null> {
  if (typeof indexedDB === "undefined") {
    return Promise.resolve(null);
  }
  return new Promise((resolve, reject) => {
    try {
      const req = indexedDB.open(IDB_NAME, 1);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(IDB_STORE)) {
          db.createObjectStore(IDB_STORE);
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () =>
        reject(new Error(`Failed to open browser key store: ${req.error?.message ?? "unknown"}`));
      req.onblocked = () => reject(new Error("Browser key store open was blocked."));
    } catch (err) {
      reject(err instanceof Error ? err : new Error(String(err)));
    }
  });
}

async function readKeyFromIndexedDb(): Promise<StoredKeyRecord | null> {
  const db = await openKeyDatabase();
  if (db === null) return null;
  return new Promise((resolve, reject) => {
    try {
      const tx = db.transaction(IDB_STORE, "readonly");
      const req = tx.objectStore(IDB_STORE).get(IDB_PRIMARY_KEY);
      req.onsuccess = () => {
        db.close();
        resolve(isStoredKeyRecord(req.result) ? req.result : null);
      };
      req.onerror = () => {
        db.close();
        reject(new Error(`Failed to read device key: ${req.error?.message ?? "unknown"}`));
      };
    } catch (err) {
      db.close();
      reject(err instanceof Error ? err : new Error(String(err)));
    }
  });
}

async function insertKeyIfAbsentInIndexedDb(
  candidate: StoredKeyRecord,
): Promise<{ readonly record: StoredKeyRecord; readonly persistent: boolean }> {
  const db = await openKeyDatabase();
  if (db === null) return { record: candidate, persistent: false };
  const winning = await new Promise<StoredKeyRecord>((resolve, reject) => {
    let chosen: StoredKeyRecord = candidate;
    try {
      const tx = db.transaction(IDB_STORE, "readwrite");
      const store = tx.objectStore(IDB_STORE);
      const getReq = store.get(IDB_PRIMARY_KEY);
      getReq.onsuccess = () => {
        if (isStoredKeyRecord(getReq.result)) {
          chosen = getReq.result;
          return;
        }
        store.add(candidate, IDB_PRIMARY_KEY);
      };
      getReq.onerror = () => {
        reject(new Error(`Failed to check device key: ${getReq.error?.message ?? "unknown"}`));
      };
      tx.oncomplete = () => {
        db.close();
        resolve(chosen);
      };
      tx.onerror = () => {
        db.close();
        reject(new Error(`Failed to persist device key: ${tx.error?.message ?? "unknown"}`));
      };
      tx.onabort = () => {
        db.close();
        reject(new Error(`Aborted persisting device key: ${tx.error?.message ?? "aborted"}`));
      };
    } catch (err) {
      db.close();
      reject(err instanceof Error ? err : new Error(String(err)));
    }
  });
  return { record: winning, persistent: true };
}

function purgeLegacyLocalStorageKeys(): void {
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.removeItem(LEGACY_STORAGE_PRIV_PKCS8);
      localStorage.removeItem(LEGACY_STORAGE_PUB_KEY);
    }
  } catch {
    // Ignore restricted storage contexts.
  }
}

async function buildIdentityFromKey(
  publicKeyB64u: string,
  privateKey: CryptoKey,
  persistent: boolean,
): Promise<DeviceKeyIdentity> {
  const fingerprintSha256 = await sha256Hex(publicKeyB64u);
  return {
    publicKeyB64u,
    fingerprintSha256,
    persistent,
    signBytes: async (msg: Uint8Array): Promise<string> => {
      const copy = new Uint8Array(new ArrayBuffer(msg.byteLength));
      copy.set(msg);
      const sig = await crypto.subtle.sign("Ed25519", privateKey, copy);
      return bytesToBase64Url(new Uint8Array(sig));
    },
  };
}

async function loadOrGenerateWebCryptoEd25519(): Promise<DeviceKeyIdentity> {
  // Never keep private key material in localStorage; purge any legacy entries immediately.
  purgeLegacyLocalStorageKeys();

  const existing = await readKeyFromIndexedDb();
  if (existing !== null) {
    return buildIdentityFromKey(existing.publicKeyB64u, existing.privateKey, true);
  }

  // Generate a strictly NON-EXTRACTABLE Ed25519 keypair (extractable: false) stored in IndexedDB.
  const generated = await crypto.subtle.generateKey({ name: "Ed25519" }, false, ["sign", "verify"]);
  if (!isCryptoKeyPair(generated)) {
    throw new Error("WebCrypto Ed25519 key generation did not return a keypair.");
  }
  const rawPub = new Uint8Array(await crypto.subtle.exportKey("raw", generated.publicKey));
  const publicKeyB64u = bytesToBase64Url(rawPub);
  const { record: winning, persistent } = await insertKeyIfAbsentInIndexedDb({
    publicKeyB64u,
    privateKey: generated.privateKey,
  });
  return buildIdentityFromKey(winning.publicKeyB64u, winning.privateKey, persistent);
}

function isStoredStepUpRecord(val: unknown): val is StoredStepUpRecord {
  if (typeof val !== "object" || val === null) return false;
  if (!("kind" in val) || !("credentialId" in val) || !("publicKeyCoseB64u" in val)) {
    return false;
  }
  const kind = val.kind;
  if (kind !== "webauthn_uv" && kind !== "local_dev_key") return false;
  if (typeof val.credentialId !== "string" || typeof val.publicKeyCoseB64u !== "string") {
    return false;
  }
  if (kind === "local_dev_key") {
    return "privateKey" in val && val.privateKey instanceof CryptoKey;
  }
  return true;
}

async function readStepUpFromIndexedDb(): Promise<StoredStepUpRecord | null> {
  const db = await openKeyDatabase();
  if (db === null) return null;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(IDB_STORE, "readonly");
      const req = tx.objectStore(IDB_STORE).get(IDB_STEP_UP_KEY);
      req.onsuccess = () => {
        db.close();
        resolve(isStoredStepUpRecord(req.result) ? req.result : null);
      };
      req.onerror = () => {
        db.close();
        resolve(null);
      };
    } catch {
      db.close();
      resolve(null);
    }
  });
}

async function insertStepUpIfAbsentInIndexedDb(
  candidate: StoredStepUpRecord,
): Promise<StoredStepUpRecord> {
  const db = await openKeyDatabase();
  if (db === null) return candidate;
  return new Promise<StoredStepUpRecord>((resolve, reject) => {
    let chosen: StoredStepUpRecord = candidate;
    try {
      const tx = db.transaction(IDB_STORE, "readwrite");
      const store = tx.objectStore(IDB_STORE);
      const getReq = store.get(IDB_STEP_UP_KEY);
      getReq.onsuccess = () => {
        if (isStoredStepUpRecord(getReq.result)) {
          chosen = getReq.result;
          return;
        }
        store.add(candidate, IDB_STEP_UP_KEY);
      };
      getReq.onerror = () => {
        reject(
          new Error(`Failed to check step-up credential: ${getReq.error?.message ?? "unknown"}`),
        );
      };
      tx.oncomplete = () => {
        db.close();
        resolve(chosen);
      };
      tx.onerror = () => {
        db.close();
        reject(
          new Error(`Failed to persist step-up credential: ${tx.error?.message ?? "unknown"}`),
        );
      };
      tx.onabort = () => {
        db.close();
        reject(
          new Error(`Aborted persisting step-up credential: ${tx.error?.message ?? "aborted"}`),
        );
      };
    } catch (err) {
      db.close();
      reject(err instanceof Error ? err : new Error(String(err)));
    }
  });
}

function isLoopbackHostname(): boolean {
  if (typeof window === "undefined" || !window.location?.hostname) return false;
  const host = window.location.hostname.toLowerCase();
  return host === "localhost" || host === "127.0.0.1" || host === "::1" || host === "[::1]";
}

function isAttestationResponse(
  val: AuthenticatorResponse,
): val is AuthenticatorAttestationResponse {
  return "attestationObject" in val;
}

let inMemoryStepUpFallback: StoredStepUpRecord | null = null;

async function readStoredStepUp(): Promise<StoredStepUpRecord | null> {
  if (inMemoryStepUpFallback !== null) return inMemoryStepUpFallback;
  const persisted = await readStepUpFromIndexedDb();
  if (persisted !== null) {
    inMemoryStepUpFallback = persisted;
  }
  return persisted;
}

async function persistStepUp(record: StoredStepUpRecord): Promise<StoredStepUpRecord> {
  const winning = await insertStepUpIfAbsentInIndexedDb(record);
  inMemoryStepUpFallback = winning;
  return winning;
}

function isDistinctPublicKey(candidate: string, transportPublicKeyB64u: string): boolean {
  return candidate.replaceAll("=", "") !== transportPublicKeyB64u.replaceAll("=", "");
}

async function tryEnrollWebAuthnPasskey(
  transportPublicKeyB64u: string,
): Promise<StepUpCredentialEnrollment | null> {
  if (
    typeof navigator === "undefined" ||
    typeof navigator.credentials === "undefined" ||
    typeof navigator.credentials.create !== "function"
  ) {
    return null;
  }
  try {
    const challenge = new Uint8Array(32);
    const userId = new Uint8Array(16);
    crypto.getRandomValues(challenge);
    crypto.getRandomValues(userId);
    const rpId =
      typeof window !== "undefined" && window.location?.hostname
        ? window.location.hostname
        : "localhost";
    const created = await navigator.credentials.create({
      publicKey: {
        rp: { name: "Sourdough", id: rpId },
        user: { id: userId, name: "owner", displayName: "Company Owner" },
        challenge,
        pubKeyCredParams: [
          { type: "public-key", alg: -8 },
          { type: "public-key", alg: -7 },
        ],
        authenticatorSelection: { userVerification: "required" },
        timeout: 60_000,
      },
    });
    if (!isPublicKeyCredential(created) || !isAttestationResponse(created.response)) {
      return null;
    }
    const spkiBuf =
      typeof created.response.getPublicKey === "function" ? created.response.getPublicKey() : null;
    if (spkiBuf === null) return null;
    const alg =
      typeof created.response.getPublicKeyAlgorithm === "function"
        ? created.response.getPublicKeyAlgorithm()
        : -7;
    const coseB64u = encodeSpkiToCoseKeyB64u(new Uint8Array(spkiBuf), alg);
    if (coseB64u === null || !isDistinctPublicKey(coseB64u, transportPublicKeyB64u)) {
      return null;
    }
    const credId = bytesToBase64Url(new Uint8Array(created.rawId));
    const winning = await persistStepUp({
      kind: "webauthn_uv",
      credentialId: credId,
      publicKeyCoseB64u: coseB64u,
    });
    return {
      kind: winning.kind,
      credentialId: winning.credentialId,
      publicKeyCoseB64u: winning.publicKeyCoseB64u,
    };
  } catch {
    return null;
  }
}

async function tryEnrollLoopbackDevStepUpKey(
  transportPublicKeyB64u: string,
): Promise<StepUpCredentialEnrollment | null> {
  if (!isLoopbackHostname() || typeof crypto === "undefined" || !crypto.subtle) {
    return null;
  }
  const generated = await crypto.subtle.generateKey({ name: "Ed25519" }, false, ["sign", "verify"]);
  if (!isCryptoKeyPair(generated)) return null;
  const rawPub = new Uint8Array(await crypto.subtle.exportKey("raw", generated.publicKey));
  const stepUpPub = bytesToBase64Url(rawPub);
  if (!isDistinctPublicKey(stepUpPub, transportPublicKeyB64u)) return null;
  const record: StoredStepUpRecord = {
    kind: "local_dev_key",
    credentialId: "local-dev-browser",
    publicKeyCoseB64u: stepUpPub,
    privateKey: generated.privateKey,
  };
  const winning = await persistStepUp(record);
  return {
    kind: winning.kind,
    credentialId: winning.credentialId,
    publicKeyCoseB64u: winning.publicKeyCoseB64u,
  };
}

export async function getOrEnrollBrowserStepUpCredential(
  transportPublicKeyB64u: string,
): Promise<StepUpCredentialEnrollment> {
  const existing = await readStoredStepUp();
  if (
    existing !== null &&
    isDistinctPublicKey(existing.publicKeyCoseB64u, transportPublicKeyB64u)
  ) {
    return {
      kind: existing.kind,
      credentialId: existing.credentialId,
      publicKeyCoseB64u: existing.publicKeyCoseB64u,
    };
  }
  const passkey = await tryEnrollWebAuthnPasskey(transportPublicKeyB64u);
  if (passkey !== null) return passkey;
  const devKey = await tryEnrollLoopbackDevStepUpKey(transportPublicKeyB64u);
  if (devKey !== null) return devKey;
  return { kind: "none", credentialId: null, publicKeyCoseB64u: null };
}

function isAssertionResponse(val: AuthenticatorResponse): val is AuthenticatorAssertionResponse {
  return "authenticatorData" in val && "signature" in val;
}

function isPublicKeyCredential(cred: Credential | null): cred is PublicKeyCredential {
  return cred !== null && cred.type === "public-key" && "response" in cred;
}

export async function createWebAuthnStepUpAssertion(
  canonicalDigestSha256: string,
): Promise<string> {
  const stored = await readStoredStepUp();
  if (stored?.kind === "local_dev_key" && stored.privateKey !== undefined && isLoopbackHostname()) {
    const digestBytes = new TextEncoder().encode(canonicalDigestSha256);
    const copy = new Uint8Array(new ArrayBuffer(digestBytes.byteLength));
    copy.set(digestBytes);
    const sig = await crypto.subtle.sign("Ed25519", stored.privateKey, copy);
    return bytesToBase64Url(new Uint8Array(sig));
  }
  if (
    typeof navigator === "undefined" ||
    typeof navigator.credentials === "undefined" ||
    typeof navigator.credentials.get !== "function"
  ) {
    throw new Error(
      "WebAuthn passkey step-up is unavailable in this browser context. Use an owner device with a registered WebAuthn passkey or run via CLI.",
    );
  }
  const challengeBytes = new TextEncoder().encode(canonicalDigestSha256);
  const challengeBuf = new ArrayBuffer(challengeBytes.byteLength);
  new Uint8Array(challengeBuf).set(challengeBytes);
  let allowCredentials: PublicKeyCredentialDescriptor[] | undefined;
  if (stored?.kind === "webauthn_uv") {
    const credBytes = base64UrlToBytes(stored.credentialId);
    const credBuf = new ArrayBuffer(credBytes.byteLength);
    new Uint8Array(credBuf).set(credBytes);
    allowCredentials = [{ type: "public-key", id: credBuf }];
  }
  const credential = await navigator.credentials.get({
    publicKey: {
      challenge: challengeBuf,
      userVerification: "required",
      timeout: 60_000,
      ...(allowCredentials !== undefined ? { allowCredentials } : {}),
    },
  });
  if (!isPublicKeyCredential(credential) || !isAssertionResponse(credential.response)) {
    throw new Error(
      "WebAuthn passkey verification was cancelled or returned an invalid assertion.",
    );
  }
  return JSON.stringify({
    authenticatorData: bytesToBase64Url(new Uint8Array(credential.response.authenticatorData)),
    clientDataJSON: bytesToBase64Url(new Uint8Array(credential.response.clientDataJSON)),
    signature: bytesToBase64Url(new Uint8Array(credential.response.signature)),
  });
}

let cachedIdentityPromise: Promise<DeviceKeyIdentity> | null = null;

export function getOrCreateDeviceIdentity(): Promise<DeviceKeyIdentity> {
  if (cachedIdentityPromise === null) {
    cachedIdentityPromise = loadOrGenerateWebCryptoEd25519().catch((err: unknown) => {
      cachedIdentityPromise = null;
      throw err;
    });
  }
  return cachedIdentityPromise;
}

export function resetCachedDeviceIdentity(): void {
  cachedIdentityPromise = null;
  inMemoryStepUpFallback = null;
}
