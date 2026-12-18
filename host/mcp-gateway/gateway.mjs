#!/usr/bin/env node
// OAuth 2.1 gateway for the OscilloAgent MCP server. Zero npm dependencies.
import http from 'node:http';
import crypto from 'node:crypto';
import net from 'node:net';
import { DatabaseSync } from 'node:sqlite';
import { pathToFileURL } from 'node:url';
import { promisify } from 'node:util';

const SCOPE = 'scopelab_read', CONTROL_SCOPE = 'scopelab_control', OFFLINE_SCOPE = 'offline_access';
const CODE_TTL_MS = 300000, ACCESS_TTL_MS = 3600000, REFRESH_TTL_MS = 2592000000;
const MAX_BODY = 65536, RECEIVE_TIMEOUT_MS = 15000;
const FAIL_WINDOW_MS = 900000, FAIL_PER_IP = 5, FAIL_GLOBAL = 20;
const SCRYPT_MAX_ACTIVE = 2, SCRYPT_MAX_WAITING = 8;
const DEFAULT_REDIRECT = 'https://chatgpt.com/connector_platform_oauth_redirect';
const DEFAULT_ORIGINS = 'https://chatgpt.com,https://chat.openai.com';
const DEFAULT_DB = '/var/lib/oscilloagent-mcp/oauth.sqlite3';
const LOG_FIELD_RE = /^[A-Za-z0-9_/]{1,64}$/;
const FIELDS = ['client_id', 'redirect_uri', 'response_type', 'code_challenge',
  'code_challenge_method', 'resource', 'scope', 'state'];

class ConfigError extends Error { constructor(variable) { super(variable); this.variable = variable; } }
function isLoopbackHost(host) {
  const h = String(host).replace(/^\[|\]$/g, '');
  return h === 'localhost' || h === '::1' || (net.isIPv4(h) && h.split('.')[0] === '127');
}
function parseScopes(v) { return String(v ?? '').split(/\s+/).map((x) => x.trim()).filter(Boolean); }
function validatedScope(value, controlEnabled = false) {
  const raw = String(value ?? '').trim(), unique = [...new Set(raw === '' ? [SCOPE] : parseScopes(raw))];
  const hasControl = unique.includes(CONTROL_SCOPE);
  if (!unique.includes(SCOPE) && !(controlEnabled && hasControl)) throw new Error('scopelab_read scope is required');
  if (unique.some((s) => s !== SCOPE && s !== OFFLINE_SCOPE && !(controlEnabled && s === CONTROL_SCOPE))) {
    throw new Error('unsupported scope');
  }
  const ordered = [SCOPE];
  if (controlEnabled && hasControl) ordered.push(CONTROL_SCOPE);
  if (unique.includes(OFFLINE_SCOPE)) ordered.push(OFFLINE_SCOPE);
  return ordered.join(' ');
}
function parseScrypt(text) {
  const m = /^scrypt\$(\d+)\$(\d+)\$(\d+)\$([A-Za-z0-9_-]+)\$([A-Za-z0-9_-]+)$/.exec(String(text ?? ''));
  if (!m) return null;
  const N = Number(m[1]), r = Number(m[2]), p = Number(m[3]);
  if (!Number.isSafeInteger(N) || N < 1024 || N > 1048576 || (N & (N - 1)) !== 0) return null;
  if (!Number.isSafeInteger(r) || r < 1 || r > 32 || !Number.isSafeInteger(p) || p < 1 || p > 16) return null;
  const salt = Buffer.from(m[4], 'base64url'), hash = Buffer.from(m[5], 'base64url');
  return salt.length < 8 || hash.length < 16 ? null : { N, r, p, salt, hash };
}

// OSCILLOAGENT_* settings; the former SCOPELAB_* names are still accepted.
export function envValue(env, name) {
  const v = env[name];
  if (v !== undefined && v !== '') return v;
  const legacy = name.startsWith('OSCILLOAGENT_') ? env['SCOPELAB_' + name.slice('OSCILLOAGENT_'.length)] : undefined;
  return legacy === '' ? undefined : legacy;
}

export function loadConfig(env = process.env, { forServe = true } = {}) {
  const fail = (name) => { throw new ConfigError(name); };
  const raw = (name, def) => { const v = envValue(env, name); return v === undefined ? def : v; };
  const host = raw('OSCILLOAGENT_HOST', '127.0.0.1');
  if (!isLoopbackHost(host)) fail('OSCILLOAGENT_HOST');
  const portText = raw('OSCILLOAGENT_PORT', '3120'), port = Number(portText);
  if (!/^\d{1,5}$/.test(portText) || port < 1 || port > 65535) fail('OSCILLOAGENT_PORT');
  let upstream, controlUpstream = null, issuer, resource;
  try { upstream = new URL(raw('OSCILLOAGENT_UPSTREAM', 'http://127.0.0.1:3121/mcp')); } catch { fail('OSCILLOAGENT_UPSTREAM'); }
  if (upstream.protocol !== 'http:' || !isLoopbackHost(upstream.hostname) || upstream.username ||
      upstream.password || upstream.search || upstream.hash) fail('OSCILLOAGENT_UPSTREAM');
  const controlRaw = raw('OSCILLOAGENT_CONTROL_UPSTREAM', '');
  if (controlRaw !== '') {
    try { controlUpstream = new URL(controlRaw); } catch { fail('OSCILLOAGENT_CONTROL_UPSTREAM'); }
    if (controlUpstream.protocol !== 'http:' || !isLoopbackHost(controlUpstream.hostname) ||
        controlUpstream.username || controlUpstream.password || controlUpstream.search ||
        controlUpstream.hash) fail('OSCILLOAGENT_CONTROL_UPSTREAM');
    /* both are loopback: the same port is the same server under another name */
    if ((controlUpstream.port || '80') === (upstream.port || '80')) fail('OSCILLOAGENT_CONTROL_UPSTREAM');
  }
  try { issuer = new URL(raw('OSCILLOAGENT_ISSUER', 'https://example.org/oscilloagent-oauth')); } catch { fail('OSCILLOAGENT_ISSUER'); }
  if (issuer.protocol !== 'https:' || issuer.search || issuer.hash) fail('OSCILLOAGENT_ISSUER');
  try { resource = new URL(raw('OSCILLOAGENT_RESOURCE', 'https://example.org/oscilloagent-mcp')); } catch { fail('OSCILLOAGENT_RESOURCE'); }
  if (resource.protocol !== 'https:' || resource.search || resource.hash) fail('OSCILLOAGENT_RESOURCE');
  const issuerClean = issuer.toString().replace(/\/+$/, ''), resourceClean = resource.toString().replace(/\/+$/, '');
  const clientId = raw('OSCILLOAGENT_CLIENT_ID', 'oscilloagent-chatgpt');
  if (!/^[A-Za-z0-9._-]{1,128}$/.test(clientId)) fail('OSCILLOAGENT_CLIENT_ID');
  const redirectUris = new Set();
  for (const item of raw('OSCILLOAGENT_REDIRECT_URIS', DEFAULT_REDIRECT).split(',').map((x) => x.trim()).filter(Boolean)) {
    let u; try { u = new URL(item); } catch { fail('OSCILLOAGENT_REDIRECT_URIS'); }
    if (u.protocol !== 'https:') fail('OSCILLOAGENT_REDIRECT_URIS');
    redirectUris.add(item);
  }
  if (!redirectUris.size) fail('OSCILLOAGENT_REDIRECT_URIS');
  const allowedOrigins = new Set();
  for (const item of raw('OSCILLOAGENT_ALLOWED_ORIGINS', DEFAULT_ORIGINS).split(',').map((x) => x.trim()).filter(Boolean)) {
    let u; try { u = new URL(item); } catch { fail('OSCILLOAGENT_ALLOWED_ORIGINS'); }
    if (u.protocol !== 'https:' || u.origin !== item) fail('OSCILLOAGENT_ALLOWED_ORIGINS');
    allowedOrigins.add(item.toLowerCase());
  }
  if (!allowedOrigins.size) fail('OSCILLOAGENT_ALLOWED_ORIGINS');
  const db = raw('OSCILLOAGENT_DB', DEFAULT_DB);
  if (typeof db !== 'string' || db.includes('\0')) fail('OSCILLOAGENT_DB');
  const secretHash = envValue(env, 'OSCILLOAGENT_CLIENT_SECRET_SHA256');
  if (typeof secretHash !== 'string' || !/^[0-9a-fA-F]{64}$/.test(secretHash)) fail('OSCILLOAGENT_CLIENT_SECRET_SHA256');
  const ownerPassword = parseScrypt(envValue(env, 'OSCILLOAGENT_OWNER_PASSWORD_SCRYPT'));
  if (!ownerPassword) fail('OSCILLOAGENT_OWNER_PASSWORD_SCRYPT');

  const issuerUrl = new URL(issuerClean), resourceUrl = new URL(resourceClean);
  const issuerPath = issuerUrl.pathname.replace(/\/+$/, ''), resourcePath = resourceUrl.pathname.replace(/\/+$/, '');
  const paths = {
    authMetadata: `/.well-known/oauth-authorization-server${issuerPath}`,
    authMetadataSuffix: issuerPath ? `${issuerPath}/.well-known/oauth-authorization-server` : null,
    resourceMetadata: `/.well-known/oauth-protected-resource${resourcePath}`,
    authorize: `${issuerPath}/authorize`, token: `${issuerPath}/token`, resource: resourcePath || '/',
  };
  return {
    host, port, upstream, controlUpstream, issuer: issuerClean, resource: resourceClean, issuerPath, resourcePath,
    issuerOrigin: issuerUrl.origin, resourceOrigin: resourceUrl.origin, clientId, redirectUris,
    allowedOrigins, db, clientSecretSha256: secretHash.toLowerCase(), ownerPassword,
    metadataUrl: `${resourceUrl.origin}/.well-known/oauth-protected-resource${resourcePath}`,
    paths, forServe,
  };
}

