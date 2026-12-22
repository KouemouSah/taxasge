/**
 * MobSF android_task_hijacking (StrandHogg): MainActivity must keep an empty
 * taskAffinity after every `expo prebuild --clean` (config plugin) and in the
 * committed manifest.
 */
import fs from 'fs';
import path from 'path';

// CommonJS config plugin (loaded by Expo CLI with Node's require).
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { setEmptyTaskAffinity } = require('../../../../plugins/with-task-affinity');

type Activity = { $: Record<string, string> };

const ROOT = path.resolve(__dirname, '../../../..');

function manifestWith(activities: Activity[]) {
  return { manifest: { application: [{ activity: activities }] } };
}

describe('with-task-affinity config plugin', () => {
  it('sets an empty taskAffinity on MainActivity only', () => {
    const other: Activity = { $: { 'android:name': '.Other' } };
    const main: Activity = { $: { 'android:name': '.MainActivity', 'android:launchMode': 'singleTask' } };
    setEmptyTaskAffinity(manifestWith([other, main]));
    expect(main.$['android:taskAffinity']).toBe('');
    expect(other.$['android:taskAffinity']).toBeUndefined();
  });

  it('fails the build loudly when MainActivity is missing', () => {
    expect(() => setEmptyTaskAffinity(manifestWith([]))).toThrow('.MainActivity not found');
  });

  it('is registered in app.json and applied to the committed manifest', () => {
    const appJson = JSON.parse(fs.readFileSync(path.join(ROOT, 'app.json'), 'utf8'));
    expect(appJson.expo.plugins).toContain('./plugins/with-task-affinity');
    const manifest = fs.readFileSync(path.join(ROOT, 'android/app/src/main/AndroidManifest.xml'), 'utf8');
    expect(manifest).toMatch(/android:name="\.MainActivity"[^>]*android:taskAffinity=""/);
  });
});
