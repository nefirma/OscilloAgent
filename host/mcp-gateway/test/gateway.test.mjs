import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { loadConfig, createGateway } from '../gateway.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const GATEWAY = path.join(HERE, '..', 'gateway.mjs');
const TMP_ROOT = fs.existsSync('/tmp/opencode') ? '/tmp/opencode' : os.tmpdir();
const CLIENT_ID = 'oscilloagent-chatgpt';
const CLIENT_SECRET = 'test-client-secret-0123456789abcdef';
const CLIENT_SECRET_SHA256 = crypto.createHash('sha256').update(CLIENT_SECRET).digest('hex');
const PASSWORD = 'test-password-12345';

function scryptText(password, N = 1024) {
  const r = 8, p = 1;
  const salt = crypto.randomBytes(16);
  const hash = crypto.scryptSync(password, salt, 32, { N, r, p, maxmem: 64 * 1024 * 1024 });
  return `scrypt$${N}$${r}$${p}$${salt.toString('base64url')}$${hash.toString('base64url')}`;
}
const PASSWORD_SCRYPT = scryptText(PASSWORD);

const ISSUER = 'https://example.org/oscilloagent-oauth';
const RESOURCE = 'https://example.org/oscilloagent-mcp';
const REDIRECT = 'https://chatgpt.com/connector_platform_oauth_redirect';
const ISSUER_ORIGIN = 'https://example.org';

function baseEnv(overrides = {}) {
  const dir = fs.mkdtempSync(path.join(TMP_ROOT, 'oscilloagent-gw-'));
  return {
    OSCILLOAGENT_DB: path.join(dir, 'oauth.sqlite3'),
    OSCILLOAGENT_CLIENT_SECRET_SHA256: CLIENT_SECRET_SHA256,
    OSCILLOAGENT_OWNER_PASSWORD_SCRYPT: PASSWORD_SCRYPT,
    ...overrides,
  };
}

function listen(server, host = '127.0.0.1') {
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, host, () => {
      const { port } = server.address();
      resolve(`http://127.0.0.1:${port}`);
    });
  });
}

function closeServer(server) {
  return new Promise((resolve) => {
    server.close(() => resolve());
    if (typeof server.closeAllConnections === 'function') server.closeAllConnections();
  });
}

async function makeUpstream(handler) {
  const requests = [];
  let connections = 0;
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      const body = Buffer.concat(chunks);
      requests.push({ method: req.method, url: req.url, headers: req.headers, body });
      handler(req, res, body, requests);
    });
  });
  server.on('connection', () => { connections += 1; });
  const url = await listen(server);
  return {
    server, url, requests, close: () => closeServer(server), host: new URL(url).host,
    get connections() { return connections; },
  };
}

function defaultUpstreamHandler(req, res, body) {
  let id = null;
  try { id = JSON.parse(body.toString('utf8')).id ?? null; } catch {}
  res.writeHead(200, { 'content-type': 'application/json', 'mcp-session-id': 'sess-1' });
  res.end(JSON.stringify({ jsonrpc: '2.0', id, result: { marker: 'UPSTREAM_OK' } }));
}

async function startGateway(envOverrides = {}, options = {}) {
  const env = baseEnv(envOverrides);
  const config = loadConfig(env);
  const logs = [];
  const clock = { value: options.startTime ?? 1_700_000_000_000 };
  const gateway = createGateway(config, {
    now: () => clock.value,
    log: (line) => logs.push(line),
    upstreamTimeoutMs: options.upstreamTimeoutMs ?? 500,
  });
  const url = await listen(gateway.server);
  return { gateway, config, url, logs, clock, close: () => gateway.close() };
}

function httpRequest(base, { method = 'GET', path: p = '/', headers = {}, body = null } = {}) {
  const u = new URL(p, base);
  const h = { ...headers };
  if (body !== null && body !== undefined && h['content-length'] === undefined) {
    h['content-length'] = String(Buffer.isBuffer(body) ? body.length : Buffer.byteLength(body));
  }
  return new Promise((resolve, reject) => {
    const req = http.request({
      hostname: u.hostname, port: u.port, path: `${u.pathname}${u.search}`, method, headers: h,
    }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => {
        const buffer = Buffer.concat(chunks);
        resolve({ status: res.statusCode, headers: res.headers, buffer, body: buffer.toString('utf8') });
      });
      res.on('error', reject);
    });
    req.on('error', reject);
    if (body !== null && body !== undefined) req.write(body);
    req.end();
  });
}

function pkce() {
  const verifier = crypto.randomBytes(32).toString('base64url');
  const challenge = crypto.createHash('sha256').update(verifier, 'ascii').digest('base64url');
  return { verifier, challenge };
}

function authorizeParams(challenge, overrides = {}) {
  return {
    client_id: CLIENT_ID,
    redirect_uri: REDIRECT,
    response_type: 'code',
    code_challenge: challenge,
    code_challenge_method: 'S256',
    resource: RESOURCE,
    scope: 'scopelab_read',
    state: 'state-123',
    ...overrides,
  };
}

function authorizePath(issuer = ISSUER) {
  return `${new URL(issuer).pathname.replace(/\/+$/, '')}/authorize`;
}
function tokenPath(issuer = ISSUER) {
  return `${new URL(issuer).pathname.replace(/\/+$/, '')}/token`;
}

function queryString(params) {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined) sp.set(k, v);
  return sp.toString();
}

async function getAuthorize(base, params, headers = {}, issuer = ISSUER) {
  return httpRequest(base, { path: `${authorizePath(issuer)}?${queryString(params)}`, headers });
}

async function postAuthorize(base, fields, headers = {}, issuer = ISSUER) {
  return httpRequest(base, {
    method: 'POST',
    path: authorizePath(issuer),
    headers: { 'content-type': 'application/x-www-form-urlencoded', origin: ISSUER_ORIGIN, ...headers },
    body: new URLSearchParams(fields).toString(),
  });
}

function basicHeader(id = CLIENT_ID, secret = CLIENT_SECRET) {
  return `Basic ${Buffer.from(`${id}:${secret}`).toString('base64')}`;
}

async function tokenRequest(base, fields, { basic = true, headers = {}, issuer = ISSUER } = {}) {
  const h = { 'content-type': 'application/x-www-form-urlencoded', ...headers };
  if (basic) h.authorization = basicHeader();
  return httpRequest(base, {
    method: 'POST', path: tokenPath(issuer), headers: h, body: new URLSearchParams(fields).toString(),
  });
}

function json(res) {
  return JSON.parse(res.body);
}

function decodeEntities(s) {
  return s.replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'");
}

function parseHidden(html) {
  const fields = {};
  for (const m of html.matchAll(/<input type="hidden" name="([^"]+)" value="([^"]*)">/g)) {
    fields[m[1]] = decodeEntities(m[2]);
  }
  return fields;
}

async function issueCode(base, overrides = {}, options = {}) {
  const { verifier, challenge } = pkce();
  const params = authorizeParams(challenge, overrides);
  const issuer = options.issuer ?? ISSUER;
  const page = await getAuthorize(base, params, options.headers ?? {}, issuer);
  assert.equal(page.status, 200);
  const hidden = parseHidden(page.body);
  const posted = await postAuthorize(base, { ...hidden, password: options.password ?? PASSWORD },
    options.headers ?? {}, issuer);
  assert.equal(posted.status, 302);
  const location = new URL(posted.headers.location);
  const code = location.searchParams.get('code');
  assert.ok(code);
  return { code, verifier, params, location, hidden };
}

async function obtainTokens(base, overrides = {}) {
  const { code, verifier, params } = await issueCode(base, overrides);
  const tok = await tokenRequest(base, {
    grant_type: 'authorization_code', code,
    redirect_uri: params.redirect_uri, code_verifier: verifier, resource: params.resource,
  });
  assert.equal(tok.status, 200);
  const tokens = json(tok);
  return { ...tokens, code, verifier, params };
}

function proxyCall(base, token, body, extraHeaders = {}, resourcePath = new URL(RESOURCE).pathname) {
  const headers = { 'content-type': 'application/json', accept: 'application/json', ...extraHeaders };
  if (token !== undefined && token !== null) headers.authorization = `Bearer ${token}`;
  return httpRequest(base, {
    method: 'POST', path: resourcePath, headers,
    body: typeof body === 'string' ? body : JSON.stringify(body),
  });
}

// --- 1. metadata -------------------------------------------------------------

