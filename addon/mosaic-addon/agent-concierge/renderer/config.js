/**
 * Published configuration for the Agent Concierge add-on.
 *
 * Written by `node addon/mcp/setup.js` and read by the renderer page before
 * the page's own script runs. The renderer cannot read process env, so
 * anything the page needs - the API base URL above all - is published here.
 *
 * It contains no secrets.
 */
window.AC_ADDON_CONFIG = {
  // Absolute base URL of the local API. The renderer runs on the
  // `mosaic-addon://agent-concierge` origin, so a relative `/api/...`
  // fetch would resolve against that scheme and 404.
  apiBaseUrl: 'http://127.0.0.1:8810',

  // Mode is informational only: 'local' means the API runs on this machine.
  mode: 'local',

  // The origin the API allows this page to call from. The API refuses every
  // other browser origin with 403.
  addonOrigin: 'mosaic-addon://agent-concierge',

  // Published by the setup script so the page can show where the data comes
  // from. Never put credentials here.
  generatedAt: '2026-12-09T14:10:45.989Z'
};
