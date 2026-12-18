# Installing OscilloAgent host tools

## Requirements

OscilloAgent is tested on Linux (x86_64). `./oscilloagent check` reports what is
missing.

- Python 3.10 or later, `make`, `tar`, `zstd`, `dfu-util`.
- For the MCP server: Python 3.12 or later and `uv`.
- For the optional OAuth gateway only: Node.js with `node:sqlite` support.
- A udev rule for USB access to the oscilloscope.

Debian/Ubuntu: `sudo apt install python3 make zstd dfu-util git`, then install
`uv` from <https://docs.astral.sh/uv/>.
Arch Linux: `sudo pacman -S python make zstd dfu-util uv git`.

## Firmware build

Get the firmware sources (commit in `firmware/upstream.json`):

```sh
git clone https://gitlab.com/dsonano/dso-firmware.git
git -C dso-firmware checkout 27c16b6777d2dfe9778c2a22eae7f26f4e8efc2a
./oscilloagent build dso-firmware
```

`./oscilloagent build --download` fetches the same commit from GitLab instead.
Without `--download` nothing is downloaded from the upstream project. Every
upstream file is checked by SHA256 in both cases.

On first use the build downloads the ARM compiler the accepted firmware was
built with (arm-none-eabi-gcc 16.2.0, binutils 2.47, newlib 4.6.0.20260123):
three free-software packages from the Arch Linux Archive, each checked by
SHA256 (about 100 MB), kept in `~/.local/share/oscilloagent`. To use your own
compiler instead, pass `--toolchain DIR` (below).

The build prints `PASS` only when the result is byte-identical to the
accepted firmware. To use another compiler, pass `--toolchain DIR` or set
`OSCILLOAGENT_TOOLCHAIN` to its root (the directory containing
`bin/arm-none-eabi-gcc`); a different compiler version normally gives
`DIFFERENT`, and `./oscilloagent flash` refuses that build because it was not
tested on a device.

The compiler packages are built for x86_64 Linux with a recent glibc. If the
build reports that the compiler does not run on your system, use a newer
distribution or a container with Arch Linux.

## udev rule

Install `host/70-oscilloagent.rules` as root, then reload and trigger udev:

```sh
sudo cp host/70-oscilloagent.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger
```

Reconnect the oscilloscope after installing the rule.

## Host CLI

From the repository root:

```sh
python3 host/oscilloagent.py list
python3 host/oscilloagent.py info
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
uv run oscilloagent_mcp.py --help
```

Using a plain virtual environment:

```sh
cd host/mcp-server
python3 -m venv .venv
. .venv/bin/activate
pip install "mcp>=2.3,<3" matplotlib
python oscilloagent_mcp.py --help
```

Run the server in stdio mode (the default) or HTTP loopback mode:

```sh
uv run oscilloagent_mcp.py
uv run oscilloagent_mcp.py --transport http --host 127.0.0.1 --port 8765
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