test('1. metadata exact fields, path-based well-known and root paths', async () => {
  const gw = await startGateway();
  try {
    const authMeta = await httpRequest(gw.url, { path: '/.well-known/oauth-authorization-server/oscilloagent-oauth' });
    assert.equal(authMeta.status, 200);
    assert.deepEqual(json(authMeta), {
      issuer: ISSUER,
      authorization_endpoint: `${ISSUER}/authorize`,
      token_endpoint: `${ISSUER}/token`,
      response_types_supported: ['code'],
      grant_types_supported: ['authorization_code', 'refresh_token'],
      token_endpoint_auth_methods_supported: ['client_secret_basic', 'client_secret_post'],
      code_challenge_methods_supported: ['S256'],
      scopes_supported: ['scopelab_read', 'offline_access'],
      authorization_response_iss_parameter_supported: true,
    });
    const authMetaSuffix = await httpRequest(gw.url, { path: '/oscilloagent-oauth/.well-known/oauth-authorization-server' });
    assert.equal(authMetaSuffix.status, 200);
    assert.deepEqual(json(authMetaSuffix), json(authMeta));

    const resMeta = await httpRequest(gw.url, { path: '/.well-known/oauth-protected-resource/oscilloagent-mcp' });
    assert.equal(resMeta.status, 200);
    assert.deepEqual(json(resMeta), {
      resource: RESOURCE,
      authorization_servers: [ISSUER],
      bearer_methods_supported: ['header'],
      scopes_supported: ['scopelab_read'],
      code_challenge_methods_supported: ['S256'],
    });
    assert.equal((await httpRequest(gw.url, { path: '/.well-known/oauth-authorization-server' })).status, 404);
    assert.equal((await httpRequest(gw.url, { path: '/.well-known/oauth-protected-resource' })).status, 404);
    assert.deepEqual(json(await httpRequest(gw.url, { path: '/healthz' })), { status: 'ok' });
  } finally {
    await gw.close();
  }

  const rootGw = await startGateway({
    OSCILLOAGENT_ISSUER: 'https://example.org',
    OSCILLOAGENT_RESOURCE: 'https://example.org',
    OSCILLOAGENT_UPSTREAM: 'http://127.0.0.1:3121/mcp',
  });
  try {
    const authMeta = await httpRequest(rootGw.url, { path: '/.well-known/oauth-authorization-server' });
    assert.equal(authMeta.status, 200);
    assert.equal(json(authMeta).issuer, 'https://example.org');
    assert.equal(json(authMeta).authorization_endpoint, 'https://example.org/authorize');
    const resMeta = await httpRequest(rootGw.url, { path: '/.well-known/oauth-protected-resource' });
    assert.equal(resMeta.status, 200);
    assert.equal(json(resMeta).resource, 'https://example.org');
  } finally {
    await rootGw.close();
  }
});

// --- 2. full flow ------------------------------------------------------------

test('2. full flow: page, password, code, token, proxy, refresh and iss', async () => {
  const upstream = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    const { verifier, challenge } = pkce();
    const params = authorizeParams(challenge);
    const page = await getAuthorize(gw.url, params);
    assert.equal(page.status, 200);
    assert.match(page.body, /lang="en"/);
    assert.match(page.body, /read-only access to the oscilloscope/);
    assert.match(page.headers['content-security-policy'], /form-action 'self' https:\/\/chatgpt\.com/);
    assert.equal(page.headers['cache-control'], 'no-store');
    assert.equal(page.headers['referrer-policy'], 'same-origin');
    assert.equal(page.headers['x-content-type-options'], 'nosniff');
    assert.equal((page.body.match(/<script/g) || []).length, 0);
    const hidden = parseHidden(page.body);
    assert.equal(hidden.client_id, CLIENT_ID);
    assert.equal(hidden.redirect_uri, REDIRECT);
    assert.equal(hidden.code_challenge, challenge);
    assert.equal(hidden.resource, RESOURCE);
    assert.equal(hidden.scope, 'scopelab_read');
    assert.equal(hidden.state, 'state-123');

    const posted = await postAuthorize(gw.url, { ...hidden, password: PASSWORD });
    assert.equal(posted.status, 302);
    const loc = new URL(posted.headers.location);
    assert.ok(loc.searchParams.get('code'));
    assert.equal(loc.searchParams.get('state'), 'state-123');
    assert.equal(loc.searchParams.get('iss'), ISSUER);
    assert.match(posted.headers['content-security-policy'], /form-action 'self' https:\/\/chatgpt\.com/);

    const toc = await tokenRequest(gw.url, {
      grant_type: 'authorization_code', code: loc.searchParams.get('code'),
      redirect_uri: REDIRECT, code_verifier: verifier, resource: RESOURCE,
    });
    assert.equal(toc.status, 200);
    assert.equal(toc.headers['cache-control'], 'no-store');
    const tokens = json(toc);
    assert.equal(tokens.token_type, 'Bearer');
    assert.equal(tokens.expires_in, 3600);
    assert.equal(tokens.scope, 'scopelab_read');
    assert.ok(tokens.access_token && tokens.refresh_token);

    const call = await proxyCall(gw.url, tokens.access_token, { jsonrpc: '2.0', id: 1, method: 'tools/list' });
    assert.equal(call.status, 200);
    assert.equal(json(call).result.marker, 'UPSTREAM_OK');
    assert.equal(upstream.requests.length, 1);

    const refreshed = await tokenRequest(gw.url, {
      grant_type: 'refresh_token', refresh_token: tokens.refresh_token,
    });
    assert.equal(refreshed.status, 200);
    const newTokens = json(refreshed);
    assert.ok(newTokens.access_token && newTokens.refresh_token);
    const call2 = await proxyCall(gw.url, newTokens.access_token, { jsonrpc: '2.0', id: 2, method: 'tools/list' });
    assert.equal(call2.status, 200);
    assert.equal(upstream.requests.length, 2);

    const getRes = await httpRequest(gw.url, {
      method: 'GET', path: '/oscilloagent-mcp', headers: { authorization: `Bearer ${newTokens.access_token}` },
    });
    assert.equal(getRes.status, 405);
    assert.equal(getRes.headers.allow, 'POST');
    const delRes = await httpRequest(gw.url, {
      method: 'DELETE', path: '/oscilloagent-mcp', headers: { authorization: `Bearer ${newTokens.access_token}` },
    });
    assert.equal(delRes.status, 405);

    // Error redirect carries iss and state.
    const err = await getAuthorize(gw.url, authorizeParams(challenge, { response_type: 'token' }));
    assert.equal(err.status, 302);
    const errLoc = new URL(err.headers.location);
    assert.equal(errLoc.searchParams.get('error'), 'unsupported_response_type');
    assert.equal(errLoc.searchParams.get('state'), 'state-123');
    assert.equal(errLoc.searchParams.get('iss'), ISSUER);

    // ChatGPT sends the same credentials in Basic and in the form.
    const { verifier: v2, challenge: c2 } = pkce();
    const p2 = authorizeParams(c2);
    const page2 = await getAuthorize(gw.url, p2);
    const hidden2 = parseHidden(page2.body);
    const post2 = await postAuthorize(gw.url, { ...hidden2, password: PASSWORD });
    const code2 = new URL(post2.headers.location).searchParams.get('code');
    const both = await tokenRequest(gw.url, {
      grant_type: 'authorization_code', code: code2, redirect_uri: REDIRECT,
      code_verifier: v2, resource: RESOURCE, client_id: CLIENT_ID, client_secret: CLIENT_SECRET,
    });
    assert.equal(both.status, 200);
  } finally {
    await gw.close();
    await upstream.close();
  }
});

// --- 3. rejections -----------------------------------------------------------

test('3. rejections: client, redirect, PKCE, resource, scope, secrets, expiry, origin', async () => {
  const upstream = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    const { verifier, challenge } = pkce();

    const unknown = await getAuthorize(gw.url, authorizeParams(challenge, { client_id: 'other-client' }));
    assert.equal(unknown.status, 400);
    assert.equal(unknown.headers.location, undefined);

    const badRedirect = await getAuthorize(gw.url, authorizeParams(challenge, { redirect_uri: 'https://evil.example/cb' }));
    assert.equal(badRedirect.status, 400);
    assert.equal(badRedirect.headers.location, undefined);

    const noPkce = await getAuthorize(gw.url, authorizeParams(challenge, { code_challenge_method: undefined }));
    assert.equal(noPkce.status, 302);
    assert.equal(new URL(noPkce.headers.location).searchParams.get('error'), 'invalid_request');

    const plain = await getAuthorize(gw.url, authorizeParams(challenge, { code_challenge_method: 'plain' }));
    assert.equal(plain.status, 302);
    assert.equal(new URL(plain.headers.location).searchParams.get('error'), 'invalid_request');

    const badResource = await getAuthorize(gw.url, authorizeParams(challenge, { resource: 'https://example.org/other' }));
    assert.equal(badResource.status, 302);
    assert.equal(new URL(badResource.headers.location).searchParams.get('error'), 'invalid_target');

    const badScope = await getAuthorize(gw.url, authorizeParams(challenge, { scope: 'admin_write' }));
    assert.equal(badScope.status, 302);
    assert.equal(new URL(badScope.headers.location).searchParams.get('error'), 'invalid_scope');

    // Wrong verifier.
    const { code, verifier: goodVerifier, params } = await issueCode(gw.url);
    const wrongVerifier = crypto.randomBytes(32).toString('base64url');
    assert.notEqual(wrongVerifier, goodVerifier);
    const badVerifierRes = await tokenRequest(gw.url, {
      grant_type: 'authorization_code', code, redirect_uri: REDIRECT, code_verifier: wrongVerifier,
      resource: RESOURCE,
    });
    assert.equal(badVerifierRes.status, 400);
    assert.equal(json(badVerifierRes).error, 'invalid_grant');

    // Wrong resource at token endpoint.
    const badRes = await tokenRequest(gw.url, {
      grant_type: 'authorization_code', code, redirect_uri: REDIRECT, code_verifier: goodVerifier,
      resource: 'https://example.org/other',
    });
    assert.equal(badRes.status, 400);
    assert.equal(json(badRes).error, 'invalid_target');

    // Wrong secret and Basic/form mismatch.
    const wrongSecret = await tokenRequest(gw.url, { grant_type: 'refresh_token', refresh_token: 'x' }, { basic: false, headers: { authorization: basicHeader(CLIENT_ID, 'wrong-secret') } });
    assert.equal(wrongSecret.status, 401);
    assert.equal(json(wrongSecret).error, 'invalid_client');
    assert.match(wrongSecret.headers['www-authenticate'], /Basic/);
    const mismatch = await tokenRequest(gw.url, {
      grant_type: 'refresh_token', refresh_token: 'x', client_id: CLIENT_ID, client_secret: 'other-secret',
    });
    assert.equal(mismatch.status, 401);
    assert.equal(json(mismatch).error, 'invalid_client');

    // Foreign Origin on POST authorize.
    const { challenge: c2 } = pkce();
    const page = await getAuthorize(gw.url, authorizeParams(c2));
    const hidden = parseHidden(page.body);
    const foreign = await postAuthorize(gw.url, { ...hidden, password: PASSWORD }, { origin: 'https://evil.example' });
    assert.equal(foreign.status, 403);
    assert.equal(foreign.headers.location, undefined);

    // Foreign Origin on proxy.
    const tokens = await obtainTokens(gw.url);
    const before = upstream.requests.length;
    const badOrigin = await proxyCall(gw.url, tokens.access_token, { jsonrpc: '2.0', id: 1, method: 'tools/list' },
      { origin: 'https://evil.example' });
    assert.equal(badOrigin.status, 403);
    assert.equal(upstream.requests.length, before);

    // Expired code.
    const { code: expCode, verifier: expVerifier } = await issueCode(gw.url);
    gw.clock.value += 5 * 60 * 1000 + 1;
    const expiredCode = await tokenRequest(gw.url, {
      grant_type: 'authorization_code', code: expCode, redirect_uri: REDIRECT,
      code_verifier: expVerifier, resource: RESOURCE,
    });
    assert.equal(expiredCode.status, 400);
    assert.equal(json(expiredCode).error, 'invalid_grant');

    // Expired access token.
    const t1 = await obtainTokens(gw.url);
    gw.clock.value += 60 * 60 * 1000 + 1;
    const expAccess = await proxyCall(gw.url, t1.access_token, { jsonrpc: '2.0', id: 1, method: 'tools/list' });
    assert.equal(expAccess.status, 401);
    assert.match(expAccess.headers['www-authenticate'], /error="invalid_token"/);

    // Expired refresh token.
    const t2 = await obtainTokens(gw.url);
    gw.clock.value += 30 * 24 * 60 * 60 * 1000 + 1;
    const expRefresh = await tokenRequest(gw.url, { grant_type: 'refresh_token', refresh_token: t2.refresh_token });
    assert.equal(expRefresh.status, 400);
    assert.equal(json(expRefresh).error, 'invalid_grant');
  } finally {
    await gw.close();
    await upstream.close();
  }
});

