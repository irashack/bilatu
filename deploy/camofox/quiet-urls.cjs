'use strict';
// Bilatu's camofox-browser logs no search text. camofox-browser 2.5.0 logs each new tab's full URL
// at info ("tab created", and the OpenClaw route's tab line), and a download's full URL; a search
// results page's URL carries the query. Loaded with `node --require` before the server, this wraps
// camofox-browser's JSON log() so every http(s) URL in a log line keeps only its scheme, host and
// path: no user:password, query string or fragment. Its error text is redacted the same way.
const Module = require('node:module');

const URLS = /\bhttps?:\/\/[^\s"'<>`]+/gi;

function bare(raw) {
  try {
    const url = new URL(raw);
    url.username = '';
    url.password = '';
    url.search = '';
    url.hash = '';
    return url.href;
  } catch {
    return raw.split(/[?#]/, 1)[0];
  }
}

function redact(value, depth = 0) {
  if (typeof value === 'string') return value.replace(URLS, bare);
  if (depth > 4 || value === null || typeof value !== 'object') return value;
  if (Array.isArray(value)) return value.map((v) => redact(v, depth + 1));
  const proto = Object.getPrototypeOf(value);
  if (proto !== Object.prototype && proto !== null) return value;
  const out = {};
  for (const [k, v] of Object.entries(value)) out[k] = redact(v, depth + 1);
  return out;
}

// camofox-browser's dist/src/middleware/logging.js: the module exporting log() next to
// loggingMiddleware(). Its callers read the export at each call ((0, logging_1.log)(...)), so
// replacing the export covers every one of them.
const load = Module._load;
Module._load = function quietLoad(...args) {
  const exported = load.apply(this, args);
  if (exported && typeof exported.log === 'function' && typeof exported.loggingMiddleware === 'function'
      && !exported.log.bilatuQuiet) {
    const log = exported.log;
    const quiet = function quietLog(level, msg, fields) {
      return log.call(this, level, redact(msg), redact(fields));
    };
    quiet.bilatuQuiet = true;
    exported.log = quiet;
    if (exported.log === quiet) {
      console.log('[bilatu-quiet-urls] log lines carry no query strings or fragments');
    } else {
      console.error('[bilatu-quiet-urls] could not wrap camofox-browser\'s log()');
    }
  }
  return exported;
};

module.exports = { bare, redact };
