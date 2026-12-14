'use strict';
// quiet-urls.cjs against a module shaped like camofox-browser 2.5.0's middleware/logging.js:
// `node --test deploy/camofox/quiet-urls.test.cjs` (tests/test_camofox_preload.py runs it, and
// CI's camofox-live job runs it with the node in the bilatu-camofox image).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const { bare } = require('./quiet-urls.cjs');

// Upstream's log() writes one JSON line to stdout (stderr for errors); this one keeps them.
const LOGGING = `"use strict";
exports.lines = [];
exports.log = function log(level, msg, fields = {}) { exports.lines.push(JSON.stringify({ level, msg, ...fields })); };
exports.loggingMiddleware = function loggingMiddleware(req, res, next) { next(); };
`;
// A caller the way TypeScript compiles one: the export is read at every call.
const CALLER = `"use strict";
const logging_1 = require("./logging");
exports.tabCreated = (url) => (0, logging_1.log)('info', 'tab created', { tabId: 't1', userId: 'u', url });
exports.failed = (error) => (0, logging_1.log)('error', 'navigate failed', { error, extra: [{ href: 'https://x.example/p?a=1' }] });
`;

function loadFake() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'quiet-urls-'));
  fs.writeFileSync(path.join(dir, 'logging.js'), LOGGING);
  fs.writeFileSync(path.join(dir, 'caller.js'), CALLER);
  return { caller: require(path.join(dir, 'caller.js')), logging: require(path.join(dir, 'logging.js')) };
}

test('tab created keeps scheme, host and path only', () => {
  const { caller, logging } = loadFake();
  caller.tabCreated('https://user:pw@duckduckgo.com/html/?q=rare+hedgehog+diagnosis#results');
  const line = JSON.parse(logging.lines.at(-1));
  assert.equal(line.msg, 'tab created');
  assert.equal(line.url, 'https://duckduckgo.com/html/');
  assert.equal(line.tabId, 't1');
});

test('URLs inside error text and nested fields lose their query too', () => {
  const { caller, logging } = loadFake();
  caller.failed('page.goto: Timeout at https://www.google.com/search?q=rare-hedgehog (navigating)');
  const text = logging.lines.at(-1);
  assert.doesNotMatch(text, /rare-hedgehog|a=1/);
  assert.match(text, /https:\/\/www\.google\.com\/search \(navigating\)/);
  assert.match(text, /https:\/\/x\.example\/p"/);
});

test('bare()', () => {
  assert.equal(bare('https://a.example/s?q=x#f'), 'https://a.example/s');
  assert.equal(bare('http://a.example'), 'http://a.example/');
  assert.equal(bare('https://[bad/s?q=x'), 'https://[bad/s');
});