// --- 4. replay and parallel refresh -----------------------------------------

test('4. code replay and refresh replay revoke the family; parallel refresh once', async () => {
  const upstream = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    // Code replay.
    const { code, verifier, params } = await issueCode(gw.url);
    const tok = await tokenRequest(gw.url, {
      grant_type: 'authorization_code', code, redirect_uri: params.redirect_uri,
      code_verifier: verifier, resource: params.resource,
    });
    assert.equal(tok.status, 200);
    const tokens = json(tok);
    const replay = await tokenRequest(gw.url, {
      grant_type: 'authorization_code', code, redirect_uri: params.redirect_uri,
      code_verifier: verifier, resource: params.resource,
    });
    assert.equal(replay.status, 400);
    assert.equal(json(replay).error, 'invalid_grant');
    const afterCodeReplay = await proxyCall(gw.url, tokens.access_token, { jsonrpc: '2.0', id: 1, method: 'tools/list' });
    assert.equal(afterCodeReplay.status, 401);
    const refreshAfterReplay = await tokenRequest(gw.url, { grant_type: 'refresh_token', refresh_token: tokens.refresh_token });
    assert.equal(refreshAfterReplay.status, 400);

    // Refresh replay.
    const t2 = await obtainTokens(gw.url);
    const r1 = await tokenRequest(gw.url, { grant_type: 'refresh_token', refresh_token: t2.refresh_token });
    assert.equal(r1.status, 200);
    const t2new = json(r1);
    const replayRefresh = await tokenRequest(gw.url, { grant_type: 'refresh_token', refresh_token: t2.refresh_token });
    assert.equal(replayRefresh.status, 400);
    assert.equal(json(replayRefresh).error, 'invalid_grant');
    const revokedAccess = await proxyCall(gw.url, t2new.access_token, { jsonrpc: '2.0', id: 1, method: 'tools/list' });
    assert.equal(revokedAccess.status, 401);
    const revokedRefresh = await tokenRequest(gw.url, { grant_type: 'refresh_token', refresh_token: t2new.refresh_token });
    assert.equal(revokedRefresh.status, 400);

    // Two parallel refreshes of one token: exactly one succeeds.
    const t3 = await obtainTokens(gw.url);
    const [p1, p2] = await Promise.all([
      tokenRequest(gw.url, { grant_type: 'refresh_token', refresh_token: t3.refresh_token }),
      tokenRequest(gw.url, { grant_type: 'refresh_token', refresh_token: t3.refresh_token }),
    ]);
    const statuses = [p1.status, p2.status].sort((a, b) => a - b);
    assert.deepEqual(statuses, [200, 400]);
  } finally {
    await gw.close();
    await upstream.close();
  }
});

// --- 5. password limiter -----------------------------------------------------

test('5. password limiter blocks the 6th attempt and ignores spoofed left XFF', async () => {
  const gw = await startGateway();
  try {
    const { challenge } = pkce();
    const page = await getAuthorize(gw.url, authorizeParams(challenge));
    const hidden = parseHidden(page.body);
    for (let i = 1; i <= 5; i += 1) {
      const res = await postAuthorize(gw.url, { ...hidden, password: `wrong-password-${i}` }, {
        'x-forwarded-for': `10.0.0.${i}, 203.0.113.7`,
      });
      assert.equal(res.status, 401);
    }
    const blocked = await postAuthorize(gw.url, { ...hidden, password: PASSWORD }, {
      'x-forwarded-for': `192.0.2.99, 203.0.113.7`,
    });
    assert.equal(blocked.status, 429);
    assert.ok(Number(blocked.headers['retry-after']) >= 1);
  } finally {
    await gw.close();
  }
});

test('5b. a success does not reset the global password failure counter', async () => {
  const gw = await startGateway();
  try {
    const { challenge } = pkce();
    const page = await getAuthorize(gw.url, authorizeParams(challenge));
    const hidden = parseHidden(page.body);
    for (let i = 1; i <= 19; i += 1) {
      const res = await postAuthorize(gw.url, { ...hidden, password: 'wrong-password' }, {
        'x-forwarded-for': `198.51.100.${i}`,
      });
      assert.equal(res.status, 401);
    }
    const success = await postAuthorize(gw.url, { ...hidden, password: PASSWORD }, {
      'x-forwarded-for': '198.51.100.200',
    });
    assert.equal(success.status, 302);
    const twentieth = await postAuthorize(gw.url, { ...hidden, password: 'wrong-password' }, {
      'x-forwarded-for': '198.51.100.201',
    });
    assert.equal(twentieth.status, 401);
    const globallyBlocked = await postAuthorize(gw.url, { ...hidden, password: PASSWORD }, {
      'x-forwarded-for': '198.51.100.202',
    });
    assert.equal(globallyBlocked.status, 429);
  } finally {
    await gw.close();
  }
});

test('1b. parallel password attempts: per-IP and global reservations hold', async () => {
  const gw = await startGateway();
  try {
    const { challenge } = pkce();
    const page = await getAuthorize(gw.url, authorizeParams(challenge));
    const hidden = parseHidden(page.body);

    // 40 parallel wrong passwords from one IP (right-most XFF).
    const oneIp = await Promise.all(Array.from({ length: 40 }, (_, i) =>
      postAuthorize(gw.url, { ...hidden, password: `wrong-${i}` }, { 'x-forwarded-for': '203.0.113.9' })));
    const oneIpStatuses = oneIp.map((r) => r.status);
    assert.equal(oneIpStatuses.filter((s) => s === 401).length, 5);
    assert.equal(oneIpStatuses.filter((s) => s === 429).length, 35);
    for (const r of oneIp.filter((x) => x.status === 429)) assert.ok(Number(r.headers['retry-after']) >= 1);
  } finally {
    await gw.close();
  }

  const gw2 = await startGateway();
  try {
    const { challenge } = pkce();
    const page = await getAuthorize(gw2.url, authorizeParams(challenge));
    const hidden = parseHidden(page.body);

    // 60 parallel wrong passwords from 60 distinct IPs: exactly the global 20 evaluate.
    const manyIps = await Promise.all(Array.from({ length: 60 }, (_, i) =>
      postAuthorize(gw2.url, { ...hidden, password: `wrong-${i}` }, { 'x-forwarded-for': `198.51.${100 + Math.floor(i / 10)}.${10 + (i % 10)}` })));
    const statuses = manyIps.map((r) => r.status);
    assert.equal(statuses.filter((s) => s === 401).length, 20);
    assert.equal(statuses.filter((s) => s === 429).length, 40);
  } finally {
    await gw2.close();
  }
});

test('1c. a correct password releases only its own reservation', async () => {
  const gw = await startGateway();
  try {
    const { challenge } = pkce();
    const page = await getAuthorize(gw.url, authorizeParams(challenge));
    const hidden = parseHidden(page.body);
    const headers = { 'x-forwarded-for': '203.0.113.50' };
    const mixed = await Promise.all([
      postAuthorize(gw.url, { ...hidden, password: PASSWORD }, headers),
      ...Array.from({ length: 4 }, (_, i) =>
        postAuthorize(gw.url, { ...hidden, password: `wrong-${i}` }, headers)),
    ]);
    const statuses = mixed.map((r) => r.status).sort((a, b) => a - b);
    assert.deepEqual(statuses, [302, 401, 401, 401, 401]);
    const fifth = await postAuthorize(gw.url, { ...hidden, password: 'wrong-again' }, headers);
    assert.equal(fifth.status, 401);
    const blocked = await postAuthorize(gw.url, { ...hidden, password: PASSWORD }, headers);
    assert.equal(blocked.status, 429);
  } finally {
    await gw.close();
  }
});

