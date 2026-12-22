/**
 * Expo config plugin — MobSF android_task_hijacking (StrandHogg).
 *
 * MainActivity uses launchMode="singleTask" (required by expo-router deep
 * links and the payment return URL). With the default task affinity (the
 * package name) a malicious app declaring the same affinity can place its own
 * activity on top of ours in the same task and phish the user.
 * An empty taskAffinity keeps the activity out of any shared task; deep links
 * and the payment return still resolve to MainActivity.
 *
 * Why a plugin: mobile-build.yml runs `expo prebuild --clean`, which
 * regenerates android/ — a manual manifest edit alone would be lost.
 */
const { withAndroidManifest } = require('@expo/config-plugins');

function setEmptyTaskAffinity(manifest) {
  const app = manifest.manifest.application && manifest.manifest.application[0];
  const activities = (app && app.activity) || [];
  const main = activities.find((a) => a.$ && a.$['android:name'] === '.MainActivity');
  if (!main) {
    throw new Error('with-task-affinity: .MainActivity not found in AndroidManifest');
  }
  main.$['android:taskAffinity'] = '';
  return manifest;
}

const withTaskAffinity = (config) =>
  withAndroidManifest(config, (cfg) => {
    cfg.modResults = setEmptyTaskAffinity(cfg.modResults);
    return cfg;
  });

module.exports = withTaskAffinity;
module.exports.setEmptyTaskAffinity = setEmptyTaskAffinity;
