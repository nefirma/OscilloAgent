# Installing ScopeLab host tools

## Requirements

ScopeLab is tested on Linux (x86_64). `./scopelab check` reports what is
missing.

- Python 3.10 or later, `make`, `dfu-util`.
- The ARM compiler for the firmware build (next section).
- For the MCP server: Python 3.12 or later and `uv` (or a virtual environment).
- For the optional OAuth gateway only: Node.js with `node:sqlite` support.
- A udev rule for USB access to the oscilloscope.

Debian/Ubuntu: `sudo apt install python3 make dfu-util`.
Arch Linux: `sudo pacman -S python make dfu-util`.

## Firmware build

`./scopelab build` needs `arm-none-eabi-gcc` with newlib. The accepted 0.4.0
firmware was built with:

- arm-none-eabi-gcc 16.2.0
- arm-none-eabi-binutils 2.47
- arm-none-eabi-newlib 4.6.0.20260123

On Arch Linux these are the packages `arm-none-eabi-gcc`,
`arm-none-eabi-binutils` and `arm-none-eabi-newlib` of that version. If the
compiler is not on `PATH`, set `SCOPELAB_TOOLCHAIN` to its root directory (the
one containing `bin/arm-none-eabi-gcc`).

The build prints `PASS` only when the result is byte-identical to the accepted
firmware. Another compiler version normally gives `DIFFERENT`: the firmware is
built from the same sources but has not been tested on a device, and
`./scopelab flash` refuses it.

## udev rule

Install `host/70-scopelab.rules` as root, then reload and trigger udev:

```sh
sudo cp host/70-scopelab.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger
```

Reconnect the oscilloscope after installing the rule.

## Host CLI

From the repository root:

```sh
python3 host/scopelab.py list
python3 host/scopelab.py info
```

`info` should print the decoded INFO response (firmware version, protocol,
signatures and capabilities). If several devices are present, pass
`--device BUS:DEV`. Firmware 0.4.0 or later is required for settings control
(`settings`, `limits`, `set`, `arm`); older firmware works in read-only mode.

## MCP server with uv or venv

Using `uv`:

```sh
cd host/mcp-server
uv sync
uv run scopelab_mcp.py --help
```

Using a plain virtual environment:

```sh
cd host/mcp-server
python3 -m venv .venv
. .venv/bin/activate
pip install "mcp>=2.3,<3" matplotlib
python scopelab_mcp.py --help
```

Run the server in stdio mode (the default) or HTTP loopback mode:

```sh
uv run scopelab_mcp.py
uv run scopelab_mcp.py --transport http --host 127.0.0.1 --port 8765
```

Add `--control` to enable settings tools on firmware 0.4.0 or later. See
`docs/LOCAL_MCP.md` for client configuration and `host/mcp-server/README.md`
for the tool list and storage rules.

## Tests

From the repository root:

```sh
python3 -m pytest tools
cd host/mcp-server && uv run pytest ../tests tests && cd ../..
node --test host/mcp-gateway/test/
```