function openDb(file) {
  const db = new DatabaseSync(file);
  db.exec('PRAGMA busy_timeout=5000;');
  db.exec(`CREATE TABLE IF NOT EXISTS oauth_codes (code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL, code_challenge TEXT NOT NULL, scope TEXT NOT NULL, resource TEXT NOT NULL,
    family_id TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, consumed_at INTEGER);
    CREATE TABLE IF NOT EXISTS oauth_access_tokens (token_hash TEXT PRIMARY KEY, family_id TEXT NOT NULL,
    client_id TEXT NOT NULL, scope TEXT NOT NULL, resource TEXT NOT NULL, created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL, revoked_at INTEGER);
    CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (token_hash TEXT PRIMARY KEY, family_id TEXT NOT NULL,
    client_id TEXT NOT NULL, scope TEXT NOT NULL, resource TEXT NOT NULL, created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL, consumed_at INTEGER, revoked_at INTEGER);
    CREATE INDEX IF NOT EXISTS oauth_codes_expires_idx ON oauth_codes(expires_at);
    CREATE INDEX IF NOT EXISTS oauth_access_expires_idx ON oauth_access_tokens(expires_at);
    CREATE INDEX IF NOT EXISTS oauth_refresh_expires_idx ON oauth_refresh_tokens(expires_at);`);
  return db;
}
function cleanupDb(db, now) {
  db.prepare('DELETE FROM oauth_codes WHERE expires_at < ?').run(now);
  db.prepare('DELETE FROM oauth_access_tokens WHERE expires_at < ?').run(now);
  db.prepare('DELETE FROM oauth_refresh_tokens WHERE expires_at < ?').run(now);
}
const sha256Hex = (v) => crypto.createHash('sha256').update(String(v), 'utf8').digest('hex');
const pkceS256 = (v) => crypto.createHash('sha256').update(String(v), 'ascii').digest('base64url');
const randomToken = (bytes = 32) => crypto.randomBytes(bytes).toString('base64url');
function safeEqualStr(a, b) {
  const A = Buffer.from(String(a), 'utf8'), B = Buffer.from(String(b), 'utf8');
  return A.length === B.length && crypto.timingSafeEqual(A, B);
}
function esc(v) {
  return String(v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function originOf(url) { try { return new URL(url).origin; } catch { return ''; } }
function pageHeaders(redirectOrigin = '') {
  const formAction = `form-action 'self'${redirectOrigin ? ` ${redirectOrigin}` : ''}`;
  return {
    'Cache-Control': 'no-store', 'Referrer-Policy': 'same-origin', 'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': `default-src 'none'; style-src 'unsafe-inline'; ${formAction}; frame-ancestors 'none'; base-uri 'none'`,
  };
}
function sendHtml(res, status, html, headers = {}) {
  res.writeHead(status, { 'Content-Type': 'text/html; charset=utf-8', ...headers }); res.end(html);
}
function sendJson(res, status, obj, headers = {}) {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store', ...headers });
  res.end(JSON.stringify(obj));
}
function oauthJsonError(res, status, error, description, headers = {}) {
  sendJson(res, status, { error, error_description: description }, headers);
}
function renderPasswordPage({ clientId, values, error, actionPath, redirectOrigin, controlChecked = false }) {
  const hidden = FIELDS.map((n) => `<input type="hidden" name="${n}" value="${esc(values?.[n] ?? '')}">`).join('');
  const block = error ? `<p class="error">${esc(error)}</p>` : '';
  const controlRequested = parseScopes(values?.scope).includes(CONTROL_SCOPE);
  const permission = controlRequested
    ? `<p>Requested permission: <strong>read and control access to the oscilloscope</strong>.</p>`
    : `<p>Requested permission: <strong>read-only access to the oscilloscope</strong>.</p>`;
  const controlBox = controlRequested
    ? `<label style="display:flex;gap:.5rem;align-items:flex-start;margin:1rem 0;font-size:.95rem">` +
      `<input type="checkbox" name="control" value="1"${controlChecked ? ' checked' : ''}>` +
      `<span>Allow the client to change oscilloscope settings and start captures. The client cannot change firmware or device memory.</span></label>`
    : '';
  const html = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">` +
    `<title>Sign in — OscilloAgent MCP</title><style>body{font-family:system-ui,sans-serif;max-width:27rem;margin:4rem auto;padding:0 1rem;color:#111}` +
    `label{display:block;margin:.9rem 0 .3rem}input[type=password]{width:100%;padding:.55rem;box-sizing:border-box}` +
    `button{margin-top:1.2rem;padding:.55rem 1.2rem}.error{color:#b00020}.muted{color:#555;font-size:.9rem}</style></head><body>` +
    `<h1>Sign in to OscilloAgent MCP</h1><p class="muted">Client: <strong>${esc(clientId)}</strong></p>` +
    `${permission}${block}` +
    `<form method="post" action="${esc(actionPath)}">${hidden}${controlBox}<label for="password">Owner password</label>` +
    `<input id="password" type="password" name="password" autocomplete="current-password" autofocus required>` +
    `<button type="submit">Sign in</button></form></body></html>`;
  return { html, headers: pageHeaders(redirectOrigin) };
}
function renderErrorPage(message) {
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Authorization error</title></head>` +
    `<body><h1>Authorization error</h1><p>${esc(message)}</p></body></html>`;
}
function formObject(buffer) {
  const out = Object.create(null);
  for (const [k, v] of new URLSearchParams(buffer.toString('utf8'))) if (!(k in out)) out[k] = v;
  return out;
}
function queryObject(url) {
  const out = Object.create(null);
  for (const [k, v] of url.searchParams) if (!(k in out)) out[k] = v;
  return out;
}
function decodeFormComponent(s) {
  try { return decodeURIComponent(String(s).replace(/\+/g, ' ')); } catch { return null; }
}
function readBody(req, limit = MAX_BODY) {
  return new Promise((resolve, reject) => {
    const chunks = []; let size = 0, done = false;
    const fail = (code) => { if (done) return; done = true; const err = new Error(code); err.code = code; reject(err); };
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > limit) { fail('TOO_LARGE'); return; }
      chunks.push(chunk);
    });
    req.on('end', () => { if (!done) { done = true; resolve(Buffer.concat(chunks)); } });
    req.on('error', () => fail('ABORTED'));
    req.on('aborted', () => fail('ABORTED'));
  });
}
function validateAuthorize(params, config) {
  const clientId = String(params.client_id ?? ''), redirectUri = String(params.redirect_uri ?? '');
  if (!safeEqualStr(clientId, config.clientId)) return { kind: 'page400', error: 'unauthorized_client', description: 'Unknown OAuth client.' };
  if (!config.redirectUris.has(redirectUri)) return { kind: 'page400', error: 'invalid_request', description: 'redirect_uri is not registered.' };
  const state = params.state === undefined ? '' : String(params.state);
  const failR = (error, description) => ({ kind: 'redirect', redirectUri, state, error, description });
  if (String(params.response_type ?? '') !== 'code') return failR('unsupported_response_type', 'Only authorization code is supported.');
  if (String(params.code_challenge_method ?? '') !== 'S256') return failR('invalid_request', 'PKCE S256 is required.');
  const challenge = String(params.code_challenge ?? '');
  if (!/^[A-Za-z0-9_-]{43,128}$/.test(challenge)) return failR('invalid_request', 'Invalid PKCE code challenge.');
  if (String(params.resource ?? '') !== config.resource) return failR('invalid_target', 'Unexpected OAuth resource.');
  let scope;
  try { scope = validatedScope(params.scope, Boolean(config.controlUpstream)); } catch (e) { return failR('invalid_scope', e instanceof Error ? e.message : 'Invalid scope.'); }
  return { kind: 'ok', redirectUri, state, values: {
    client_id: config.clientId, redirect_uri: redirectUri, response_type: 'code', code_challenge: challenge,
    code_challenge_method: 'S256', resource: config.resource, scope, state,
  } };
}
function makeErrorObject(code, role = 'read') {
  const control = role === 'control';
  const map = control ? {
    LAPTOP_OFFLINE: ['the laptop running the OscilloAgent control upstream is offline or the control SSH tunnel is not connected',
      'Check that the laptop is online and oscilloagent-tunnel.service forwards control port 3122.'],
    SCOPE_SERVER_DOWN: ['the OscilloAgent control upstream server on the laptop closed the connection',
      'Check oscilloagent-mcp-control.service on the laptop.'],
    UPSTREAM_TIMEOUT: ['the OscilloAgent control upstream did not send response headers in time',
      'The control server may be busy with a capture; retry in a minute.'],
  } : {
    LAPTOP_OFFLINE: ['the laptop running the scope server is offline or the SSH tunnel is not connected',
      'Check that the laptop is online and oscilloagent-tunnel.service is connected to the VPS.'],
    SCOPE_SERVER_DOWN: ['the scope MCP server on the laptop closed the connection',
      'Check oscilloagent-mcp-http.service on the laptop.'],
    UPSTREAM_TIMEOUT: ['the scope server did not send response headers in time',
      'The device may be busy with a capture; retry in a minute.'],
  };
  const [description, hint] = map[code];
  return { code, message: `No measurement was obtained: ${description}.`, hint };
}
function clientIp(req) {
  const peer = req.socket.remoteAddress || 'unknown';
  const loopback = peer === '127.0.0.1' || peer === '::1' || peer === '::ffff:127.0.0.1' ||
    peer.startsWith('::ffff:127.') || peer.startsWith('127.');
  if (loopback) {
    const forwarded = req.headers['x-forwarded-for'];
    if (typeof forwarded === 'string' && forwarded.trim() !== '') {
      const parts = forwarded.split(',').map((x) => x.trim()).filter(Boolean);
      if (parts.length) return parts[parts.length - 1].slice(0, 64);
    }
  }
  return peer.slice(0, 64);
}
function logField(value) { const s = typeof value === 'string' ? value : ''; return LOG_FIELD_RE.test(s) ? s : '-'; }
function probeUpstream(upstream, timeoutMs = 300) {
  return new Promise((resolve) => {
    const socket = net.connect({ host: upstream.hostname.replace(/^\[|\]$/g, ''), port: upstream.port || 80 });
    let done = false;
    const finish = (ok) => { if (done) return; done = true; socket.destroy(); resolve(ok); };
    socket.setTimeout(timeoutMs, () => finish(false));
    socket.once('connect', () => finish(true));
    socket.once('error', () => finish(false));
  });
}

export function createGateway(config, options = {}) {
  const now = options.now ?? (() => Date.now());
  const log = options.log ?? ((line) => process.stdout.write(`${line}\n`));
  const upstreamTimeoutMs = options.upstreamTimeoutMs ?? 90000;
  const db = openDb(config.db);
  const scryptAsync = promisify(crypto.scrypt);
  const fixedBuckets = new Map(), ipFailures = new Map();
  let globalFailures = [];
  function pruneFixed(t) {
    if (fixedBuckets.size < 4096) return;
    for (const [key, entry] of fixedBuckets) if (t >= entry.reset) fixedBuckets.delete(key);
    while (fixedBuckets.size >= 4096) fixedBuckets.delete(fixedBuckets.keys().next().value);
  }
  function rateAllow(key, limit, windowMs) {
    const t = now(); let entry = fixedBuckets.get(key);
    if (!entry || t >= entry.reset) { entry = { reset: t + windowMs, count: 0 }; fixedBuckets.set(key, entry); pruneFixed(t); }
    if (entry.count >= limit) return { allowed: false, retryAfter: Math.max(1, Math.ceil((entry.reset - t) / 1000)) };
    entry.count += 1;
    return { allowed: true };
  }
  function pruneTimestamps(arr, t) { while (arr.length && arr[0].t <= t - FAIL_WINDOW_MS) arr.shift(); return arr; }
  let passwordAttemptSeq = 0;
  function reservePasswordAttempt(ip) {
    const t = now(); pruneTimestamps(globalFailures, t);
    let arr = ipFailures.get(ip);
    if (!arr) { arr = []; ipFailures.set(ip, arr); }
    pruneTimestamps(arr, t);
    if (ipFailures.size > 4096) {
      for (const [key, val] of ipFailures) { pruneTimestamps(val, t); if (!val.length) ipFailures.delete(key); }
      while (ipFailures.size > 4096) ipFailures.delete(ipFailures.keys().next().value);
    }
    const ipBlocked = arr.length >= FAIL_PER_IP, globalBlocked = globalFailures.length >= FAIL_GLOBAL;
    if (ipBlocked || globalBlocked) {
      let retry = 1;
      if (ipBlocked) retry = Math.max(retry, Math.ceil((arr[0].t + FAIL_WINDOW_MS - t) / 1000));
      if (globalBlocked) retry = Math.max(retry, Math.ceil((globalFailures[0].t + FAIL_WINDOW_MS - t) / 1000));
      return { blocked: retry };
    }
    const entry = { t, id: ++passwordAttemptSeq };
    arr.push(entry); globalFailures.push(entry);
    return {
      blocked: null,
      release: () => {
        const gi = globalFailures.indexOf(entry);
        if (gi !== -1) globalFailures.splice(gi, 1);
        const current = ipFailures.get(ip);
        if (current) {
          const ii = current.indexOf(entry);
          if (ii !== -1) current.splice(ii, 1);
          if (!current.length) ipFailures.delete(ip);
        }
      },
    };
  }
  let scryptActive = 0;
  const scryptWaiters = [];
  async function acquireScrypt() {
    if (scryptActive < SCRYPT_MAX_ACTIVE) { scryptActive += 1; return true; }
    if (scryptWaiters.length >= SCRYPT_MAX_WAITING) return false;
    await new Promise((resolve) => scryptWaiters.push(resolve));
    return true;
  }
  function releaseScrypt() { const next = scryptWaiters.shift(); if (next) next(); else scryptActive -= 1; }
  async function verifyPassword(password) {
    if (!(await acquireScrypt())) return { queueFull: true };
    try {
      const { N, r, p, salt, hash } = config.ownerPassword;
      const derived = await scryptAsync(password, salt, hash.length, { N, r, p, maxmem: Math.max(32 * 1024 * 1024, 256 * N * r) });
      return { ok: derived.length === hash.length && crypto.timingSafeEqual(derived, hash) };
    } catch { return { ok: false }; } finally { releaseScrypt(); }
  }
  async function verifyClient(clientId, secret) {
    const got = crypto.createHash('sha256').update(String(secret), 'utf8').digest();
    const expected = Buffer.from(config.clientSecretSha256, 'hex');
    return safeEqualStr(clientId, config.clientId) && got.length === expected.length && crypto.timingSafeEqual(got, expected);
  }
  function extractClientCredentials(req, form) {
    const header = String(req.headers.authorization ?? '');
    const formId = form.client_id === undefined ? '' : String(form.client_id);
    const formSecret = form.client_secret === undefined ? '' : String(form.client_secret);
    if (/^basic /i.test(header)) {
      let raw;
      try { raw = Buffer.from(header.slice(6).trim(), 'base64').toString('utf8'); } catch { return { problem: true }; }
      const idx = raw.indexOf(':');
      if (idx < 0) return { problem: true };
      const id = decodeFormComponent(raw.slice(0, idx)), secret = decodeFormComponent(raw.slice(idx + 1));
      if (id === null || secret === null) return { problem: true };
      if (formSecret !== '' && ((formId !== '' && formId !== id) || !safeEqualStr(formSecret, secret))) return { problem: true };
      return { clientId: id, secret };
    }
    if (formSecret === '') return { problem: true };
    return { clientId: formId, secret: formSecret };
  }
  function redirectOAuth(res, redirectUri, state, params) {
    const target = new URL(redirectUri);
    for (const [k, v] of Object.entries(params)) target.searchParams.set(k, v);
    if (state) target.searchParams.set('state', state);
    target.searchParams.set('iss', config.issuer);
    res.writeHead(302, { Location: target.toString(), ...pageHeaders(originOf(redirectUri)) });
    res.end();
  }
  function issuePair(t, familyId, scope, resource) {
    const access = randomToken(32), refresh = randomToken(48);
    db.prepare(`INSERT INTO oauth_access_tokens (token_hash, family_id, client_id, scope, resource, created_at, expires_at, revoked_at)
      VALUES (?, ?, ?, ?, ?, ?, ?, NULL)`).run(sha256Hex(access), familyId, config.clientId, scope, resource, t, t + ACCESS_TTL_MS);
    db.prepare(`INSERT INTO oauth_refresh_tokens (token_hash, family_id, client_id, scope, resource, created_at, expires_at, consumed_at, revoked_at)
      VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)`).run(sha256Hex(refresh), familyId, config.clientId, scope, resource, t, t + REFRESH_TTL_MS);
    return { access_token: access, token_type: 'Bearer', expires_in: 3600, refresh_token: refresh, scope };
  }
  function revokeFamily(familyId, t) {
    db.prepare('UPDATE oauth_access_tokens SET revoked_at=? WHERE family_id=? AND revoked_at IS NULL').run(t, familyId);
    db.prepare('UPDATE oauth_refresh_tokens SET revoked_at=? WHERE family_id=? AND revoked_at IS NULL').run(t, familyId);
  }
  function lookupAccess(token, t) {
    if (!token) return null;
    const row = db.prepare('SELECT * FROM oauth_access_tokens WHERE token_hash=?').get(sha256Hex(token));
    if (!row || row.revoked_at !== null || row.expires_at <= t) return null;
    if (row.client_id !== config.clientId || row.resource !== config.resource) return null;
    return row;
  }

  async function handleAuthorizeGet(req, res, url, ctx) {
    ctx.route = 'authorize';
    const rl = rateAllow(`authorize:${clientIp(req)}`, 60, 60000);
    if (!rl.allowed) {
      res.setHeader('Retry-After', String(rl.retryAfter)); ctx.outcome = 'rate_limited';
      return oauthJsonError(res, 429, 'temporarily_unavailable', 'OAuth request quota exceeded.');
    }
    const v = validateAuthorize(queryObject(url), config);
    if (v.kind === 'page400') { ctx.outcome = v.error; return sendHtml(res, 400, renderErrorPage(v.description), pageHeaders()); }
    if (v.kind === 'redirect') {
      ctx.outcome = v.error;
      return redirectOAuth(res, v.redirectUri, v.state, { error: v.error, error_description: v.description });
    }
    ctx.outcome = 'password_page';
    const page = renderPasswordPage({ clientId: config.clientId, values: v.values, error: '',
      actionPath: config.paths.authorize, redirectOrigin: originOf(v.redirectUri) });
    return sendHtml(res, 200, page.html, page.headers);
  }

  async function handleAuthorizePost(req, res, ctx) {
    ctx.route = 'authorize';
    const ip = clientIp(req), rl = rateAllow(`authorize:${ip}`, 60, 60000);
    if (!rl.allowed) {
      req.resume(); res.setHeader('Retry-After', String(rl.retryAfter)); ctx.outcome = 'rate_limited';
      return oauthJsonError(res, 429, 'temporarily_unavailable', 'OAuth request quota exceeded.');
    }
    let body;
    try { body = await readBody(req); } catch (err) {
      ctx.outcome = err.code === 'TOO_LARGE' ? 'body_too_large' : 'client_aborted';
      if (err.code === 'TOO_LARGE') { req.resume(); return sendJson(res, 413, { error: 'invalid_request', error_description: 'Request body too large.' }); }
      return;
    }
    const vb = validateAuthorize(formObject(body), config);
    if (vb.kind === 'page400') { ctx.outcome = vb.error; return sendHtml(res, 400, renderErrorPage(vb.description), pageHeaders()); }
    if (vb.kind === 'redirect') {
      ctx.outcome = vb.error;
      return redirectOAuth(res, vb.redirectUri, vb.state, { error: vb.error, error_description: vb.description });
    }
    const redirectOrigin = originOf(vb.redirectUri);
    const form = formObject(body);
    const controlChecked = form.control === '1';
    const render = (status, message, extra = {}) => {
      const page = renderPasswordPage({ clientId: config.clientId, values: vb.values, error: message,
        actionPath: config.paths.authorize, redirectOrigin, controlChecked });
      return sendHtml(res, status, page.html, { ...page.headers, ...extra });
    };
    const origin = req.headers.origin;
    if (origin !== undefined && String(origin) !== config.issuerOrigin) {
      ctx.outcome = 'forbidden_origin'; return render(403, 'The request must come from the issuer origin.');
    }
    const reservation = reservePasswordAttempt(ip);
    if (reservation.blocked !== null) {
      ctx.outcome = 'rate_limited';
      return render(429, 'Too many attempts. Try again later.', { 'Retry-After': String(reservation.blocked) });
    }
    const verified = await verifyPassword(String(form.password ?? ''));
    if (verified.queueFull) {
      reservation.release();
      ctx.outcome = 'scrypt_busy';
      return render(429, 'The server is busy checking passwords. Try again later.', { 'Retry-After': '1' });
    }
    if (!verified.ok) {
      ctx.outcome = 'bad_password';
      return render(401, 'Wrong password. Try again.');
    }
    reservation.release();
    const requestedScopes = parseScopes(vb.values.scope);
    const controlRequested = requestedScopes.includes(CONTROL_SCOPE);
    const grantControl = controlRequested && controlChecked;
    const grantedScope = controlRequested && !grantControl
      ? validatedScope(requestedScopes.filter((s) => s !== CONTROL_SCOPE).join(' '), Boolean(config.controlUpstream))
      : vb.values.scope;
    const t = now(), code = randomToken(32), familyId = crypto.randomBytes(16).toString('hex');
    cleanupDb(db, t);
    db.exec('BEGIN IMMEDIATE');
    try {
      db.prepare(`INSERT INTO oauth_codes (code_hash, client_id, redirect_uri, code_challenge, scope, resource, family_id, created_at, expires_at, consumed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)`).run(
        sha256Hex(code), config.clientId, vb.redirectUri, vb.values.code_challenge,
        grantedScope, config.resource, familyId, t, t + CODE_TTL_MS);
      db.exec('COMMIT');
    } catch (err) { try { db.exec('ROLLBACK'); } catch {} throw err; }
    ctx.outcome = 'code_issued';
    return redirectOAuth(res, vb.redirectUri, vb.state, { code });
  }

  async function handleToken(req, res, ctx) {
    ctx.route = 'token';
    const noStore = { 'Cache-Control': 'no-store', Pragma: 'no-cache' };
    const rl = rateAllow(`token:${clientIp(req)}`, 60, 60000);
    if (!rl.allowed) {
      req.resume(); res.setHeader('Retry-After', String(rl.retryAfter)); ctx.outcome = 'rate_limited';
      return oauthJsonError(res, 429, 'temporarily_unavailable', 'OAuth request quota exceeded.');
    }
    let body;
    try { body = await readBody(req); } catch (err) {
      ctx.outcome = err.code === 'TOO_LARGE' ? 'body_too_large' : 'client_aborted';
      if (err.code === 'TOO_LARGE') { req.resume(); return oauthJsonError(res, 413, 'invalid_request', 'Request body too large.', noStore); }
      return;
    }
    const form = formObject(body), creds = extractClientCredentials(req, form);
    if (creds.problem || !(await verifyClient(creds.clientId, creds.secret))) {
      ctx.outcome = 'invalid_client';
      return oauthJsonError(res, 401, 'invalid_client', 'OAuth client authentication failed.',
        { ...noStore, 'WWW-Authenticate': 'Basic realm="oscilloagent-oauth"' });
    }
    const grantType = String(form.grant_type ?? '');
    if (form.resource !== undefined && String(form.resource) !== config.resource) {
      ctx.outcome = 'invalid_target';
      return oauthJsonError(res, 400, 'invalid_target', 'Unexpected OAuth resource.', noStore);
    }
    const t = now();

    if (grantType === 'authorization_code') {
      const code = String(form.code ?? ''), redirectUri = String(form.redirect_uri ?? '');
      const verifier = String(form.code_verifier ?? '');
      if (!code || !redirectUri || !verifier) {
        ctx.outcome = 'invalid_request';
        return oauthJsonError(res, 400, 'invalid_request', 'code, redirect_uri and code_verifier are required.', noStore);
      }
      let tokens = null, revoke = null, error = null;
      db.exec('BEGIN IMMEDIATE');
      try {
        const row = db.prepare('SELECT * FROM oauth_codes WHERE code_hash=?').get(sha256Hex(code));
        const invalid = ['invalid_grant', 'Authorization code is invalid, expired, or does not match PKCE.'];
        if (!row) error = invalid;
        else if (row.consumed_at !== null) { revoke = row.family_id; error = ['invalid_grant', 'Authorization code has already been used.']; }
        else if (row.expires_at <= t || row.client_id !== config.clientId || row.redirect_uri !== redirectUri ||
                 row.resource !== config.resource || !/^[A-Za-z0-9._~-]{43,128}$/.test(verifier) ||
                 !safeEqualStr(pkceS256(verifier), row.code_challenge)) error = invalid;
        else {
          const changed = db.prepare('UPDATE oauth_codes SET consumed_at=? WHERE code_hash=? AND consumed_at IS NULL')
            .run(t, sha256Hex(code)).changes;
          if (changed !== 1) { revoke = row.family_id; error = ['invalid_grant', 'Authorization code has already been used.']; }
          else { tokens = issuePair(t, row.family_id, row.scope, row.resource); cleanupDb(db, t); }
        }
        if (revoke) { revokeFamily(revoke, t); db.exec('COMMIT'); } else if (error) db.exec('ROLLBACK'); else db.exec('COMMIT');
      } catch (err) { try { db.exec('ROLLBACK'); } catch {} throw err; }
      if (error) { ctx.outcome = error[0]; return oauthJsonError(res, 400, error[0], error[1], noStore); }
      ctx.outcome = 'ok';
      return sendJson(res, 200, tokens, noStore);
    }

    if (grantType === 'refresh_token') {
      const refreshToken = String(form.refresh_token ?? '');
      if (!refreshToken) {
        ctx.outcome = 'invalid_request';
        return oauthJsonError(res, 400, 'invalid_request', 'refresh_token is required.', noStore);
      }
      let tokens = null, revoke = null, error = null;
      db.exec('BEGIN IMMEDIATE');
      try {
        const row = db.prepare('SELECT * FROM oauth_refresh_tokens WHERE token_hash=?').get(sha256Hex(refreshToken));
        if (!row) error = ['invalid_grant', 'Refresh token is invalid or expired.'];
        else if (row.consumed_at !== null || row.revoked_at !== null) {
          revoke = row.family_id; error = ['invalid_grant', 'Refresh token has already been used.'];
        } else if (row.expires_at <= t || row.client_id !== config.clientId || row.resource !== config.resource) {
          error = ['invalid_grant', 'Refresh token is invalid or expired.'];
        } else if (form.scope !== undefined) {
          try { if (validatedScope(form.scope, Boolean(config.controlUpstream)) !== row.scope) error = ['invalid_scope', 'Refresh scope must match the original grant.']; }
          catch (e) { error = ['invalid_scope', e instanceof Error ? e.message : 'Invalid scope.']; }
        }
        if (!error) {
          const changed = db.prepare('UPDATE oauth_refresh_tokens SET consumed_at=? WHERE token_hash=? AND consumed_at IS NULL AND revoked_at IS NULL')
            .run(t, sha256Hex(refreshToken)).changes;
          if (changed !== 1) { revoke = row.family_id; error = ['invalid_grant', 'Refresh token has already been used.']; }
          else { tokens = issuePair(t, row.family_id, row.scope, row.resource); cleanupDb(db, t); }
        }
        if (revoke) { revokeFamily(revoke, t); db.exec('COMMIT'); } else if (error) db.exec('ROLLBACK'); else db.exec('COMMIT');
      } catch (err) { try { db.exec('ROLLBACK'); } catch {} throw err; }
      if (error) { ctx.outcome = error[0]; return oauthJsonError(res, 400, error[0], error[1], noStore); }
      ctx.outcome = 'ok';
      return sendJson(res, 200, tokens, noStore);
    }
    ctx.outcome = 'unsupported_grant_type';
    return oauthJsonError(res, 400, 'unsupported_grant_type', 'Only authorization_code and refresh_token are supported.', noStore);
  }

  function bearerChallenge(sent) {
    return `Bearer resource_metadata="${config.metadataUrl}", scope="${SCOPE}"${sent ? ', error="invalid_token"' : ''}`;
  }

  async function handleProxy(req, res, ctx) {
    ctx.route = 'proxy';
    const origin = req.headers.origin;
    if (origin !== undefined && !config.allowedOrigins.has(String(origin).toLowerCase())) {
      ctx.outcome = 'forbidden_origin'; req.resume();
      return sendJson(res, 403, { jsonrpc: '2.0', error: { code: -32003, message: 'Forbidden origin.' }, id: null });
    }
    const authHeader = req.headers.authorization ?? '';
    const token = /^Bearer\s+/i.test(authHeader) ? String(authHeader).replace(/^Bearer\s+/i, '').trim() : '';
    const sent = token !== '', t = now();
    const looksValidToken = /^[A-Za-z0-9_-]{43}$/.test(token);
    if (!looksValidToken) {
      req.resume();
      const rl = rateAllow(`proxy-unauth:${clientIp(req)}`, 120, 60000);
      if (!rl.allowed) {
        res.setHeader('Retry-After', String(rl.retryAfter)); ctx.outcome = 'rate_limited';
        return sendJson(res, 429, { jsonrpc: '2.0', error: { code: -32001, message: 'Request quota exceeded.' }, id: null });
      }
      ctx.outcome = sent ? 'invalid_token' : 'missing_token';
      return sendJson(res, 401, { jsonrpc: '2.0', error: { code: -32004, message: 'OAuth bearer authorization required.' }, id: null },
        { 'WWW-Authenticate': bearerChallenge(sent) });
    }
    const row = lookupAccess(token, t);
    if (!row) {
      req.resume();
      const rl = rateAllow(`proxy-unauth:${clientIp(req)}`, 120, 60000);
      if (!rl.allowed) {
        res.setHeader('Retry-After', String(rl.retryAfter)); ctx.outcome = 'rate_limited';
        return sendJson(res, 429, { jsonrpc: '2.0', error: { code: -32001, message: 'Request quota exceeded.' }, id: null });
      }
      ctx.outcome = 'invalid_token';
      return sendJson(res, 401, { jsonrpc: '2.0', error: { code: -32004, message: 'OAuth bearer authorization required.' }, id: null },
        { 'WWW-Authenticate': bearerChallenge(true) });
    }
    const tokenScopes = parseScopes(row.scope);
    if (!tokenScopes.includes(SCOPE)) {
      req.resume(); ctx.outcome = 'insufficient_scope';
      return sendJson(res, 403, { jsonrpc: '2.0', error: { code: -32003, message: 'Insufficient scope.' }, id: null },
        { 'WWW-Authenticate': `Bearer resource_metadata="${config.metadataUrl}", error="insufficient_scope", scope="${SCOPE}"` });
    }
    if (req.method !== 'POST') {
      req.resume(); ctx.outcome = 'method_not_allowed';
      return sendJson(res, 405, { jsonrpc: '2.0', error: { code: -32000, message: 'Method not allowed.' }, id: null }, { Allow: 'POST' });
    }
    const rl = rateAllow(`proxy-family:${row.family_id}`, 120, 60000);
    if (!rl.allowed) {
      req.resume(); res.setHeader('Retry-After', String(rl.retryAfter)); ctx.outcome = 'rate_limited';
      return sendJson(res, 429, { jsonrpc: '2.0', error: { code: -32001, message: 'Request quota exceeded.' }, id: null });
    }
    let body;
    try { body = await readBody(req); } catch (err) {
      ctx.outcome = err.code === 'TOO_LARGE' ? 'body_too_large' : 'client_aborted';
      if (err.code === 'TOO_LARGE') { req.resume(); return sendJson(res, 413, { jsonrpc: '2.0', error: { code: -32000, message: 'Request body too large.' }, id: null }); }
      return;
    }
    let parsed = null;
    try { parsed = JSON.parse(body.toString('utf8')); } catch {}
    const obj = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null;
    const usableId = obj && (typeof obj.id === 'string' || typeof obj.id === 'number') ? obj.id : null;
    const toolsCall = Boolean(obj && obj.method === 'tools/call');
    if (obj) {
      if (typeof obj.method === 'string') ctx.method = obj.method;
      if (obj.params && typeof obj.params === 'object' && typeof obj.params.name === 'string') ctx.tool = obj.params.name;
    }
    const isControl = tokenScopes.includes(CONTROL_SCOPE);
    const upstream = isControl ? config.controlUpstream : config.upstream, headers = {};
    if (!upstream) {
      ctx.outcome = 'control_upstream_unconfigured';
      return sendJson(res, 503, { jsonrpc: '2.0', id: usableId === null ? null : usableId,
        error: { code: -32000, message: 'The control upstream is not configured.' } });
    }
    for (const [key, value] of Object.entries(req.headers)) {
      const lk = key.toLowerCase();
      if (lk === 'content-type' || lk === 'accept' || lk === 'last-event-id' || lk.startsWith('mcp-')) headers[lk] = value;
    }
    headers.host = upstream.host; headers['content-length'] = String(body.length); headers.connection = 'close';
    let failed = false, headersReceived = false, upstreamReq = null, timer = null;
    const sendFailure = (code) => {
      if (failed) return;
      failed = true;
      if (timer) clearTimeout(timer);
      ctx.outcome = `upstream_${code}`;
      if (res.headersSent || res.writableEnded) { res.destroy(); return; }
      const errObj = makeErrorObject(code, isControl ? 'control' : 'read');
      if (toolsCall && usableId !== null) {
        return sendJson(res, 200, { jsonrpc: '2.0', id: usableId,
          result: { resultType: 'complete', isError: true, content: [{ type: 'text', text: JSON.stringify(errObj) }] } });
      }
      return sendJson(res, 503, { jsonrpc: '2.0', id: usableId === null ? null : usableId,
        error: { code: -32000, message: errObj.message, data: errObj } });
    };
    try {
      upstreamReq = http.request({
        protocol: upstream.protocol, hostname: upstream.hostname.replace(/^\[|\]$/g, ''), port: upstream.port || 80,
        path: `${upstream.pathname}${upstream.search}`, method: 'POST', headers, agent: false,
      });
    } catch { return sendFailure('SCOPE_SERVER_DOWN'); }
    timer = setTimeout(() => {
      if (!headersReceived && !failed) { try { upstreamReq.destroy(); } catch {} sendFailure('UPSTREAM_TIMEOUT'); }
    }, upstreamTimeoutMs);
    res.on('close', () => {
      if (!res.writableFinished) {
        if (!ctx.outcome) ctx.outcome = 'client_aborted';
        if (upstreamReq && !upstreamReq.destroyed) upstreamReq.destroy();
      }
    });
    upstreamReq.on('error', (err) => {
      if (headersReceived) { if (!res.writableEnded) res.destroy(); return; }
      if (failed) return;
      sendFailure(err && err.code === 'ECONNREFUSED' ? 'LAPTOP_OFFLINE' : 'SCOPE_SERVER_DOWN');
    });
    upstreamReq.on('close', () => { if (!headersReceived && !failed) sendFailure('SCOPE_SERVER_DOWN'); });
    upstreamReq.on('response', (response) => {
      if (headersReceived || failed) { response.destroy(); return; }
      headersReceived = true;
      if (timer) { clearTimeout(timer); timer = null; }
      const outHeaders = {};
      let hasCacheControl = false;
      for (const [key, value] of Object.entries(response.headers)) {
        const lk = key.toLowerCase();
        if (lk === 'content-type' || lk === 'allow' || lk.startsWith('mcp-')) outHeaders[key] = value;
        else if (lk === 'cache-control') { outHeaders[key] = value; hasCacheControl = true; }
      }
      if (!hasCacheControl) outHeaders['cache-control'] = 'no-store';
      res.writeHead(response.statusCode || 502, outHeaders);
      const abort = () => { if (!res.writableEnded) res.destroy(); if (!ctx.outcome) ctx.outcome = 'upstream_aborted'; };
      response.on('aborted', abort);
      response.on('error', abort);
      response.on('end', () => { if (!ctx.outcome) ctx.outcome = 'ok'; });
      response.pipe(res);
    });
    upstreamReq.end(body);
  }

  const server = http.createServer((req, res) => {
    const started = now(), ctx = { route: 'unknown', outcome: '', method: '-', tool: '-' };
    let logged = false;
    const emitLog = () => {
      if (logged) return;
      logged = true;
      const outcome = ctx.outcome || (res.writableFinished ? 'ok' : 'aborted');
      log(`${new Date(now()).toISOString()} route=${ctx.route} status=${res.statusCode} duration_ms=${Math.max(0, now() - started)} ` +
        `method=${logField(ctx.method)} tool=${logField(ctx.tool)} outcome=${logField(outcome)}`);
    };
    res.on('finish', emitLog); res.on('close', emitLog);
    const run = async () => {
      let url;
      try { url = new URL(req.url || '/', 'http://localhost'); } catch {
        ctx.outcome = 'bad_url';
        return sendJson(res, 400, { error: 'invalid_request', error_description: 'Bad request URL.' });
      }
      const pathname = url.pathname, method = req.method || 'GET';
      if (pathname === '/healthz' && method === 'GET') {
        ctx.route = 'health';
        if (!config.controlUpstream) {
          ctx.outcome = 'ok';
          return sendJson(res, 200, { status: 'ok' });
        }
        const [readUp, controlUp] = await Promise.all([probeUpstream(config.upstream), probeUpstream(config.controlUpstream)]);
        const ok = readUp && controlUp;
        ctx.outcome = ok ? 'ok' : 'degraded';
        return sendJson(res, ok ? 200 : 503, {
          status: ok ? 'ok' : 'degraded',
          upstreams: { read: readUp ? 'ok' : 'down', control: controlUp ? 'ok' : 'down' },
        });
      }
      if (pathname === config.paths.resourceMetadata && method === 'GET') {
        ctx.route = 'metadata'; ctx.outcome = 'ok';
        return sendJson(res, 200, { resource: config.resource, authorization_servers: [config.issuer],
          bearer_methods_supported: ['header'],
          scopes_supported: config.controlUpstream ? [SCOPE, CONTROL_SCOPE] : [SCOPE],
          code_challenge_methods_supported: ['S256'] },
        { 'Cache-Control': 'public, max-age=300' });
      }
      const isAuthMetadata = pathname === config.paths.authMetadata ||
        (config.paths.authMetadataSuffix && pathname === config.paths.authMetadataSuffix);
      if (isAuthMetadata && method === 'GET') {
        ctx.route = 'metadata'; ctx.outcome = 'ok';
        return sendJson(res, 200, { issuer: config.issuer, authorization_endpoint: `${config.issuer}/authorize`,
          token_endpoint: `${config.issuer}/token`, response_types_supported: ['code'],
          grant_types_supported: ['authorization_code', 'refresh_token'],
          token_endpoint_auth_methods_supported: ['client_secret_basic', 'client_secret_post'],
          code_challenge_methods_supported: ['S256'],
          scopes_supported: config.controlUpstream ? [SCOPE, CONTROL_SCOPE, OFFLINE_SCOPE] : [SCOPE, OFFLINE_SCOPE],
          authorization_response_iss_parameter_supported: true }, { 'Cache-Control': 'public, max-age=300' });
      }
      if (pathname === config.paths.authorize && method === 'GET') return handleAuthorizeGet(req, res, url, ctx);
      if (pathname === config.paths.authorize && method === 'POST') return handleAuthorizePost(req, res, ctx);
      if (pathname === config.paths.token && method === 'POST') return handleToken(req, res, ctx);
      if (pathname === config.paths.resource) return handleProxy(req, res, ctx);
      ctx.outcome = 'not_found'; req.resume();
      return sendJson(res, 404, { error: 'not_found' });
    };
    run().catch((err) => {
      ctx.outcome = 'server_error';
      const name = err && err.name ? String(err.name).slice(0, 32) : 'Error';
      if (!res.headersSent) sendJson(res, 500, { error: 'server_error', error_description: name });
      else if (!res.writableEnded) res.destroy();
    });
  });
  server.headersTimeout = RECEIVE_TIMEOUT_MS; server.requestTimeout = RECEIVE_TIMEOUT_MS;
  function close() {
    return new Promise((resolve) => {
      server.close(() => { try { db.close(); } catch {} resolve(); });
      if (typeof server.closeAllConnections === 'function') server.closeAllConnections();
    });
  }
  return { server, db, close, config };
}

let pendingTtyInput = '';
async function askHidden(promptText) {
  return new Promise((resolve, reject) => {
    const stdin = process.stdin;
    process.stdout.write(promptText);
    let value = '', done = false;
    const cleanup = () => {
      if (done) return;
      done = true;
      stdin.removeListener('data', onData);
      stdin.setRawMode(false); stdin.pause();
    };
    const feed = () => {
      for (let i = 0; i < pendingTtyInput.length; i += 1) {
        const ch = pendingTtyInput[i];
        if (ch === '\r' || ch === '\n') {
          pendingTtyInput = pendingTtyInput.slice(i + 1);
          cleanup(); process.stdout.write('\n'); resolve(value); return true;
        }
        if (ch === '\u0003') {
          pendingTtyInput = ''; cleanup(); process.stdout.write('\n'); reject(new Error('aborted')); return true;
        }
        if (ch === '\u007f' || ch === '\b') { if (value.length) value = value.slice(0, -1); continue; }
        if (ch >= ' ') value += ch;
      }
      pendingTtyInput = '';
      return false;
    };
    const onData = (chunk) => { pendingTtyInput += chunk; feed(); };
    stdin.setRawMode(true); stdin.resume(); stdin.setEncoding('utf8');
    if (!feed()) stdin.on('data', onData);
  });
}

async function cmdInitSecrets() {
  if (!process.stdin.isTTY) { process.stderr.write('init-secrets requires a TTY on stdin\n'); process.exitCode = 1; return; }
  let first, second;
  try {
    first = await askHidden('Owner password (at least 12 characters): ');
    second = await askHidden('Repeat owner password: ');
  } catch { process.stderr.write('aborted\n'); process.exitCode = 1; return; }
  if (first.length < 12) { process.stderr.write('password must be at least 12 characters\n'); process.exitCode = 1; return; }
  if (first !== second) { process.stderr.write('passwords do not match\n'); process.exitCode = 1; return; }
  const N = 16384, r = 8, p = 1, salt = crypto.randomBytes(16);
  const derived = await promisify(crypto.scrypt)(first, salt, 32, { N, r, p, maxmem: Math.max(32 * 1024 * 1024, 256 * N * r) });
  const scryptText = `scrypt$${N}$${r}$${p}$${salt.toString('base64url')}$${derived.toString('base64url')}`;
  const clientSecret = randomToken(32), secretHash = sha256Hex(clientSecret);
  process.stdout.write('\n# Lines for /etc/oscilloagent-mcp.env:\n');
  process.stdout.write(`OSCILLOAGENT_CLIENT_SECRET_SHA256=${secretHash}\nOSCILLOAGENT_OWNER_PASSWORD_SCRYPT=${scryptText}\n\n`);
  process.stdout.write('# ChatGPT connector client secret (shown once; not stored on the server):\n');
  process.stdout.write(`${clientSecret}\n`);
}

function cmdRevokeAll(env) {
  const dbPath = envValue(env, 'OSCILLOAGENT_DB') ?? DEFAULT_DB;
  const db = openDb(dbPath);
  try {
    const count = (table) => db.prepare(`SELECT COUNT(*) AS n FROM ${table}`).get().n;
    const codes = count('oauth_codes'), access = count('oauth_access_tokens'), refresh = count('oauth_refresh_tokens');
    db.prepare('DELETE FROM oauth_codes').run();
    db.prepare('DELETE FROM oauth_access_tokens').run();
    db.prepare('DELETE FROM oauth_refresh_tokens').run();
    process.stdout.write(`revoked codes=${codes} access_tokens=${access} refresh_tokens=${refresh}\n`);
  } finally { db.close(); }
}

function cmdCheckConfig(env) {
  const config = loadConfig(env);
  const lines = [`host=${config.host}`, `port=${config.port}`, `upstream=${config.upstream.toString()}`,
    ...(config.controlUpstream ? [`control_upstream=${config.controlUpstream.toString()}`] : []),
    `issuer=${config.issuer}`, `resource=${config.resource}`, `client_id=${config.clientId}`,
    `redirect_uris=${[...config.redirectUris].join(',')}`,
    `allowed_origins=${[...config.allowedOrigins].join(',')}`, `db=${config.db}`,
    'client_secret_sha256_configured=yes', 'owner_password_scrypt_configured=yes'];
  const publicPaths = [config.paths.resourceMetadata, config.paths.authMetadata,
    ...(config.paths.authMetadataSuffix ? [config.paths.authMetadataSuffix] : []),
    config.paths.authorize, config.paths.token, config.paths.resource, '/healthz'];
  for (const p of [...new Set(publicPaths)]) lines.push(`public_path=${p}`);
  process.stdout.write(`${lines.join('\n')}\n`);
}

async function main() {
  const command = process.argv[2] ?? 'serve';
  if (command === 'init-secrets') return cmdInitSecrets();
  if (command === 'revoke-all') return cmdRevokeAll(process.env);
  if (command === 'check-config') return cmdCheckConfig(process.env);
  if (command === 'serve') {
    let config;
    try { config = loadConfig(process.env, { forServe: true }); } catch (err) {
      if (err instanceof ConfigError) { process.stderr.write(`config error: ${err.variable}\n`); process.exitCode = 2; return; }
      throw err;
    }
    if (typeof process.getuid === 'function' && process.getuid() === 0) {
      process.stderr.write('refusing to serve as uid 0\n'); process.exitCode = 1; return;
    }
    const gateway = createGateway(config);
    gateway.server.on('error', (err) => { process.stderr.write(`listen error: ${err.code || 'unknown'}\n`); process.exit(1); });
    gateway.server.listen(config.port, config.host, () => {
      process.stdout.write(`oscilloagent-gateway listening on ${config.host}:${config.port}\n`);
    });
    const shutdown = () => { gateway.close().then(() => process.exit(0)); };
    process.on('SIGTERM', shutdown); process.on('SIGINT', shutdown);
    return;
  }
  process.stderr.write('usage: gateway.mjs [serve|init-secrets|revoke-all|check-config]\n');
  process.exitCode = 2;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((err) => {
    if (err instanceof ConfigError) { process.stderr.write(`config error: ${err.variable}\n`); process.exitCode = 2; }
    else { process.stderr.write(`error: ${err && err.name ? err.name : 'unknown'}\n`); process.exitCode = 1; }
  });
}
