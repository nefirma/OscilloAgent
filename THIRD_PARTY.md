# Third-party components

OscilloAgent does not include upstream source files. `./oscilloagent build` uses your
own copy of them (or, with `--download`, fetches them from the public
repository) on your computer only.

| Component | Source | License | In this repository |
|---|---|---|---|
| BenF v3 firmware for the DSO Nano (BenF, 2010-2011) | dso-firmware, `DS0201_APP`, `DS0201_LIB` | LGPL-2.1-or-later (`COPYING` and `readme.txt` upstream) | Changes only (`firmware/patches`, `firmware/src`) |
| GNU toolchain port and Makefiles (Tormod Volden, 2010) | dso-firmware, `project/gcc` | LGPL-2.1-or-later, as part of the firmware | Changes only |
| STMicroelectronics STM32F10x firmware library, USB library and DSP library (2007-2010) | dso-firmware, `library`, `USBLib`, `DSPLib`, startup and USB files | No explicit license, notice "for guidance only" | Not included. Seven changed files are stored as line edits without original text (`firmware/restricted-edits.json`) |
| Raisonance linker script (2008) | dso-firmware, `stm32f10x_flash_offset.ld` | No explicit license | Not included; line edits only |

The firmware image you build contains code from all these components and is
for your own use. OscilloAgent does not publish firmware images until the right to
redistribute the STMicroelectronics files is confirmed.

Host software (`host/`, `tools/`) and documentation are OscilloAgent's own work
under LGPL-2.1-or-later. The MCP server depends on the `mcp` Python package
and optionally matplotlib, installed from PyPI by `uv`.
