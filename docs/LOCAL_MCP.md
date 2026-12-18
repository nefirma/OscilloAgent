# Local MCP server with the oscilloscope

The OscilloAgent MCP server runs locally, connects to the oscilloscope over USB and
speaks MCP over stdio (default) or loopback HTTP. Any MCP client can launch it;
no VPS, internet connection or cloud LLM is required. A local model used
through any MCP client can drive the same server.

## Quick setup

```sh
cd host/mcp-server && uv sync && cd ../..
./oscilloagent mcp
```

`./oscilloagent mcp` prints a ready `mcpServers` entry with the absolute path of
this checkout. Paste it into your MCP client configuration and restart the
client. The sections below describe the same setup by hand.

## Stdio server

Start the server with Python from the MCP server environment:

```sh
cd /path/to/oscilloagent
host/mcp-server/.venv/bin/python host/mcp-server/oscilloagent_mcp.py
```

or with `uv`:

```sh
cd /path/to/oscilloagent/host/mcp-server
uv run oscilloagent_mcp.py
```

Add `--control` to enable settings control (firmware 0.4.0 or later required).
Without it the server is read-only and exposes the read/measure tools only.
Each MCP client starts its own server process; all servers and the CLI share
one USB lock file (`/run/user/<uid>/.scopelab-mcp.lock`, otherwise
`~/.scopelab-mcp.lock`), so two processes do not open the device at the same
time.

### Example: Claude Code project configuration

Create or edit `.mcp.json` in the project directory:

```json
{
  "mcpServers": {
    "oscilloagent": {
      "command": "/path/to/oscilloagent/host/mcp-server/.venv/bin/python",
      "args": [
        "/path/to/oscilloagent/host/mcp-server/oscilloagent_mcp.py"
      ]
    }
  }
}
```

For control mode add `"--control"` to `args`. Claude Code asks for permission
to use a new project MCP server on first start. Restart the client after
changing the configuration.

### Example: OpenCode configuration

In `opencode.json` (absolute paths recommended):

```json
{
  "mcp": {
    "oscilloagent": {
      "type": "local",
      "enabled": true,
      "command": [
        "/path/to/oscilloagent/host/mcp-server/.venv/bin/python",
        "/path/to/oscilloagent/host/mcp-server/oscilloagent_mcp.py"
      ]
    }
  }
}
```

For control mode append `"--control"` to `command`. If the first request in a
new directory does not show the tools, repeat it: the stdio server takes a few
seconds to start.

### Generic MCP client JSON

Any MCP client that supports stdio servers can use the same command, arguments
and working directory:

```json
{
  "command": "/path/to/oscilloagent/host/mcp-server/.venv/bin/python",
  "args": [
    "/path/to/oscilloagent/host/mcp-server/oscilloagent_mcp.py",
    "--control"
  ],
  "cwd": "/path/to/oscilloagent"
}
```

## Control mode and input windows

`--control` adds `scope_get_settings`, `scope_set_settings`, `scope_arm` and
`since_capture_id` on `scope_capture`. Before choosing a range, call
`scope_get_settings` and check `input_window_v`: the window is at the input
connector, x10 does not attenuate the signal, and above the window the
amplifier can drive the ADC pin out of range and overload it. For an unknown
signal start at x1 10V/Div and move to a more sensitive range only when the
measured peaks fit its window. Never apply 5 V to the 11 sensitive ranges
listed in `docs/SAFETY.md`.

Settings changes are applied in one transaction with verified read-back. A
capture is a valid measurement only when `measurement_valid` is true; report
`acquisition.summary` to the user. `scope_info.limitations` states the measured
analog limits.

## Offline and local-model use

- No VPS, tunnel or cloud service is needed: the MCP server talks to the
  oscilloscope over USB and to the client over stdio.
- A local LLM through any MCP client can use the same tools and the same
  read-only or `--control` mode.
- Captures are stored in `$XDG_DATA_HOME/oscilloagent/captures` or
  `~/.local/share/oscilloagent/captures`. At 2000 stored captures the server
  refuses new ones with `STORE_FULL`; nothing is deleted automatically.

## Archiving captures

```sh
tools/archive_captures.sh check
tools/archive_captures.sh archive [KEEP] [STORE]
```

`check` prints the count and exits 3 from 1800 captures. `archive` keeps the
newest `KEEP` directories (default 200) and moves the rest to
`<STORE>-archive/<time>/` on the same disk; nothing is deleted. The default
store is `~/.local/share/oscilloagent/captures`.

## Remote access

`host/mcp-gateway/` is an optional OAuth gateway for remote MCP clients. It
runs on a server and reaches the laptop MCP server through a reverse SSH
tunnel; it is not needed for local use. Its consent page and deployment
templates are documented in `host/mcp-gateway/README.md`.
