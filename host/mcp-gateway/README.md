# OscilloAgent MCP OAuth gateway

Small authenticated reverse proxy on your VPS. It sits behind Caddy and
forwards authorised MCP HTTP requests to the OscilloAgent MCP server on the owner's
laptop, reached through a reverse SSH tunnel bound to VPS loopback.

```
ChatGPT -> Caddy (TLS) -> gateway 127.0.0.1:3120 -> 127.0.0.1:<vps-tunnel-port> (ssh -R)
        -> laptop 127.0.0.1:8765/mcp -> USB oscilloscope
```

Zero npm dependencies: `node:http`, `node:crypto`, `node:sqlite`.

## Commands

```sh
node gateway.mjs check-config     # validate env, print non-secret values and public paths
node gateway.mjs init-secrets     # TTY only; prints env lines and the client secret once
node gateway.mjs revoke-all       # delete all codes and tokens from OSCILLOAGENT_DB
node gateway.mjs serve            # run the server (default; refuses uid 0)
node --test test/                 # tests with a fake upstream, loopback only
```

## Configuration

Required secrets: `OSCILLOAGENT_CLIENT_SECRET_SHA256` (hex SHA-256 of the client
secret) and `OSCILLOAGENT_OWNER_PASSWORD_SCRYPT`
(`scrypt$N$r$p$salt$hash`, base64url). Non-secret settings:

| Variable | Default |
|---|---|
| `OSCILLOAGENT_HOST` | `127.0.0.1` (loopback only) |
| `OSCILLOAGENT_PORT` | `3120` |
| `OSCILLOAGENT_UPSTREAM` | `http://127.0.0.1:<vps-tunnel-port>/mcp` (loopback http only) |
| `OSCILLOAGENT_CONTROL_UPSTREAM` | unset; optional loopback http only, must differ from `OSCILLOAGENT_UPSTREAM` |
| `OSCILLOAGENT_ISSUER` | `https://example.org/oscilloagent-oauth` |
| `OSCILLOAGENT_RESOURCE` | `https://example.org/oscilloagent-mcp` |
| `OSCILLOAGENT_CLIENT_ID` | `oscilloagent-chatgpt` |
| `OSCILLOAGENT_REDIRECT_URIS` | `https://chatgpt.com/connector_platform_oauth_redirect` |
| `OSCILLOAGENT_ALLOWED_ORIGINS` | `https://chatgpt.com,https://chat.openai.com` |
| `OSCILLOAGENT_DB` | `/var/lib/oscilloagent-mcp/oauth.sqlite3` |

Scope `scopelab_read` (plus optional `offline_access`). When
`OSCILLOAGENT_CONTROL_UPSTREAM` is set, metadata also announces `scopelab_control`;
it always includes `scopelab_read`, requires a separate ticked checkbox on the
consent page (default off), and routes only to the control upstream. Routes are
derived from the issuer and resource paths. Root `/.well-known/*` paths are never
served while the issuer or resource has a path, so they remain free for other
services on `example.org`.

## Deployment

- `deploy/oscilloagent-gateway.service` — VPS system unit.
- `deploy/oscilloagent-mcp-http.service`, `deploy/oscilloagent-mcp-control.service`,
  `deploy/oscilloagent-tunnel.service` — laptop `systemd --user` units. The control
  unit listens on `127.0.0.1:8766` with `--control` and uses the same store and
  USB lock as the read-only service.
- `deploy/authorized_keys.example` — restricted key for the tunnel user.
  `permitopen="127.0.0.1:1"` forbids local forwarding to any VPS service;
  `permitlisten` allows the tunnel ports (<vps-control-port> only when control is enabled).
- `deploy/gateway.env.example` — `/etc/oscilloagent-mcp.env` template, owned
  `root:root` mode `0600` (systemd reads it before dropping privileges).

No sshd drop-in is needed on the VPS: the global `ClientAliveInterval 60` and
`ClientAliveCountMax 3` already reclaim dead sessions. After an abrupt
disconnect the VPS may hold the forwarded port for about 3 minutes;
`oscilloagent-tunnel.service` keeps retrying (`Restart=always`, `RestartSec=10`).