test('2a. scrypt queue is bounded to 2 running and 8 waiting', async () => {
  const slowScrypt = scryptText(PASSWORD, 16384);
  const gw = await startGateway({ OSCILLOAGENT_OWNER_PASSWORD_SCRYPT: slowScrypt });
  try {
    const { challenge } = pkce();
    const page = await getAuthorize(gw.url, authorizeParams(challenge));
    const hidden = parseHidden(page.body);
    const results = await Promise.all(Array.from({ length: 11 }, (_, i) =>
      postAuthorize(gw.url, { ...hidden, password: `wrong-${i}` }, { 'x-forwarded-for': `192.0.2.${10 + i}` })));
    const statuses = results.map((r) => r.status);
    assert.equal(statuses.filter((s) => s === 401).length, 10);
    const busy = results.filter((r) => r.status === 429);
    assert.equal(busy.length, 1);
    assert.ok(Number(busy[0].headers['retry-after']) >= 1);

    // The queue-full attempt released its limiter reservation: only 10 failures count.
    for (let i = 0; i < 9; i += 1) {
      const r = await postAuthorize(gw.url, { ...hidden, password: `wrong-seq-${i}` }, { 'x-forwarded-for': `192.0.2.${30 + i}` });
      assert.equal(r.status, 401);
    }
    const twentieth = await postAuthorize(gw.url, { ...hidden, password: 'wrong-20' }, { 'x-forwarded-for': '192.0.2.50' });
    assert.equal(twentieth.status, 401);
    const globallyBlocked = await postAuthorize(gw.url, { ...hidden, password: 'wrong-21' }, { 'x-forwarded-for': '192.0.2.51' });
    assert.equal(globallyBlocked.status, 429);
  } finally {
    await gw.close();
  }
});

test('2b. five parallel password attempts from one IP still evaluate', async () => {
  const slowScrypt = scryptText(PASSWORD, 16384);
  const gw = await startGateway({ OSCILLOAGENT_OWNER_PASSWORD_SCRYPT: slowScrypt });
  try {
    const { challenge } = pkce();
    const page = await getAuthorize(gw.url, authorizeParams(challenge));
    const hidden = parseHidden(page.body);
    const results = await Promise.all(Array.from({ length: 5 }, (_, i) =>
      postAuthorize(gw.url, { ...hidden, password: `wrong-${i}` }, { 'x-forwarded-for': '203.0.113.77' })));
    assert.deepEqual(results.map((r) => r.status), [401, 401, 401, 401, 401]);
  } finally {
    await gw.close();
  }
});

// --- 6. proxy auth before upstream ------------------------------------------

test('6. no token, wrong token and expired token give 401 with zero upstream requests', async () => {
  const upstream = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    const body = { jsonrpc: '2.0', id: 1, method: 'tools/list' };
    const noToken = await proxyCall(gw.url, null, body);
    assert.equal(noToken.status, 401);
    assert.match(noToken.headers['www-authenticate'], /resource_metadata="https:\/\/example\.org\/\.well-known\/oauth-protected-resource\/oscilloagent-mcp"/);
    assert.match(noToken.headers['www-authenticate'], /scope="scopelab_read"/);
    assert.doesNotMatch(noToken.headers['www-authenticate'], /invalid_token/);

    const wrong = await proxyCall(gw.url, 'not-a-real-token', body);
    assert.equal(wrong.status, 401);
    assert.match(wrong.headers['www-authenticate'], /error="invalid_token"/);

    const tokens = await obtainTokens(gw.url);
    gw.clock.value += 60 * 60 * 1000 + 1;
    const expired = await proxyCall(gw.url, tokens.access_token, body);
    assert.equal(expired.status, 401);
    assert.match(expired.headers['www-authenticate'], /error="invalid_token"/);
    assert.equal(upstream.requests.length, 0);
  } finally {
    await gw.close();
    await upstream.close();
  }
});

test('4b. GET and DELETE on MCP path check origin and token before 405', async () => {
  const upstream = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    for (const method of ['GET', 'DELETE']) {
      const noToken = await httpRequest(gw.url, { method, path: '/oscilloagent-mcp' });
      assert.equal(noToken.status, 401);
      assert.match(noToken.headers['www-authenticate'], /resource_metadata=/);
      assert.doesNotMatch(noToken.headers['www-authenticate'], /invalid_token/);

      const wrongToken = await httpRequest(gw.url, {
        method, path: '/oscilloagent-mcp', headers: { authorization: 'Bearer not-a-real-token' },
      });
      assert.equal(wrongToken.status, 401);
      assert.match(wrongToken.headers['www-authenticate'], /error="invalid_token"/);
    }
    const tokens = await obtainTokens(gw.url);
    const foreign = await httpRequest(gw.url, {
      method: 'GET', path: '/oscilloagent-mcp',
      headers: { authorization: `Bearer ${tokens.access_token}`, origin: 'https://evil.example' },
    });
    assert.equal(foreign.status, 403);
    for (const method of ['GET', 'DELETE']) {
      const allowed = await httpRequest(gw.url, {
        method, path: '/oscilloagent-mcp', headers: { authorization: `Bearer ${tokens.access_token}` },
      });
      assert.equal(allowed.status, 405);
      assert.equal(allowed.headers.allow, 'POST');
    }
    assert.equal(upstream.requests.length, 0);
  } finally {
    await gw.close();
    await upstream.close();
  }
});

test('5c. unauthenticated proxy requests do not write to the database', async () => {
  const upstream = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    const t = gw.clock.value;
    const expired = t - 1000;
    const insertCode = gw.gateway.db.prepare(`INSERT INTO oauth_codes
      (code_hash, client_id, redirect_uri, code_challenge, scope, resource, family_id, created_at, expires_at, consumed_at)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)`);
    insertCode.run('expired-code-hash', CLIENT_ID, REDIRECT, 'x'.repeat(43), 'scopelab_read', RESOURCE, 'fam', expired - 1000, expired);
    gw.gateway.db.prepare(`INSERT INTO oauth_access_tokens
      (token_hash, family_id, client_id, scope, resource, created_at, expires_at, revoked_at)
      VALUES (?, ?, ?, ?, ?, ?, ?, NULL)`).run('expired-access-hash', 'fam', CLIENT_ID, 'scopelab_read', RESOURCE, expired - 1000, expired);
    gw.gateway.db.prepare(`INSERT INTO oauth_refresh_tokens
      (token_hash, family_id, client_id, scope, resource, created_at, expires_at, consumed_at, revoked_at)
      VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)`).run('expired-refresh-hash', 'fam', CLIENT_ID, 'scopelab_read', RESOURCE, expired - 1000, expired);
    const countExpired = () => gw.gateway.db.prepare(`SELECT
      (SELECT COUNT(*) FROM oauth_codes WHERE code_hash='expired-code-hash') +
      (SELECT COUNT(*) FROM oauth_access_tokens WHERE token_hash='expired-access-hash') +
      (SELECT COUNT(*) FROM oauth_refresh_tokens WHERE token_hash='expired-refresh-hash') AS n`).get().n;
    assert.equal(countExpired(), 3);

    const unauth = await proxyCall(gw.url, null, { jsonrpc: '2.0', id: 1, method: 'tools/list' });
    assert.equal(unauth.status, 401);
    const wrong = await proxyCall(gw.url, 'not-a-real-token', { jsonrpc: '2.0', id: 1, method: 'tools/list' });
    assert.equal(wrong.status, 401);
    assert.equal(countExpired(), 3, 'unauthenticated requests must not run cleanupDb');

    // Issuing a code cleans up expired rows.
    await issueCode(gw.url);
    assert.equal(countExpired(), 0);
  } finally {
    await gw.close();
    await upstream.close();
  }
});

test('5d. unauthenticated IP bucket does not block a valid token', async () => {
  const upstream = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    const tokens = await obtainTokens(gw.url);
    const body = { jsonrpc: '2.0', id: 1, method: 'tools/list' };
    for (let i = 0; i < 120; i += 1) {
      const res = await proxyCall(gw.url, null, body, { 'x-forwarded-for': '203.0.113.88' });
      assert.equal(res.status, 401);
    }
    const blocked = await proxyCall(gw.url, 'short', body, { 'x-forwarded-for': '203.0.113.88' });
    assert.equal(blocked.status, 429);
    assert.ok(Number(blocked.headers['retry-after']) >= 1);

    const valid = await proxyCall(gw.url, tokens.access_token, body, { 'x-forwarded-for': '203.0.113.88' });
    assert.equal(valid.status, 200);
    assert.equal(upstream.requests.length, 1);
  } finally {
    await gw.close();
    await upstream.close();
  }
});

// --- 7. proxy forwarding, headers and streaming -----------------------------

