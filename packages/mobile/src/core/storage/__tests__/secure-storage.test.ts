/**
 * Encrypted MMKV bootstrap (hardening 4d).
 *
 * Guarantees under test:
 * - no encryption key literal: the key comes from SecureStore, generated once;
 * - every store is opened with that key (16 chars, MMKV maximum);
 * - legacy stores (hard-coded keys / unencrypted chat) are wiped;
 * - nothing is persisted before init, and pre-init writes survive the switch;
 * - SecureStore failure keeps data in memory, never on disk unencrypted.
 */

const mockInstances: Array<{ id: string; encryptionKey?: string; data: Map<string, unknown>; cleared: boolean }> = [];

jest.mock('react-native-mmkv', () => ({
  MMKV: jest.fn().mockImplementation((cfg: { id: string; encryptionKey?: string }) => {
    const inst = { ...cfg, data: new Map<string, unknown>(), cleared: false };
    mockInstances.push(inst);
    return {
      getString: (k: string) => inst.data.get(k) as string | undefined,
      getNumber: (k: string) => inst.data.get(k) as number | undefined,
      getBoolean: (k: string) => inst.data.get(k) as boolean | undefined,
      set: (k: string, v: unknown) => inst.data.set(k, v),
      delete: (k: string) => inst.data.delete(k),
      contains: (k: string) => inst.data.has(k),
      getAllKeys: () => Array.from(inst.data.keys()),
      clearAll: () => {
        inst.cleared = true;
        inst.data.clear();
      },
    };
  }),
}));

const mockSecure = new Map<string, string>();
jest.mock('expo-secure-store', () => ({
  AFTER_FIRST_UNLOCK: 'AFTER_FIRST_UNLOCK',
  getItemAsync: jest.fn(async (k: string) => mockSecure.get(k) ?? null),
  setItemAsync: jest.fn(async (k: string, v: string) => {
    mockSecure.set(k, v);
  }),
}));

jest.mock('expo-crypto', () => ({
  getRandomBytesAsync: jest.fn(async (n: number) => {
    const out = new Uint8Array(n);
    for (let i = 0; i < n; i++) out[i] = (i * 37 + 11) % 256;
    return out;
  }),
}));

jest.mock('react-native', () => ({ Platform: { OS: 'android' } }));

function load() {
  let mod: typeof import('../mmkv');
  jest.isolateModules(() => {
    mod = require('../mmkv');
  });
  return mod!;
}

beforeEach(() => {
  mockInstances.length = 0;
  mockSecure.clear();
});

test('generates a 16-char device key once and opens stores with it', async () => {
  const m = load();
  await m.initSecureStorage();
  const key = mockSecure.get('facil_mmkv_encryption_key_v2');
  expect(key).toHaveLength(16);
  const opened = mockInstances.filter((i) => i.id.endsWith('-v2'));
  expect(opened.map((i) => i.id).sort()).toEqual(
    ['chatbot-persistence-v2', 'facil-app-storage-v2'].sort(),
  );
  for (const inst of opened) expect(inst.encryptionKey).toBe(key);
});

test('reuses the stored key on next launch', async () => {
  mockSecure.set('facil_mmkv_encryption_key_v2', 'K'.repeat(16));
  const m = load();
  await m.initSecureStorage();
  expect(mockInstances.find((i) => i.id === 'facil-app-storage-v2')?.encryptionKey).toBe('K'.repeat(16));
});

test('wipes legacy stores and never uses the old hard-coded keys', async () => {
  const m = load();
  await m.initSecureStorage();
  for (const id of ['facil-app-storage', 'facil-notifications', 'chatbot-persistence']) {
    const legacy = mockInstances.find((i) => i.id === id);
    expect(legacy?.cleared).toBe(true);
  }
  expect(mockInstances.some((i) => i.encryptionKey === 'facil-mmkv-key' || i.encryptionKey === 'facil-notif-key')).toBe(false);
});

test('pre-init writes stay in memory, then land in the encrypted store', async () => {
  const m = load();
  m.storage.set('onboarding', true);
  expect(mockInstances.filter((i) => i.id.endsWith('-v2'))).toHaveLength(0);
  expect(m.storage.getBoolean('onboarding')).toBe(true);
  await m.initSecureStorage();
  const app = mockInstances.find((i) => i.id === 'facil-app-storage-v2');
  expect(app?.data.get('onboarding')).toBe(true);
});

test('SecureStore failure keeps data memory-only (nothing written unencrypted)', async () => {
  const SecureStore = require('expo-secure-store');
  SecureStore.getItemAsync.mockRejectedValueOnce(new Error('keystore unavailable'));
  const m = load();
  await m.initSecureStorage();
  m.storage.set('x', 'y');
  expect(m.storage.getString('x')).toBe('y');
  expect(mockInstances.filter((i) => i.id.endsWith('-v2'))).toHaveLength(0);
});

test('stores created after init are attached immediately', async () => {
  const m = load();
  await m.initSecureStorage();
  const late = m.createSecureStore('late-store');
  late.set('a', 1);
  expect(mockInstances.find((i) => i.id === 'late-store-v2')?.data.get('a')).toBe(1);
});
