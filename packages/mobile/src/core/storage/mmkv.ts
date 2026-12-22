/**
 * MMKV Storage Instance
 *
 * Fast, synchronous key-value storage for non-sensitive data.
 * Uses react-native-mmkv which is ~30x faster than AsyncStorage.
 *
 * Use this for:
 * - User preferences (language, theme)
 * - Cached user profile (non-sensitive fields)
 * - UI state persistence (last viewed tab, onboarding status)
 * - Feature flags / app config cache
 *
 * DO NOT use this for:
 * - Auth tokens (use expo-secure-store via auth-storage.ts)
 * - Passwords or API keys
 *
 * Encryption at rest (hardening 4d, 2026-12-17): every store is encrypted
 * with a random per-device key generated on first launch and kept in
 * expo-secure-store (Keychain / Keystore). No key exists in the source code
 * or the APK. The previous stores were encrypted with keys written in the
 * * public repository — they are wiped,
 * not migrated, because anything they held was readable by anyone.
 *
 * Bootstrap contract: `initSecureStorage()` must resolve before the first
 * read (RootLayout gates rendering on it). Until then reads/writes go to an
 * in-memory buffer that is flushed into the encrypted store on init — nothing
 * is ever written to disk unencrypted. If SecureStore is unavailable the
 * buffer simply stays in memory for the session.
 *
 * @see https://github.com/mrousavy/react-native-mmkv
 */

import { MMKV } from 'react-native-mmkv';
import { Platform } from 'react-native';
import * as SecureStore from 'expo-secure-store';
import * as Crypto from 'expo-crypto';

const KEY_STORE_NAME = 'facil_mmkv_encryption_key_v2';
/** MMKV (AES-CFB-128) accepts at most 16 bytes of key. */
const KEY_LENGTH = 16;
/** Printable ASCII without space (94 symbols, ~6.55 bits each). */
const CHARSET = Array.from({ length: 94 }, (_, i) => String.fromCharCode(33 + i)).join('');

/**
 * Legacy store ids — wiped on init: two were encrypted with keys written in
 * the repository, the chatbot history was not encrypted at all.
 */
const LEGACY_STORE_IDS = ['facil-app-storage', 'facil-notifications', 'chatbot-persistence'];

type Value = string | number | boolean;

/** Minimal synchronous surface used across the app (subset of MMKV). */
export interface KeyValueStore {
  getString(key: string): string | undefined;
  getNumber(key: string): number | undefined;
  getBoolean(key: string): boolean | undefined;
  set(key: string, value: Value): void;
  delete(key: string): void;
  contains(key: string): boolean;
  getAllKeys(): string[];
  clearAll(): void;
}

/** In-memory store used before init (and for the whole session if init fails). */
class MemoryStore implements KeyValueStore {
  readonly data = new Map<string, Value>();
  getString(key: string) {
    const v = this.data.get(key);
    return typeof v === 'string' ? v : undefined;
  }
  getNumber(key: string) {
    const v = this.data.get(key);
    return typeof v === 'number' ? v : undefined;
  }
  getBoolean(key: string) {
    const v = this.data.get(key);
    return typeof v === 'boolean' ? v : undefined;
  }
  set(key: string, value: Value) {
    this.data.set(key, value);
  }
  delete(key: string) {
    this.data.delete(key);
  }
  contains(key: string) {
    return this.data.has(key);
  }
  getAllKeys() {
    return Array.from(this.data.keys());
  }
  clearAll() {
    this.data.clear();
  }
}

/** Facade whose backing store is swapped from memory to encrypted MMKV on init. */
class DeferredStore implements KeyValueStore {
  private backing: KeyValueStore;
  private readonly buffer = new MemoryStore();

  constructor(readonly id: string) {
    this.backing = this.buffer;
  }

  attach(store: KeyValueStore): void {
    for (const [key, value] of this.buffer.data) store.set(key, value);
    this.buffer.clearAll();
    this.backing = store;
  }

  getString(key: string) {
    return this.backing.getString(key);
  }
  getNumber(key: string) {
    return this.backing.getNumber(key);
  }
  getBoolean(key: string) {
    return this.backing.getBoolean(key);
  }
  set(key: string, value: Value) {
    this.backing.set(key, value);
  }
  delete(key: string) {
    this.backing.delete(key);
  }
  contains(key: string) {
    return this.backing.contains(key);
  }
  getAllKeys() {
    return this.backing.getAllKeys();
  }
  clearAll() {
    this.backing.clearAll();
  }
}

const registry: DeferredStore[] = [];
let ready = false;
let initPromise: Promise<void> | null = null;