test('7. proxy filters headers, preserves body and streams incrementally', async () => {
  const upstream = await makeUpstream((req, res, body, requests) => {
    const headers = {
      'content-type': 'application/json',
      'mcp-session-id': 'sess-abc',
      'mcp-custom': 'yes',
      'allow': 'POST',
      'x-secret-response': 'must-not-pass',
    };
    if (requests.length === 1) headers['cache-control'] = 'no-cache';
    res.writeHead(200, headers);
    res.end('{"ok":true}');
  });
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    const tokens = await obtainTokens(gw.url);
    const rawBody = '{"jsonrpc":"2.0","id":7,"method":"tools/list","params":{"x":"  spaces & ü"}}';
    const res = await proxyCall(gw.url, tokens.access_token, rawBody, {
      cookie: 'session=secret',
      origin: 'https://chatgpt.com',
      'x-forwarded-for': '1.2.3.4',
      'x-forwarded-host': 'evil.example',
      'x-other': 'drop-me',
      'content-type': 'application/json; charset=utf-8',
      accept: 'application/json',
      'mcp-session-id': 'client-sess',
      'mcp-protocol-version': '2025-06-18',
      'last-event-id': '42',
    });
    assert.equal(res.status, 200);
    assert.equal(res.body, '{"ok":true}');
    assert.equal(res.headers['content-type'], 'application/json');
    assert.equal(res.headers['mcp-session-id'], 'sess-abc');
    assert.equal(res.headers['mcp-custom'], 'yes');
    assert.equal(res.headers['cache-control'], 'no-cache');
    assert.equal(res.headers['allow'], 'POST');
    assert.equal(res.headers['x-secret-response'], undefined);

    const received = upstream.requests[0];
    assert.equal(received.headers.authorization, undefined);
    assert.equal(received.headers.cookie, undefined);
    assert.equal(received.headers.origin, undefined);
    assert.equal(received.headers['x-forwarded-for'], undefined);
    assert.equal(received.headers['x-forwarded-host'], undefined);
    assert.equal(received.headers['x-other'], undefined);
    assert.equal(received.headers['content-type'], 'application/json; charset=utf-8');
    assert.equal(received.headers.accept, 'application/json');
    assert.equal(received.headers['mcp-session-id'], 'client-sess');
    assert.equal(received.headers['mcp-protocol-version'], '2025-06-18');
    assert.equal(received.headers['last-event-id'], '42');
    assert.equal(received.headers.host, upstream.host);
    assert.ok(received.body.equals(Buffer.from(rawBody, 'utf8')));

    // Default Cache-Control: no-store when upstream omits it.
    const res2 = await proxyCall(gw.url, tokens.access_token, { jsonrpc: '2.0', id: 8, method: 'tools/list' });
    assert.equal(res2.headers['cache-control'], 'no-store');
  } finally {
    await gw.close();
    await upstream.close();
  }

  // Incremental chunked text/event-stream.
  const sseUpstream = await makeUpstream((req, res) => {
    res.writeHead(200, { 'content-type': 'text/event-stream' });
    res.write('data: one\n\n');
    setTimeout(() => { res.write('data: two\n\n'); res.end(); }, 200);
  });
  const sseGw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${sseUpstream.url}/mcp` });
  try {
    const tokens = await obtainTokens(sseGw.url);
    const events = await new Promise((resolve, reject) => {
      const u = new URL(sseGw.url);
      const req = http.request({
        hostname: u.hostname, port: u.port, path: '/oscilloagent-mcp', method: 'POST',
        headers: { 'content-type': 'application/json', authorization: `Bearer ${tokens.access_token}` },
      }, (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push({ at: Date.now(), text: c.toString('utf8') }));
        res.on('end', () => resolve(chunks));
        res.on('error', reject);
      });
      req.on('error', reject);
      req.end(JSON.stringify({ jsonrpc: '2.0', id: 9, method: 'tools/list' }));
    });
    assert.ok(events.length >= 2, 'expected at least two chunks');
    const first = events.find((e) => e.text.includes('one'));
    const second = events.find((e) => e.text.includes('two'));
    assert.ok(first && second);
    assert.ok(second.at - first.at >= 100, 'second chunk should arrive after the delay');
    assert.match(events.map((e) => e.text).join(''), /data: one\n\ndata: two\n\n/);
  } finally {
    await sseGw.close();
    await sseUpstream.close();
  }
});

test('3b. upstream uses a fresh connection for every proxy request', async () => {
  const upstream = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    const tokens = await obtainTokens(gw.url);
    for (let i = 0; i < 5; i += 1) {
      const res = await proxyCall(gw.url, tokens.access_token, { jsonrpc: '2.0', id: i, method: 'tools/list' });
      assert.equal(res.status, 200);
    }
    assert.equal(upstream.requests.length, 5);
    assert.equal(upstream.connections, 5);
    for (const r of upstream.requests) assert.equal(r.headers.connection, 'close');
  } finally {
    await gw.close();
    await upstream.close();
  }
});

// --- 8. upstream failures ----------------------------------------------------

test('8a. connection refused -> LAPTOP_OFFLINE (tools/call and tools/list)', async () => {
  const probe = http.createServer();
  const probeUrl = await listen(probe);
  const port = new URL(probeUrl).port;
  await closeServer(probe);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `http://127.0.0.1:${port}/mcp` });
  try {
    const tokens = await obtainTokens(gw.url);
    const call = await proxyCall(gw.url, tokens.access_token,
      { jsonrpc: '2.0', id: 11, method: 'tools/call', params: { name: 'scope_info' } });
    assert.equal(call.status, 200);
    const callJson = json(call);
    assert.equal(callJson.id, 11);
    assert.equal(callJson.result.resultType, 'complete');
    assert.equal(callJson.result.isError, true);
    const payload = JSON.parse(callJson.result.content[0].text);
    assert.equal(payload.code, 'LAPTOP_OFFLINE');
    assert.match(payload.message, /no measurement was obtained/i);
    assert.ok(payload.hint);

    const list = await proxyCall(gw.url, tokens.access_token,
      { jsonrpc: '2.0', id: 12, method: 'tools/list' });
    assert.equal(list.status, 503);
    const listJson = json(list);
    assert.equal(listJson.id, 12);
    assert.equal(listJson.error.code, -32000);
    assert.equal(listJson.error.data.code, 'LAPTOP_OFFLINE');

    const noId = await proxyCall(gw.url, tokens.access_token,
      { jsonrpc: '2.0', method: 'tools/list' });
    assert.equal(noId.status, 503);
    const noIdJson = json(noId);
    assert.equal(noIdJson.id, null);
    assert.equal(noIdJson.error.data.code, 'LAPTOP_OFFLINE');
  } finally {
    await gw.close();
  }
});

test('8b. accepted then closed -> SCOPE_SERVER_DOWN, exactly one attempt per request', async () => {
  let connections = 0;
  const server = http.createServer();
  server.on('connection', (socket) => { connections += 1; socket.destroy(); });
  const url = await listen(server);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${url}/mcp` });
  try {
    const tokens = await obtainTokens(gw.url);
    const call = await proxyCall(gw.url, tokens.access_token,
      { jsonrpc: '2.0', id: 21, method: 'tools/call', params: { name: 'scope_info' } });
    assert.equal(call.status, 200);
    const payload = JSON.parse(json(call).result.content[0].text);
    assert.equal(payload.code, 'SCOPE_SERVER_DOWN');
    assert.equal(connections, 1);

    const list = await proxyCall(gw.url, tokens.access_token,
      { jsonrpc: '2.0', id: 22, method: 'tools/list' });
    assert.equal(list.status, 503);
    assert.equal(json(list).error.data.code, 'SCOPE_SERVER_DOWN');
    assert.equal(connections, 2);
  } finally {
    await gw.close();
    await closeServer(server);
  }
});

test('8c. no headers within timeout -> UPSTREAM_TIMEOUT, exactly one attempt per request', async () => {
  const upstream = await makeUpstream(() => {});
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` }, { upstreamTimeoutMs: 200 });
  try {
    const tokens = await obtainTokens(gw.url);
    const call = await proxyCall(gw.url, tokens.access_token,
      { jsonrpc: '2.0', id: 31, method: 'tools/call', params: { name: 'scope_info' } });
    assert.equal(call.status, 200);
    assert.equal(JSON.parse(json(call).result.content[0].text).code, 'UPSTREAM_TIMEOUT');
    assert.equal(upstream.requests.length, 1);

    const list = await proxyCall(gw.url, tokens.access_token,
      { jsonrpc: '2.0', id: 32, method: 'tools/list' });
    assert.equal(list.status, 503);
    assert.equal(json(list).error.data.code, 'UPSTREAM_TIMEOUT');
    assert.equal(upstream.requests.length, 2);
  } finally {
    await gw.close();
    await upstream.close();
  }
});

test('8d. cut body is not reported as success and upstream is not retried', async () => {
  const upstream = await makeUpstream((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.write('{"jsonrpc":"2.0","id":1,"result":');
    setTimeout(() => res.socket.destroy(), 30);
  });
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    const tokens = await obtainTokens(gw.url);
    const outcome = await new Promise((resolve) => {
      const u = new URL(gw.url);
      let body = '';
      let finished = false;
      let timedOut = false;
      const timer = setTimeout(() => { timedOut = true; resolve({ body, finished, aborted: false, timedOut }); }, 3000);
      const done = (aborted) => { clearTimeout(timer); resolve({ body, finished, aborted, timedOut }); };
      const req = http.request({
        hostname: u.hostname, port: u.port, path: '/oscilloagent-mcp', method: 'POST',
        headers: { 'content-type': 'application/json', authorization: `Bearer ${tokens.access_token}` },
      }, (res) => {
        res.on('data', (c) => { body += c.toString('utf8'); });
        res.on('end', () => { finished = true; done(false); });
        res.on('aborted', () => done(true));
        res.on('error', () => done(true));
        res.on('close', () => { if (!finished) done(true); });
      });
      req.on('error', () => done(true));
      req.end(JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'scope_info' } }));
    });
    assert.equal(outcome.timedOut, false);
    assert.equal(outcome.finished, false);
    assert.equal(outcome.aborted, true);
    assert.throws(() => JSON.parse(outcome.body));
    assert.equal(upstream.requests.length, 1);
  } finally {
    await gw.close();
    await upstream.close();
  }
});

