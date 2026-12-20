# serialpicker

A small **GTK4** picker for USB serial adapters — the serial-side sibling of
[v4lpicker](../v4lpicker), for the same *physical-console-over-USB* setup: the
serial console ports of several servers are wired into one machine through USB
serial adapters, and this app lets you open a console on any of them.

It does **not** embed a terminal. The only embeddable terminal widget (Vte) is
GTK3-only, and writing a VT emulator from scratch would be overkill for a
picker — so opening a console delegates to the real terminal emulator
(gnome-console, `kgx`) running `picocom`:

```
kgx -T "serial: <name>" -e picocom --baud 115200 ... /dev/ttyUSB0
```

All serial I/O is picocom's job; serialpicker only discovers, names, launches,
and tracks which ports are in use.

## Why it fits this machine

- **No one-device-at-a-time restriction.** Unlike capture cards, serial
  bandwidth is tiny, so any number of consoles can be open at once — pick as
  many as you need. A single *port*, however, carries one console (picocom
  locks the device, and the picker refuses a second opener).
- **Stable identities where they exist.** Most adapters here have a USB serial
  number, exposed via `/dev/serial/by-id`; names keyed on it follow the
  adapter across ports. Adapters without a serial (e.g. cheap CH340 boards)
  fall back to the physical USB port, exactly like v4lpicker does for capture
  cards.
- **Native GTK4/Wayland**, consistent with v4lpicker.

## Requirements

Everything needed is already part of a standard GNOME stack — **no extra
packages**:

- Python 3 + PyGObject (GTK4)
- gnome-console (`kgx`) — the terminal emulator that hosts the console window
- picocom — the serial client

The user must be in the `dialout` group (to read/write `/dev/ttyUSB*`).

## Usage

```sh
./serialpicker.py                 # open the picker window
./serialpicker.py --list          # list serial adapters and exit
./serialpicker.py --device /dev/ttyUSB2   # open that console at startup
./serialpicker.py --baud 9600     # default baud for ports without settings
```

### In the window

One row per adapter:

- **Info**: custom name (or driver + node), the `/dev/ttyUSBn` node, and the
  USB port. The tooltip shows driver, by-id, by-path and the effective serial
  settings.
- **Open / Close**: opens a `kgx` window running `picocom` on that port; while
  a console is open the button becomes **Close** (SIGTERM to picocom — the
  console window closes with it).
- **✎ Rename** (pencil): gives the adapter a name such as `router-a`; the name
  appears in the row, the tooltip and `--list`.
- **⚙ COM settings** (gear): baud rate, parity, data bits, stop bits and flow
  control **for that port**. Saved settings win over the `--baud` default;
  `--baud` on the command line is only the default for ports without saved
  settings. Settings apply the next time the console is opened.
- **Number keys `1`–`9`**: open that console. **`r`**: rescan devices.
- The status line shows the last action, errors, and "in use" warnings.

Port state is tracked by scanning `/proc/*/fd` (no external tools): a row
shows `● open · pid N` while its picocom runs, and `● in use · pid N` (orange,
Open disabled) while some *other* process holds the port.

## Names: what they are keyed on

Custom names and COM settings live in `~/.config/serialpicker/config.json`
under `devices`:

```json
{"devices": [{"byid": "usb-FTDI_FT232R_USB_UART_ABCD1234-if00-port0",
              "port": "pci-0000:07:00.3-usb-0:1.1:1.0-port0",
              "name": "router-a",
              "serial": {"baud": 9600, "parity": "none", "databits": 8,
                         "stopbits": 1, "flow": "none"}}]}
```

Two keys, in priority order:

1. **`byid` — the `/dev/serial/by-id` product identifier.** Independent of the
   physical port, so a name *follows its adapter* when you move the USB cable
   to a different port.
2. **`port` — the physical USB port** (`/dev/serial/by-path`). Used when the
   by-id identifier is not unique: adapters without a USB serial have a
   by-id name that is just manufacturer+product, and two identical adapters
   would collide. For them the port is the only stable anchor (an entry with
   `byid: null`).

A name is dropped when you rename it to the empty string (an entry left with
neither a name nor settings is removed).

## How it works

```
serialpicker (GTK4)                          kgx (gnome-console)
┌─────────────────────────────┐   D-Bus   ┌─────────────────────────┐
│ discovery: /dev/ttyUSB*,    │ ──launch─▶│ VTE terminal window      │
│   /dev/ttyACM* + sysfs +    │           │  └─ picocom --baud ...   │
│   /dev/serial/by-{id,path}  │           │      └─ /dev/ttyUSBn     │
│ naming + COM settings       │           └─────────────────────────┘
│ open-state: /proc/*/fd scan │
└─────────────────────────────┘
```

- `kgx` is a GApplication: repeat launches are forwarded over D-Bus to the
  running instance, which opens a new window — no process pile-up.
- Opening a port that already has a console (or any other holder) is refused
  up front, with the offending pid in the status line.

## Notes / limits

- COM settings apply **the next time** the console is opened, not to a
  console that is already running.
- `/dev/ttyUSBn` numbers can shuffle across reboots (enumeration order);
  names follow the adapter via by-id when it has a USB serial, otherwise via
  the physical port.
- Only ports of the *current user* are visible to the open-state scan (that
  is what matters here; the user is in `dialout`).
- No terminal widget is bundled — that is deliberate (see the top).

## Install

```sh
make install        # as root: /usr/local, as a normal user: ~/.local
make uninstall
```

`make install` puts the picker in `$(PREFIX)/bin/serialpicker` (the `.py`
suffix is dropped) and the desktop entry in `$(PREFIX)/share/applications/`,
with the `Exec=` line rewritten to the installed location. The default prefix
follows the installing user — `/usr/local` for root, `~/.local` otherwise —
and can be overridden (`make install PREFIX=/opt/serialpicker`) or staged
(`DESTDIR=...`).

After a normal-user install, make sure `~/.local/bin` is in your `PATH`.
