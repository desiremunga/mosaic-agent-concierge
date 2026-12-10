/* Conformance probe for the add-on renderer's AIM sanitisation.
 *
 * The renderer's helpers live inside a DOM-ready closure, so they cannot
 * be imported. They are therefore EXTRACTED from the shipped renderer
 * source and evaluated here, against the offline 0.1.14 fixture. What is
 * being tested is the renderer's own code, not a copy of it.
 *
 * Output: one JSON object on stdout, keyed by licence id, each holding
 * the slots the renderer would register with the Concierge.
 */
const fs = require('fs');
const path = require('path');

const rendererPath = process.argv[2];
const fixturePath = process.argv[3];
if (!rendererPath || !fixturePath) {
  console.error('usage: node renderer_manifest_probe.mjs <renderer.js> <fixture.json>');
  process.exit(2);
}

const src = fs.readFileSync(rendererPath, 'utf8');
const fixture = JSON.parse(fs.readFileSync(fixturePath, 'utf8'));

function sliceFn(name) {
  const start = src.indexOf('function ' + name);
  if (start < 0) return '';
  const brace = src.indexOf('{', start);
  let depth = 0;
  let end = -1;
  for (let i = brace; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') {
      depth--;
      if (depth === 0) { end = i + 1; break; }
    }
  }
  return end < 0 ? '' : src.slice(start, end);
}

function sliceConst(name) {
  const m = src.match(new RegExp('var\\s+' + name + '\\s*=\\s*[^;]+;'));
  return m ? m[0] : '';
}

const names = ['capabilityList', 'sanitiseCost', 'sanitiseAim',
               'slotsFromRecord', 'aimsFromSaved'];
const code = names.map(sliceFn).filter(Boolean).join('\n') + '\n'
          + sliceConst('CREDENTIAL_ASSIGNMENT');

/* The helpers call each other by name, so they are evaluated together in
 * one scope and the entry point is returned. */
const entryPoint = eval(code + '\naimsFromSaved;');
if (typeof entryPoint !== 'function') {
  console.error('the renderer helpers could not be evaluated');
  process.exit(3);
}

const out = {};
for (const key of Object.keys(fixture)) {
  out[key] = entryPoint(fixture[key]);
}
process.stdout.write(JSON.stringify(out));
