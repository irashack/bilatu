'use strict';
// Bilatu's camofox-browser. camofox-browser 2.5.0 checks CAMOFOX_API_KEY
// only on its write routes: GET /tabs, a tab's snapshot, screenshot, links and downloads answer
// anyone who reaches the port, whatever CAMOFOX_AUTH_MODE says. Every process sharing the
// browser's network namespace reaches it, and so does a page the browser loads (through a
// redirect, or DNS rebinding a name to 127.0.0.1). Loaded with `node --require` before the
// server, this puts one check in front of every route of every Express app the process makes:
// `Authorization: Bearer <CAMOFOX_API_KEY>`, or 403. Only GET /health stays open. With no key
// set it does nothing, as camofox-browser does.
const crypto = require('node:crypto');

const key = process.env.CAMOFOX_API_KEY || '';
if (key) {
  let express;
  try {
    express = require(require.resolve('express', { paths: [process.cwd(), '/app'] }));
  } catch (err) {
    console.error(`[bilatu-auth] express not found, refusing to start without the key check: ${err.message}`);
    process.exit(78);
  }
  const digest = (s) => crypto.createHash('sha256').update(s).digest();
  const want = digest(key);
  const authorized = (header) => {
    const m = /^Bearer\s+(.+)$/i.exec(typeof header === 'string' ? header : '');
    return Boolean(m) && crypto.timingSafeEqual(digest(m[1].trim()), want);
  };
  const guard = (req, res, next) => {
    if ((req.method === 'GET' || req.method === 'HEAD') && req.path === '/health') return next();
    if (authorized(req.headers.authorization)) return next();
    res.status(403).json({ error: 'Forbidden' });
  };
  // express() copies application's methods onto each new app and calls init(); the router (and
  // so this middleware, first after Express's own) exists before any route is added.
  const init = express.application.init;
  express.application.init = function patchedInit(...args) {
    const out = init.apply(this, args);
    this.use(guard);
    return out;
  };
  console.log('[bilatu-auth] every route but GET /health requires the API key');
}
