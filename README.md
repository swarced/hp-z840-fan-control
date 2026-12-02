# HP Z840 Fan Control

Quiet, temperature-aware fan control for the **HP Z840 workstation** running Linux (Proxmox, Debian, Ubuntu, TrueNAS SCALE and similar).
It runs as a small systemd service with a web dashboard. It has no dependencies beyond Python 3, needs no kernel module, and does not use Docker.

![Dashboard](docs/screenshot-dashboard.png)

- **Three modes:**
  - **BIOS** hands the fans back to HP's own control.
  - **Manual** sets a fixed duty per fan.
  - **Curve** is a 4-point CPU-temperature curve with hysteresis. You can drag its points in the dashboard.
- **Live view:** the dashboard shows CPU, ambient and GPU temperatures with a history chart. It also shows rpm and duty for the six fans it controls, plus the rpm of the four chassis fans that the BIOS runs.
- **Locate:** spins one fan to 100 % for 6 seconds so you can find it in the case.
- **"Inside the Z840" diagram:** an animated diagram of the chassis. Each fan spins at its real speed, and CPU heat and airflow are shown.
- **NVIDIA GPU:** if `nvidia-smi` is present, the GPU temperature, fan duty and power are shown. This is read-only; the GPU keeps its own fan control.
- **Fail-safe:** stopping the service, a crash or an emergency hands the fans back to the BIOS. See [Safety](#safety).
- **Optional password:** the dashboard can ask for a password (HTTP Basic auth).
- **Customizable layout:** **Customize** lets you drag cards between the top, the two columns and the bottom, hide cards, or hide single temperature tiles. The layout is saved in each browser, and **Reset layout** restores the default.

<details>
<summary>The chassis diagram</summary>

![Inside the Z840](docs/screenshot-diagram.png)

</details>

> [!WARNING]
> This program writes directly to the hardware-monitor chip that controls your fans. It is tested on one Z840 (board ID 2129, dual CPU). Wrong values could let components overheat. Watch your temperatures after installing, and use it at your own risk.
> It refuses to run on other models unless you pass `--force`. **Other HP Z models use different registers**, so do not use `--force` there; see [Other models](#other-models).

## Why

At idle, the Z840 BIOS already runs its fans at their hardware minimum (about 600–800 rpm). Under load, though, it ramps them up aggressively and keeps them up long after the load ends. With this tool the fans stay at that minimum until the CPUs actually get warm. You can also set the curve or fixed speeds yourself and see what every fan is doing.

## Requirements

- An HP Z840 (`cat /sys/class/dmi/id/product_name` shows *HP Z840 Workstation*; board ID 2129).
- Root on the **host**. A VM or container can't reach the chip's I/O ports.
- Python 3.7 or newer, and systemd.
- `/dev/port` available, which means kernel lockdown must be off. With Secure Boot on, most distributions enable lockdown and block `/dev/port`. Check it with `cat /sys/kernel/security/lockdown`, which must show `[none]`. The installer checks this for you.
- Optional: the `hp_wmi_sensors` kernel driver (Linux 6.5 or newer; Proxmox 8 and current Debian, Ubuntu and TrueNAS kernels have it). It reads HP's BIOS fan sensors, which adds the chassis fans and gives steadier rpm readings. The installer loads it and sets it to load at boot.
- Optional: the NVIDIA driver (`nvidia-smi`) for the GPU card.

## Install

```sh
git clone https://github.com/swarced/hp-z840-fan-control.git
cd hp-z840-fan-control
sudo ./install.sh
```

The installer:
1. Checks the model, Python, systemd, `/dev/port` and lockdown.
2. Copies the program to `/opt/z840-fan`.
3. Installs and starts `z840-fan.service`.
4. Prints the dashboard address, for example `http://<z840-host>:8840/`.

To upgrade, run `git pull` and then run `sudo ./install.sh` again. Your mode, curve and password are kept.

| Option | Effect |
|---|---|
| `--set-password` | Asks for a dashboard password and stores it in `/etc/z840-fan/password` (mode 600). |
| `--no-password` | Removes the password. |
| `--port 9000` | Serves the dashboard on a different port (default 8840). |
| `--force` | Skips the model check. Only use this on a Z840 that reports an unusual model name. |

### Password

With a password set, the browser shows a login prompt. Any user name works; only the password is checked. Basic auth over plain HTTP is not encrypted, so use the password to stop accidental clicks on a LAN. Don't rely on it for internet exposure. Don't expose the dashboard to the internet; use a VPN or a reverse proxy with TLS if you need remote access.

### Uninstall

```sh
sudo ./uninstall.sh          # remove the service and program; keeps settings
sudo ./uninstall.sh --purge  # also remove /var/lib/z840-fan and /etc/z840-fan
```

The fans are handed back to the BIOS before anything is removed.

## Using the dashboard

| Mode | What it does |
|---|---|
| **BIOS** | Restores the BIOS's own PWM values and leaves the fans alone. |
| **Manual** | Sets each fan to a fixed duty with its slider (5–100 %). The setting is kept across restarts. |
| **Curve** | Sets all fans from the hotter CPU's temperature along a 4-point curve. |

Curve details:
- Drag the points in the chart or type the values into the table.
- Temperatures must go up from point to point, and duty must not go down.
- **Hysteresis** (default 2 °C): the fans only slow down once the temperature has fallen this far below where they sped up. This stops the fans from hunting up and down.
- **Quiet** loads a preset curve: 52 °C → 5 %, 62 °C → 20 %, 72 °C → 50 %, 82 °C → 100 %.

Other parts of the dashboard:
- The **Locate** button on each fan card, or clicking a fan in the diagram, spins that fan to 100 % for 6 s.
- The **activity log** shows mode changes, emergencies and drift corrections.
- **Customize** (top right) switches on layout editing: drag a card by its handle bar, click **Hide** to remove it, or click the eye on a temperature tile. Hidden cards appear as **+** buttons in the edit bar so you can bring them back. If one column ends up empty, the other one takes the full width.

Without the `hp_wmi_sensors` driver, rpm comes from the fan chip itself. That tachometer reads **0 for about 10–15 s after a fan's duty changes**. This is not a stalled fan, and the dashboard shows "settling" during that time. The BIOS sensors don't have this gap.

### Fans

The Z840 BIOS reports ten fans. This tool controls six of them:

| Name | BIOS sensor name | Fan | PWM (page 1) | Tach (page 0) |
|---|---|---|---|---|
| CPU0 | CPU0 Fan | Heatsink fan on CPU 0 | `0x98` | `0x72` |
| CPU1 | CPU1 Fan | Heatsink fan on CPU 1 | `0x99` | `0x70` |
| Mem1 | Memory Fan0 | Memory fan | `0x9A` | `0x64` |
| Mem2 | Memory Fan1 | Memory fan | `0x9B` | `0x66` |
| Mem3 | Memory Fan2 | Memory fan | `0x9C` | `0x68` |
| Mem4 | Memory Fan3 | Memory fan | `0x9D` | `0x6A` |

Each register-to-fan pairing was confirmed by raising one register at a time and watching which BIOS sensor responded.

The other four are **monitored only**: Rear Chassis Fan0 and Fan1, and Front Chassis Fan0 and Fan1 (shown as Rear1, Rear2, Front1 and Front2). They are not wired to the fan chip this tool drives, so the BIOS keeps control of them. Their rpm comes from the `hp_wmi_sensors` driver.

The power supply's own fans are not reported by the BIOS at all.

Physical positions in the diagram come from HP's service guide and are approximate. In particular, which socket is CPU0 and which memory fans sit with which CPU is a best guess. Use **Locate** to find a fan on your machine. If yours differ, edit `/opt/z840-fan/z840-map.json` (the names are free text). For full details of the registers, see [docs/register-map.md](docs/register-map.md).

## Command line

Everything the dashboard does is also available from the shell. Run these as root:

```sh
cd /opt/z840-fan
python3 z840_fan.py status          # temperatures, rpm, PWM (read-only)
python3 z840_fan.py set Mem3 40     # one fan to 40 %
python3 z840_fan.py set all 30      # all fans to 30 %
python3 z840_fan.py restore         # hand control back to the BIOS
python3 z840_fan.py curve           # run the curve in the foreground (Ctrl+C restores the BIOS)
python3 z840_fan.py serve           # what the service runs: control loop + dashboard
```

Stop the service before you use `set` or `curve`; otherwise it will put its own values back.

The service is a normal systemd unit:

```sh
systemctl status z840-fan
journalctl -u z840-fan -f
systemctl stop z840-fan             # fans go back to the BIOS
```

### HTTP API

The dashboard uses a small JSON API that you can also script against. If a password is set, send it as HTTP Basic auth.

| Request | Body |
|---|---|
| `GET /api/status` | none (returns temperatures, fans, chassis fans, GPU, mode, curve and log) |
| `POST /api/mode` | `{"mode": "bios" \| "manual" \| "curve"}` |
| `POST /api/manual` | `{"values": {"Mem3": 30, "CPU0": 20}}` |
| `POST /api/curve` | `{"points": [{"tempC": 52, "percent": 5}, ...4 points], "hysteresisC": 2}` |
| `POST /api/locate` | `{"fan": "Mem3"}` |

## Safety

- **Restore on exit.**
  - When the service stops for any reason, including a crash, systemd's `ExecStopPost` writes the BIOS values back.
  - The BIOS values are snapshotted once, before the first write, and kept in `/var/lib/z840-fan/bios-snapshot.json`.
  - A reboot also returns the fans to the BIOS.
- **Emergency.** If either CPU reaches **90 °C**, every fan goes to 100 % until the temperature drops again. This applies in every mode, BIOS mode included.
- **Lost sensor.** If three temperature reads in a row fail, control goes back to the BIOS.
- **Limited writes.** Only the six PWM registers listed above are written, together with the chip's documented write-enable bit. Values are clamped to the measured range (`0x0D`–`0x80`).
- **Drift check.** Every poll re-reads the PWM registers and corrects any that changed, and writes a log entry when it does.
- **Locking.** All access to the chip is serialised with a lock file, so the probe or the CLI can't interleave with the service in the middle of a page switch.
- **Restart limit.** systemd restarts the service at most 5 times in 5 minutes. After that, the fans stay with the BIOS.

## Other models

The Z440, Z640 and Z840 all use the same Nuvoton NPCD379H chip, but **the register layout differs between models**. For example, on the Z440 the "fan coupling" register is at page 1 `0xA9`. On the Z840, the same address is part of a lookup table, and writing to it would corrupt that table.

To map another model:

1. Run the read-only probe: `sudo python3 -I tools/z840_probe.py --force`.
   - It dumps pages 0 and 1 to `tools/probe-output/`.
   - Add `--watch 120` and put the machine under load to see which registers follow the temperatures.
2. Run `sudo python3 z840_fan.py --force identify`. It raises one candidate PWM register at a time for a few seconds, measures which fan's rpm changes, then restores the register.
3. Write your own map JSON, following [docs/register-map.md](docs/register-map.md).

If you map another model, please open an issue or a pull request with your map.

## Tests

The tests run anywhere (no hardware needed) against a simulated chip:

```sh
python3 tests/test_controller.py
python3 tests/test_identify.py
```

## AI use

This project was built with AI assistance. The code, dashboard, install scripts, tests and documentation were written by Claude (Anthropic) through Claude Code, working under the maintainer's direction. Commits that include AI-written changes carry a `Co-Authored-By: Claude` trailer.

The hardware facts were measured on the maintainer's own HP Z840, not taken from the AI's general knowledge:

- **Register map:** found with the read-only probe and the raise-only `identify` command.
- **Fan names:** cross-checked against the BIOS sensor names by pulsing one fan at a time.
- **Duty range:** taken from a ceiling test.
- **Restore paths:** restore on stop, uninstall and BIOS hand-back were exercised on the real machine.
- **Controller logic:** covered by the tests in `tests/`, which run against a simulated chip.

All of this was tested on one machine only. Read the code before you trust it with your hardware, and watch your temperatures after installing. Bug reports and corrections are welcome.

## Credits

- This project was inspired by **[HP Z440 Fan Control](https://github.com/mihaisg/HP-Z440-Fan-Control)** by mihaisg, which first worked out how to drive the NPCD379H on HP Z workstations from Windows.
- This is a separate implementation for Linux and the Z840 register map.

## License

[MIT](LICENSE). HP and Z840 are trademarks of HP Inc. This project is not affiliated with or endorsed by HP.