test('8e. after a successful call, stopping upstream returns an error not the earlier answer', async () => {
  const upstream = await makeUpstream((req, res, body) => {
    let id = null;
    try { id = JSON.parse(body.toString('utf8')).id; } catch {}
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ jsonrpc: '2.0', id, result: { marker: 'FIRST_ANSWER' } }));
  });
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    const tokens = await obtainTokens(gw.url);
    const first = await proxyCall(gw.url, tokens.access_token,
      { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'scope_info' } });
    assert.equal(first.status, 200);
    assert.match(first.body, /FIRST_ANSWER/);
    await upstream.close();
    const second = await proxyCall(gw.url, tokens.access_token,
      { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'scope_info' } });
    assert.equal(second.status, 200);
    assert.doesNotMatch(second.body, /FIRST_ANSWER/);
    assert.equal(JSON.parse(json(second).result.content[0].text).code, 'LAPTOP_OFFLINE');
  } finally {
    await gw.close();
  }
});

// --- 9. no secrets in logs or database --------------------------------------

test('9. logs and database contain no passwords, client secret, codes or tokens', async () => {
  const upstream = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  try {
    const { code, verifier, params } = await issueCode(gw.url);
    const tok = await tokenRequest(gw.url, {
      grant_type: 'authorization_code', code, redirect_uri: params.redirect_uri,
      code_verifier: verifier, resource: params.resource,
    });
    const tokens = json(tok);
    await proxyCall(gw.url, tokens.access_token,
      { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'scope_info' } });
    const refreshed = await tokenRequest(gw.url, { grant_type: 'refresh_token', refresh_token: tokens.refresh_token });
    const newTokens = json(refreshed);
    await proxyCall(gw.url, newTokens.access_token,
      { jsonrpc: '2.0', id: 2, method: 'tools/list' });

    await new Promise((resolve) => setTimeout(resolve, 20));
    const secrets = [
      PASSWORD, CLIENT_SECRET, code, tokens.access_token, tokens.refresh_token,
      newTokens.access_token, newTokens.refresh_token, CLIENT_SECRET_SHA256, PASSWORD_SCRYPT,
    ];
    const logText = gw.logs.join('\n');
    assert.equal(gw.logs.length, 6);
    for (const secret of secrets) {
      assert.equal(logText.includes(secret), false, `log leaked a secret`);
    }
    assert.ok(gw.logs.some((line) => line.includes('route=proxy') && line.includes('method=tools/call') && line.includes('tool=scope_info')));
    assert.ok(gw.logs.every((line) => line.includes(' route=') && line.includes(' status=') &&
      line.includes(' duration_ms=') && line.includes(' outcome=')));

    const dbFiles = [gw.config.db, `${gw.config.db}-wal`, `${gw.config.db}-shm`].filter((p) => fs.existsSync(p));
    assert.ok(dbFiles.length >= 1);
    const dbText = dbFiles.map((p) => fs.readFileSync(p).toString('latin1')).join('\n');
    for (const secret of secrets) {
      assert.equal(dbText.includes(secret), false, `database leaked a secret`);
    }
  } finally {
    await gw.close();
    await upstream.close();
  }
});

// --- 10. configuration and admin commands -----------------------------------