/**
 * Create a named store. All stores share the device key and are attached to
 * their encrypted MMKV file by `initSecureStorage()`.
 */
export function createSecureStore(id: string): KeyValueStore {
  const store = new DeferredStore(id);
  registry.push(store);
  if (ready) attachStore(store, cachedKey);
  return store;
}

let cachedKey: string | null = null;

function attachStore(store: DeferredStore, key: string | null): void {
  if (Platform.OS === 'web') {
    // Web MMKV is backed by localStorage and does not support encryption
    // (unchanged behaviour; the web build is a development target).
    store.attach(new MMKV({ id: `${store.id}-v2` })); // mobsf-ignore: js_mmkv_without_encryption (web build only)
    return;
  }
  if (!key) return;
  store.attach(new MMKV({ id: `${store.id}-v2`, encryptionKey: key }));
}

/** Unbiased random key of KEY_LENGTH chars (rejection sampling). */
async function generateKey(): Promise<string> {
  const limit = 256 - (256 % CHARSET.length);
  let out = '';
  while (out.length < KEY_LENGTH) {
    const bytes = await Crypto.getRandomBytesAsync(32);
    for (const b of bytes) {
      if (b < limit) out += CHARSET[b % CHARSET.length];
      if (out.length === KEY_LENGTH) break;
    }
  }
  return out;
}

function wipeLegacyStores(): void {
  for (const id of LEGACY_STORE_IDS) {
    try {
      new MMKV({ id }).clearAll(); // mobsf-ignore: js_mmkv_without_encryption (opened only to wipe legacy stores)
    } catch {
      // Unreadable or already gone: nothing to protect.
    }
  }
}

/**
 * Resolve (or create) the device key and attach every store to its
 * encrypted file. Idempotent; safe to call concurrently.
 */
export function initSecureStorage(): Promise<void> {
  if (!initPromise) {
    initPromise = (async () => {
      if (Platform.OS !== 'web') {
        try {
          const options = { keychainAccessible: SecureStore.AFTER_FIRST_UNLOCK };
          let key = await SecureStore.getItemAsync(KEY_STORE_NAME, options);
          if (!key || key.length !== KEY_LENGTH) {
            key = await generateKey();
            await SecureStore.setItemAsync(KEY_STORE_NAME, key, options);
          }
          cachedKey = key;
          wipeLegacyStores();
        } catch {
          // SecureStore unavailable: stay memory-only for this session
          // rather than persisting anything unencrypted.
          cachedKey = null;
        }
      }
      for (const store of registry) attachStore(store, cachedKey);
      ready = true;
    })();
  }
  return initPromise;
}

/** Whether `initSecureStorage()` has completed. */
export function isSecureStorageReady(): boolean {
  return ready;
}

/** Primary application store. */
export const storage: KeyValueStore = createSecureStore('facil-app-storage');

/**
 * Chatbot conversation history (user-scoped: questions can contain personal
 * details). Lives in core so sign-out can wipe it without core depending on
 * the chatbot module.
 */
export const chatStore: KeyValueStore = createSecureStore('chatbot-persistence');

/**
 * Get a JSON-serialized value from MMKV storage.
 *
 * @param key - Storage key
 * @returns Parsed value or null if not found / parse error
 */
export function getItem<T>(key: string): T | null {
  const value = storage.getString(key);
  if (value === undefined) return null;

  try {
    return JSON.parse(value) as T;
  } catch {
    // If the value is not valid JSON, remove it to avoid corruption
    storage.delete(key);
    return null;
  }
}

/**
 * Store a JSON-serializable value in MMKV storage.
 *
 * @param key - Storage key
 * @param value - Value to serialize and store
 */
export function setItem<T>(key: string, value: T): void {
  storage.set(key, JSON.stringify(value));
}

/**
 * Remove a single key from MMKV storage.
 *
 * @param key - Storage key to remove
 */
export function removeItem(key: string): void {
  storage.delete(key);
}

/**
 * Clear all data from MMKV storage.
 *
 * WARNING: This removes ALL app data from MMKV.
 * Use only during sign-out or data reset flows.
 */
export function clearAll(): void {
  storage.clearAll();
}

/**
 * Check if a key exists in MMKV storage.
 *
 * @param key - Storage key to check
 * @returns true if the key exists
 */
export function hasKey(key: string): boolean {
  return storage.contains(key);
}

/**
 * Get all keys currently stored in MMKV.
 *
 * @returns Array of storage keys
 */
export function getAllKeys(): string[] {
  return storage.getAllKeys();
}
