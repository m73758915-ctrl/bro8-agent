/**
 * bro8 timer — starts the bro8 GitHub Actions workflow every 30 minutes.
 *
 * Why: GitHub's own cron on a new repository did not fire, and this is a free
 * timer on the owner's own Google account. It only calls the GitHub API; it
 * never reads or posts anything on its own.
 *
 * Setup, once:
 *   1. Project Settings > Script properties > add GITHUB_TOKEN
 *      (fine-grained token, repository m73758915-ctrl/bro8-agent,
 *       permission Actions: Read and write).
 *   2. Run installTrigger() once and allow the permissions it asks for.
 */

var OWNER = 'm73758915-ctrl';
var REPO = 'bro8-agent';
var WORKFLOW = 'bro8.yml';
var REF = 'main';
var INTERVAL_MINUTES = 30;

function bro8Tick() {
  var token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) {
    throw new Error('GITHUB_TOKEN is missing in Project Settings > Script properties');
  }
  var url = 'https://api.github.com/repos/' + OWNER + '/' + REPO +
            '/actions/workflows/' + WORKFLOW + '/dispatches';
  var response = UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28'
    },
    payload: JSON.stringify({ ref: REF, inputs: { note: 'bro8 timer' } }),
    muteHttpExceptions: true
  });
  var code = response.getResponseCode();
  Logger.log('dispatch %s -> %s %s', url, code, response.getContentText().slice(0, 200));
  if (code >= 300) {
    throw new Error('GitHub said ' + code + ': ' + response.getContentText());
  }
}

/** Run once: replaces any old trigger with a fresh 30-minute one. */
function installTrigger() {
  ScriptApp.getProjectTriggers().forEach(function (trigger) {
    ScriptApp.deleteTrigger(trigger);
  });
  ScriptApp.newTrigger('bro8Tick').timeBased().everyMinutes(INTERVAL_MINUTES).create();
  Logger.log('bro8 timer installed: every %s minutes', INTERVAL_MINUTES);
}

/** Run once after installTrigger to prove the token works. */
function testTick() {
  bro8Tick();
  Logger.log('bro8 timer test: dispatch accepted');
}