test('10. non-loopback host/upstream and malformed config fail without printing values', async () => {
  const cases = [
    { OSCILLOAGENT_HOST: '0.0.0.0' },
    { OSCILLOAGENT_HOST: '192.168.1.10' },
    { OSCILLOAGENT_UPSTREAM: 'http://192.168.1.10:3121/mcp' },
    { OSCILLOAGENT_UPSTREAM: 'https://127.0.0.1:3121/mcp' },
    { OSCILLOAGENT_ISSUER: 'http://example.org/oscilloagent-oauth' },
    { OSCILLOAGENT_RESOURCE: 'ftp://example.org/oscilloagent-mcp' },
    { OSCILLOAGENT_REDIRECT_URIS: 'http://chatgpt.com/connector_platform_oauth_redirect' },
    { OSCILLOAGENT_REDIRECT_URIS: 'https://chatgpt.com/ok,not-a-url' },
    { OSCILLOAGENT_CLIENT_ID: 'bad client id' },
    { OSCILLOAGENT_CLIENT_SECRET_SHA256: 'visible-secret-value-not-hex' },
    { OSCILLOAGENT_OWNER_PASSWORD_SCRYPT: 'visible-bogus-scrypt-value' },
    { OSCILLOAGENT_OWNER_PASSWORD_SCRYPT: undefined },
  ];
  for (const overrides of cases) {
    const env = baseEnv(overrides);
    if ('OSCILLOAGENT_OWNER_PASSWORD_SCRYPT' in overrides && overrides.OSCILLOAGENT_OWNER_PASSWORD_SCRYPT === undefined) {
      delete env.OSCILLOAGENT_OWNER_PASSWORD_SCRYPT;
    }
    let error;
    try { loadConfig(env); } catch (e) { error = e; }
    assert.ok(error, `expected failure for ${Object.keys(overrides)[0]}`);
    const name = Object.keys(overrides)[0];
    assert.equal(error.variable, name);
    assert.equal(error.message, name);
  }

  // CLI check-config failure prints only the variable name.
  const badEnv = { ...baseEnv({ OSCILLOAGENT_HOST: '0.0.0.0' }), PATH: process.env.PATH };
  for (const env of [badEnv, { ...baseEnv({ OSCILLOAGENT_OWNER_PASSWORD_SCRYPT: 'visible-bogus-value' }), PATH: process.env.PATH }]) {
    const run = spawnSync(process.execPath, [GATEWAY, 'check-config'], { env, encoding: 'utf8' });
    assert.notEqual(run.status, 0);
    const output = `${run.stdout}${run.stderr}`;
    assert.match(output, /OSCILLOAGENT_/);
    for (const forbidden of ['0.0.0.0', 'visible-bogus-value', CLIENT_SECRET, PASSWORD, PASSWORD_SCRYPT, CLIENT_SECRET_SHA256]) {
      assert.equal(output.includes(forbidden), false);
    }
  }

  // Valid check-config prints non-secret values and public paths, not secrets.
  const goodEnv = { ...baseEnv(), PATH: process.env.PATH };
  const checked = spawnSync(process.execPath, [GATEWAY, 'check-config'], { env: goodEnv, encoding: 'utf8' });
  assert.equal(checked.status, 0, checked.stderr);
  assert.match(checked.stdout, /host=127\.0\.0\.1/);
  assert.match(checked.stdout, /port=3120/);
  assert.match(checked.stdout, /public_path=\/\.well-known\/oauth-authorization-server\/oscilloagent-oauth/);
  assert.match(checked.stdout, /public_path=\/oscilloagent-oauth\/\.well-known\/oauth-authorization-server/);
  assert.match(checked.stdout, /public_path=\/\.well-known\/oauth-protected-resource\/oscilloagent-mcp/);
  assert.match(checked.stdout, /public_path=\/oscilloagent-oauth\/authorize/);
  assert.match(checked.stdout, /public_path=\/oscilloagent-oauth\/token/);
  assert.match(checked.stdout, /public_path=\/oscilloagent-mcp/);
  assert.match(checked.stdout, /public_path=\/healthz/);
  for (const secret of [CLIENT_SECRET, PASSWORD, PASSWORD_SCRYPT, CLIENT_SECRET_SHA256]) {
    assert.equal(checked.stdout.includes(secret), false);
  }

  // init-secrets refuses a non-TTY stdin.
  const init = spawnSync(process.execPath, [GATEWAY, 'init-secrets'], { input: 'x\n', encoding: 'utf8' });
  assert.notEqual(init.status, 0);
  assert.match(init.stderr, /TTY/);

  // revoke-all works without secrets in the environment and prints counts.
  const upstream = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${upstream.url}/mcp` });
  const dbPath = gw.config.db;
  try {
    await obtainTokens(gw.url);
  } finally {
    await gw.close();
    await upstream.close();
  }
  const revokeEnv = { OSCILLOAGENT_DB: dbPath, PATH: process.env.PATH };
  const rev = spawnSync(process.execPath, [GATEWAY, 'revoke-all'], { env: revokeEnv, encoding: 'utf8' });
  assert.equal(rev.status, 0, rev.stderr);
  assert.match(rev.stdout, /codes=1 access_tokens=1 refresh_tokens=1/);
  const rev2 = spawnSync(process.execPath, [GATEWAY, 'revoke-all'], { env: revokeEnv, encoding: 'utf8' });
  assert.equal(rev2.status, 0, rev2.stderr);
  assert.match(rev2.stdout, /codes=0 access_tokens=0 refresh_tokens=0/);
});

// --- 11. control mode: config, metadata, default behaviour -----------------

async function issueControlCode(base, { tick = false, overrides = {} } = {}) {
  const { verifier, challenge } = pkce();
  const scope = overrides.scope ?? 'scopelab_read scopelab_control';
  const params = authorizeParams(challenge, { scope, ...overrides });
  const page = await getAuthorize(base, params);
  assert.equal(page.status, 200);
  const hidden = parseHidden(page.body);
  const fields = { ...hidden, password: PASSWORD };
  if (tick) fields.control = '1';
  const posted = await postAuthorize(base, fields);
  assert.equal(posted.status, 302);
  const location = new URL(posted.headers.location);
  const code = location.searchParams.get('code');
  assert.ok(code);
  return { code, verifier, params, page, hidden };
}

async function exchangeCode(base, { code, verifier, params }) {
  const tok = await tokenRequest(base, {
    grant_type: 'authorization_code', code,
    redirect_uri: params.redirect_uri, code_verifier: verifier, resource: params.resource,
  });
  assert.equal(tok.status, 200);
  return json(tok);
}

test('11. control scope disabled by default; config validation and metadata', async () => {
  const invalid = [
    { OSCILLOAGENT_CONTROL_UPSTREAM: 'not-a-url' },
    { OSCILLOAGENT_CONTROL_UPSTREAM: 'https://127.0.0.1:3122/mcp' },
    { OSCILLOAGENT_CONTROL_UPSTREAM: 'http://192.168.1.10:3122/mcp' },
    { OSCILLOAGENT_CONTROL_UPSTREAM: 'http://u:p@127.0.0.1:3122/mcp' },
    { OSCILLOAGENT_CONTROL_UPSTREAM: 'http://127.0.0.1:3122/mcp?x=1' },
    { OSCILLOAGENT_CONTROL_UPSTREAM: 'http://127.0.0.1:3122/mcp#x' },
    { OSCILLOAGENT_CONTROL_UPSTREAM: 'http://127.0.0.1:3121/mcp' },
    { OSCILLOAGENT_UPSTREAM: 'http://127.0.0.1:3999/a', OSCILLOAGENT_CONTROL_UPSTREAM: 'http://127.0.0.1:3999/a' },
  ];
  for (const overrides of invalid) {
    const env = baseEnv(overrides);
    let error;
    try { loadConfig(env); } catch (e) { error = e; }
    assert.ok(error, `expected failure for ${JSON.stringify(overrides)}`);
    assert.equal(error.variable, 'OSCILLOAGENT_CONTROL_UPSTREAM');
  }
  const badEnv = { ...baseEnv({ OSCILLOAGENT_CONTROL_UPSTREAM: 'http://192.168.1.10:3122/mcp' }), PATH: process.env.PATH };
  const badRun = spawnSync(process.execPath, [GATEWAY, 'check-config'], { env: badEnv, encoding: 'utf8' });
  assert.notEqual(badRun.status, 0);
  const badOut = `${badRun.stdout}${badRun.stderr}`;
  assert.match(badOut, /OSCILLOAGENT_CONTROL_UPSTREAM/);
  assert.equal(badOut.includes('192.168.1.10'), false);

  const gw = await startGateway();
  try {
    const meta = json(await httpRequest(gw.url, { path: '/.well-known/oauth-protected-resource/oscilloagent-mcp' }));
    assert.deepEqual(meta.scopes_supported, ['scopelab_read']);
    const authMeta = json(await httpRequest(gw.url, { path: '/.well-known/oauth-authorization-server/oscilloagent-oauth' }));
    assert.deepEqual(authMeta.scopes_supported, ['scopelab_read', 'offline_access']);
    const { challenge } = pkce();
    for (const scope of ['scopelab_control', 'scopelab_read scopelab_control']) {
      const res = await getAuthorize(gw.url, authorizeParams(challenge, { scope }));
      assert.equal(res.status, 302);
      assert.equal(new URL(res.headers.location).searchParams.get('error'), 'invalid_scope');
    }
    const pageUnset = await getAuthorize(gw.url, authorizeParams(challenge));
    assert.equal(pageUnset.status, 200);
    assert.doesNotMatch(pageUnset.body, /name="control"/);

    const gwControl = await startGateway({ OSCILLOAGENT_CONTROL_UPSTREAM: 'http://127.0.0.1:3999/mcp' });
    try {
      const metaC = json(await httpRequest(gwControl.url, { path: '/.well-known/oauth-protected-resource/oscilloagent-mcp' }));
      assert.deepEqual(metaC.scopes_supported, ['scopelab_read', 'scopelab_control']);
      const authMetaC = json(await httpRequest(gwControl.url, { path: '/.well-known/oauth-authorization-server/oscilloagent-oauth' }));
      assert.deepEqual(authMetaC.scopes_supported, ['scopelab_read', 'scopelab_control', 'offline_access']);
      const pageRead = await getAuthorize(gwControl.url, authorizeParams(challenge));
      assert.equal(pageRead.body, pageUnset.body);
    } finally {
      await gwControl.close();
    }
  } finally {
    await gw.close();
  }

  const checked = spawnSync(process.execPath, [GATEWAY, 'check-config'], {
    env: { ...baseEnv({ OSCILLOAGENT_CONTROL_UPSTREAM: 'http://127.0.0.1:3122/mcp' }), PATH: process.env.PATH },
    encoding: 'utf8',
  });
  assert.equal(checked.status, 0, checked.stderr);
  assert.match(checked.stdout, /control_upstream=http:\/\/127\.0\.0\.1:3122\/mcp/);
});

test('12. control consent checkbox is default off and explains the permission', async () => {
  const gw = await startGateway({ OSCILLOAGENT_CONTROL_UPSTREAM: 'http://127.0.0.1:3999/mcp' });
  try {
    const { challenge } = pkce();
    const page = await getAuthorize(gw.url, authorizeParams(challenge, { scope: 'scopelab_control' }));
    assert.equal(page.status, 200);
    const hidden = parseHidden(page.body);
    assert.equal(hidden.scope, 'scopelab_read scopelab_control');
    assert.match(page.body, /<input type="checkbox" name="control" value="1">/);
    assert.doesNotMatch(page.body, /name="control" value="1" checked/);
    assert.match(page.body, /change oscilloscope settings/);
    assert.match(page.body, /start captures/);
    assert.match(page.body, /cannot change firmware or device memory/);
    assert.match(page.body, /read and control access/);

    const bad = await postAuthorize(gw.url, { ...hidden, password: 'wrong-password', control: '1' });
    assert.equal(bad.status, 401);
    assert.match(bad.body, /name="control" value="1" checked/);
    assert.equal(parseHidden(bad.body).scope, 'scopelab_read scopelab_control');

    const readOnly = await getAuthorize(gw.url, authorizeParams(challenge, { scope: 'scopelab_read' }));
    assert.equal(readOnly.status, 200);
    assert.doesNotMatch(readOnly.body, /name="control"/);
    assert.match(readOnly.body, /read-only access to the oscilloscope/);
  } finally {
    await gw.close();
  }
});

// --- 13. control scope grant, routing and isolation ------------------------

test('13. control scope only with request and ticked box; routing by stored scope', async () => {
  const read = await makeUpstream(defaultUpstreamHandler);
  const control = await makeUpstream((req, res, body) => {
    let id = null;
    try { id = JSON.parse(body.toString('utf8')).id ?? null; } catch {}
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ jsonrpc: '2.0', id, result: { marker: 'CONTROL_UPSTREAM_OK' } }));
  });
  const gw = await startGateway({
    OSCILLOAGENT_UPSTREAM: `${read.url}/mcp`,
    OSCILLOAGENT_CONTROL_UPSTREAM: `${control.url}/mcp`,
  });
  try {
    const readTokens = await obtainTokens(gw.url);
    assert.equal(readTokens.scope, 'scopelab_read');
    const r1 = await proxyCall(gw.url, readTokens.access_token, { jsonrpc: '2.0', id: 1, method: 'tools/list' });
    assert.equal(r1.status, 200);
    assert.equal(read.requests.length, 1);
    assert.equal(control.requests.length, 0);

    const unticked = await issueControlCode(gw.url, { tick: false });
    assert.equal(unticked.hidden.scope, 'scopelab_read scopelab_control');
    const untickedTokens = await exchangeCode(gw.url, unticked);
    assert.equal(untickedTokens.scope, 'scopelab_read');
    const r2 = await proxyCall(gw.url, untickedTokens.access_token, { jsonrpc: '2.0', id: 2, method: 'tools/list' });
    assert.equal(r2.status, 200);
    assert.equal(json(r2).result.marker, 'UPSTREAM_OK');
    assert.equal(read.requests.length, 2);
    assert.equal(control.requests.length, 0);

    const ticked = await issueControlCode(gw.url, { tick: true });
    const controlTokens = await exchangeCode(gw.url, ticked);
    assert.equal(controlTokens.scope, 'scopelab_read scopelab_control');
    const r3 = await proxyCall(gw.url, controlTokens.access_token, { jsonrpc: '2.0', id: 3, method: 'tools/list' });
    assert.equal(r3.status, 200);
    assert.equal(json(r3).result.marker, 'CONTROL_UPSTREAM_OK');
    assert.equal(read.requests.length, 2);
    assert.equal(control.requests.length, 1);

    const onlyControl = await issueControlCode(gw.url, {
      tick: true, overrides: { scope: 'scopelab_control offline_access' },
    });
    const onlyControlTokens = await exchangeCode(gw.url, onlyControl);
    assert.equal(onlyControlTokens.scope, 'scopelab_read scopelab_control offline_access');
  } finally {
    await gw.close();
    await read.close();
    await control.close();
  }
});

test('14. read tokens and refreshes never reach control; old tokens stay read-only', async () => {
  const read = await makeUpstream(defaultUpstreamHandler);
  const control = await makeUpstream(defaultUpstreamHandler);
  let gw = await startGateway({ OSCILLOAGENT_UPSTREAM: `${read.url}/mcp` });
  const dbPath = gw.config.db;
  try {
    const old = await obtainTokens(gw.url);
    assert.equal(old.scope, 'scopelab_read');
    await gw.close();

    gw = await startGateway({
      OSCILLOAGENT_DB: dbPath,
      OSCILLOAGENT_UPSTREAM: `${read.url}/mcp`,
      OSCILLOAGENT_CONTROL_UPSTREAM: `${control.url}/mcp`,
    });

    const before = await proxyCall(gw.url, old.access_token, { jsonrpc: '2.0', id: 1, method: 'tools/list' });
    assert.equal(before.status, 200);
    assert.equal(read.requests.length, 1);
    assert.equal(control.requests.length, 0);

    const widenOld = await tokenRequest(gw.url, {
      grant_type: 'refresh_token', refresh_token: old.refresh_token,
      scope: 'scopelab_read scopelab_control',
    });
    assert.equal(widenOld.status, 400);
    assert.equal(json(widenOld).error, 'invalid_scope');

    const refreshedOld = await tokenRequest(gw.url, {
      grant_type: 'refresh_token', refresh_token: old.refresh_token,
    });
    assert.equal(refreshedOld.status, 200);
    const oldNew = json(refreshedOld);
    assert.equal(oldNew.scope, 'scopelab_read');
    const after = await proxyCall(gw.url, oldNew.access_token, { jsonrpc: '2.0', id: 2, method: 'tools/list' });
    assert.equal(after.status, 200);
    assert.equal(read.requests.length, 2);
    assert.equal(control.requests.length, 0);

    const unticked = await issueControlCode(gw.url, { tick: false });
    const untickedTokens = await exchangeCode(gw.url, unticked);
    assert.equal(untickedTokens.scope, 'scopelab_read');
    const widen = await tokenRequest(gw.url, {
      grant_type: 'refresh_token', refresh_token: untickedTokens.refresh_token,
      scope: 'scopelab_read scopelab_control',
    });
    assert.equal(widen.status, 400);
    assert.equal(json(widen).error, 'invalid_scope');
    const refreshed = await tokenRequest(gw.url, {
      grant_type: 'refresh_token', refresh_token: untickedTokens.refresh_token,
    });
    assert.equal(refreshed.status, 200);
    const readNew = json(refreshed);
    assert.equal(readNew.scope, 'scopelab_read');
    const r2 = await proxyCall(gw.url, readNew.access_token, { jsonrpc: '2.0', id: 3, method: 'tools/list' });
    assert.equal(r2.status, 200);
    assert.equal(read.requests.length, 3);
    assert.equal(control.requests.length, 0);

    const ticked = await issueControlCode(gw.url, { tick: true });
    const controlTokens = await exchangeCode(gw.url, ticked);
    const refreshedControl = await tokenRequest(gw.url, {
      grant_type: 'refresh_token', refresh_token: controlTokens.refresh_token,
    });
    assert.equal(refreshedControl.status, 200);
    const controlNew = json(refreshedControl);
    assert.equal(controlNew.scope, 'scopelab_read scopelab_control');
    const r3 = await proxyCall(gw.url, controlNew.access_token, { jsonrpc: '2.0', id: 4, method: 'tools/list' });
    assert.equal(r3.status, 200);
    assert.equal(control.requests.length, 1);
    assert.equal(read.requests.length, 3);
  } finally {
    await gw.close();
    await read.close();
    await control.close();
  }
});

test('15. control code and refresh replay still revoke the family', async () => {
  const read = await makeUpstream(defaultUpstreamHandler);
  const control = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({
    OSCILLOAGENT_UPSTREAM: `${read.url}/mcp`,
    OSCILLOAGENT_CONTROL_UPSTREAM: `${control.url}/mcp`,
  });
  try {
    const first = await issueControlCode(gw.url, { tick: true });
    const tokens = await exchangeCode(gw.url, first);
    const replay = await tokenRequest(gw.url, {
      grant_type: 'authorization_code', code: first.code,
      redirect_uri: REDIRECT, code_verifier: first.verifier, resource: RESOURCE,
    });
    assert.equal(replay.status, 400);
    assert.equal(json(replay).error, 'invalid_grant');
    const revokedAccess = await proxyCall(gw.url, tokens.access_token, { jsonrpc: '2.0', id: 1, method: 'tools/list' });
    assert.equal(revokedAccess.status, 401);
    const revokedRefresh = await tokenRequest(gw.url, {
      grant_type: 'refresh_token', refresh_token: tokens.refresh_token,
    });
    assert.equal(revokedRefresh.status, 400);
    assert.equal(control.requests.length, 0);

    const second = await issueControlCode(gw.url, { tick: true });
    const tokens2 = await exchangeCode(gw.url, second);
    const refreshed = await tokenRequest(gw.url, {
      grant_type: 'refresh_token', refresh_token: tokens2.refresh_token,
    });
    assert.equal(refreshed.status, 200);
    const newTokens = json(refreshed);
    const refreshReplay = await tokenRequest(gw.url, {
      grant_type: 'refresh_token', refresh_token: tokens2.refresh_token,
    });
    assert.equal(refreshReplay.status, 400);
    assert.equal(json(refreshReplay).error, 'invalid_grant');
    const afterReplay = await proxyCall(gw.url, newTokens.access_token, { jsonrpc: '2.0', id: 2, method: 'tools/list' });
    assert.equal(afterReplay.status, 401);
    assert.equal(control.requests.length, 0);
  } finally {
    await gw.close();
    await read.close();
    await control.close();
  }
});

// --- 16. upstream-specific errors and log hygiene --------------------------

test('16. upstream errors name read vs control; logs never contain tokens or bodies', async () => {
  const read = await makeUpstream(defaultUpstreamHandler);
  const control = await makeUpstream(defaultUpstreamHandler);
  const gw = await startGateway({
    OSCILLOAGENT_UPSTREAM: `${read.url}/mcp`,
    OSCILLOAGENT_CONTROL_UPSTREAM: `${control.url}/mcp`,
  });
  try {
    const readTokens = await obtainTokens(gw.url);
    const ticked = await issueControlCode(gw.url, { tick: true });
    const controlTokens = await exchangeCode(gw.url, ticked);
    const marker = 'UNIQUE_BODY_MARKER_7f3a';
    const call = await proxyCall(gw.url, controlTokens.access_token,
      { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'scope_status' }, marker });
    assert.equal(call.status, 200);
    assert.equal(json(call).result.marker, 'UPSTREAM_OK');

    const healthy = await httpRequest(gw.url, { path: '/healthz' });
    assert.equal(healthy.status, 200);
    assert.deepEqual(json(healthy), { status: 'ok', upstreams: { read: 'ok', control: 'ok' } });

    await control.close();
    const degraded = await httpRequest(gw.url, { path: '/healthz' });
    assert.equal(degraded.status, 503);
    assert.deepEqual(json(degraded), { status: 'degraded', upstreams: { read: 'ok', control: 'down' } });

    const controlErr = await proxyCall(gw.url, controlTokens.access_token,
      { jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'scope_status' } });
    assert.equal(controlErr.status, 200);
    const errPayload = JSON.parse(json(controlErr).result.content[0].text);
    assert.equal(errPayload.code, 'LAPTOP_OFFLINE');
    assert.match(errPayload.message, /control upstream/i);
    assert.match(errPayload.hint, /3122/);
    const readOk = await proxyCall(gw.url, readTokens.access_token, { jsonrpc: '2.0', id: 3, method: 'tools/list' });
    assert.equal(readOk.status, 200);

    await read.close();
    const readDown = await httpRequest(gw.url, { path: '/healthz' });
    assert.equal(readDown.status, 503);
    assert.deepEqual(json(readDown), { status: 'degraded', upstreams: { read: 'down', control: 'down' } });
    const readErr = await proxyCall(gw.url, readTokens.access_token, { jsonrpc: '2.0', id: 4, method: 'tools/list' });
    assert.equal(readErr.status, 503);
    const readErrObj = json(readErr).error.data;
    assert.equal(readErrObj.code, 'LAPTOP_OFFLINE');
    assert.match(readErrObj.hint, /oscilloagent-tunnel\.service/);
    assert.doesNotMatch(readErrObj.message, /control/i);

    const logText = gw.logs.join('\n');
    for (const secret of [
      PASSWORD, CLIENT_SECRET, ticked.code, controlTokens.access_token, controlTokens.refresh_token,
      readTokens.access_token, readTokens.refresh_token, marker,
    ]) {
      assert.equal(logText.includes(secret), false, 'log leaked a secret or body');
    }
  } finally {
    await gw.close();
    await read.close();
    await control.close();
  }
});

test('former SCOPELAB_* settings are still accepted; OSCILLOAGENT_* wins', () => {
  const modern = baseEnv();
  const legacy = {};
  for (const [k, v] of Object.entries(modern)) {
    legacy[k.startsWith('OSCILLOAGENT_') ? 'SCOPELAB_' + k.slice('OSCILLOAGENT_'.length) : k] = v;
  }
  legacy.SCOPELAB_CLIENT_ID = 'legacy-client';
  legacy.SCOPELAB_ISSUER = 'https://legacy.example/old-oauth';
  const fromLegacy = loadConfig(legacy, { forServe: false });
  assert.equal(fromLegacy.clientId, 'legacy-client');
  assert.equal(fromLegacy.issuer, 'https://legacy.example/old-oauth');
  const both = { ...legacy, OSCILLOAGENT_PORT: '3999', SCOPELAB_PORT: '3998' };
  assert.equal(loadConfig(both, { forServe: false }).port, 3999);
});