Tunnel account facts on the VPS: `UsePAM no`, so sshd refuses an account whose
password field starts with `!` (the `useradd` default). Set the password field
to `*` (for example `usermod -p '*' oscilloagent-tunnel`).

Caddy needs a public route for the configured issuer/resource paths to
`127.0.0.1:3120`; `/healthz` is not published by Caddy.

## Enabling control for ChatGPT

Nothing described in this section is deployed: the files in `deploy/` are
examples only, and the services, tunnels, keys and variables on the VPS and
the laptop have not been changed.

To enable control:

1. On the VPS, in `~oscilloagent-tunnel/.ssh/authorized_keys`, add
   `permitlisten="127.0.0.1:<vps-control-port>"` to the key line next to the existing
   `permitlisten` (see `deploy/authorized_keys.example`). Do this before
   restarting the tunnel, otherwise `ExitOnForwardFailure=yes` prevents the
   second forward from starting.
2. On the laptop, copy `deploy/oscilloagent-mcp-control.service` to
   `~/.config/systemd/user/` and run
   `systemctl --user daemon-reload && systemctl --user enable --now oscilloagent-mcp-control.service`.
   The service listens on `127.0.0.1:8766`, starts with `--control` and uses
   the same store and USB lock as the read-only service; there is no need to
   stop `oscilloagent-mcp-http.service`.
3. On the laptop, add the second forward `-R 127.0.0.1:<vps-control-port>:127.0.0.1:8766`
   to `ExecStart` in `~/.config/systemd/user/oscilloagent-tunnel.service` (the
   commented line in `deploy/oscilloagent-tunnel.service`), then run
   `systemctl --user daemon-reload && systemctl --user restart oscilloagent-tunnel.service`.
4. On the VPS, add `OSCILLOAGENT_CONTROL_UPSTREAM=http://127.0.0.1:<vps-control-port>/mcp` to
   `/etc/oscilloagent-mcp.env` (owner root, mode 0600) and restart the gateway:
   `systemctl restart oscilloagent-gateway.service`.
5. Authorise the ChatGPT connector again. Metadata will announce
   `scopelab_control`; the consent page will show a separate checkbox
   "Allow the client to change oscilloscope settings and start captures. The
   client cannot change firmware or device memory." It is off by default.
   Until it is ticked, the code and token are issued with `scopelab_read` only,
   and this is visible in the `scope` field of the token response. Existing
   access and refresh tokens remain read-only; refresh never widens scope.

To check that a read-only token has no control tools, take a read-only token
(without the checkbox or an old one), confirm the token response has
`"scope": "scopelab_read"`, and request the tool list:

```sh
curl -sS https://example.org/oscilloagent-mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

The response must not contain `scope_get_settings`, `scope_set_settings` or
`scope_arm`; those tools are available only to a token with
`scopelab_control`, which the gateway sends to the control upstream.

To disable control:

1. On the VPS, remove `OSCILLOAGENT_CONTROL_UPSTREAM` from `/etc/oscilloagent-mcp.env`
   and run `systemctl restart oscilloagent-gateway.service`. Metadata will stop
   announcing `scopelab_control` and new permissions are not issued; requests
   with an already issued control token are not forwarded to the control
   upstream.
2. On the laptop, stop and disable the control service:
   `systemctl --user disable --now oscilloagent-mcp-control.service`. Optionally
   remove the second forward `-R 127.0.0.1:<vps-control-port>:127.0.0.1:8766`, restart the
   tunnel and remove `permitlisten="127.0.0.1:<vps-control-port>"` from `authorized_keys`.
3. Revoke all codes and tokens on the VPS:
   `sudo -u oscilloagent-mcp /usr/bin/node /opt/oscilloagent-mcp/gateway.mjs revoke-all`
   (uses `OSCILLOAGENT_DB`, default `/var/lib/oscilloagent-mcp/oauth.sqlite3`).
   After that, the read-only client must be authorised again.
