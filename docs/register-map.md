# Z840 hardware-monitor register map

These notes describe how the HP Z840 (board ID 2129) exposes fan control. Everything here was measured on one dual-CPU Z840 with the read-only probe (`tools/z840_probe.py`) and the raise-only `identify` command. The values are stored in [`z840-map.json`](../z840-map.json).

## The chip

The Z440, Z640 and Z840 use a Nuvoton **NPCD379H** Super I/O. Its hardware monitor appears as a 255-byte I/O window:

| Port | Use |
|---|---|
| `0x800`–`0x8FE` | Register window for the selected page |
| `0x8FF` | Page select (low 4 bits) |

On Linux, the window is reached through `/dev/port` (`pread`/`pwrite` at the port number). This needs root, and the kernel must not be in lockdown mode. `/proc/ioports` shows only the generic `PNP0C02` motherboard-resource reservations over part of the window; no hwmon driver binds to it.

### Reading

1. Save the current page select.
2. Write the page you want.
3. Read the offsets.
4. Restore the saved page.

The BIOS/EC uses the same window, so always restore the page, and never hold it for long. A transient `0xFF` can appear; one retry clears it.

### Writing

Writes are bracketed by a control bit on **page 0, offset `0x04`**:

1. Clear bit 0 of page 0 `0x04` (host write mode).
2. Write the PWM bytes on page 1.
3. Set bit 0 of page 0 `0x04` again (commit / hand back).

The BIOS does not override values written this way. It does not re-apply its own curve later, and the values stay until reboot or until they are restored. The daemon still re-reads the registers every poll and corrects any drift.

## Temperatures (page 0, one byte, °C)

| Offset | Name | Notes |
|---|---|---|
| `0x50` | CPU0 | 46 → 68 °C under an all-core load |
| `0x51` | CPU1 | 42 → 67 °C under an all-core load |
| `0x52` | Temp52 | 47 → 56 °C, follows load slowly (memory or VRM?) |
| `0x53` | Temp53 | 43 → 53 °C, follows load slowly (memory or VRM?) |
| `0x54` | Ambient | Steady 23–24 °C (same offset as the Z440) |

## Fans

PWM duty is one byte on **page 1**. Tachometers are **16-bit little-endian on page 0** and give rpm directly.

| Fan | BIOS sensor name | PWM (page 1) | Tach (page 0) | BIOS idle | rpm change in identify (`0xFF`) |
|---|---|---|---|---|---|
| CPU0 | CPU0 Fan | `0x98` | `0x72` | `0x10`, ~600 rpm | +2502 |
| CPU1 | CPU1 Fan | `0x99` | `0x70` | `0x10`, ~600 rpm | +2568 |
| Mem1 | Memory Fan0 | `0x9A` | `0x64` | `0x10`, ~710 rpm | +2257 |
| Mem2 | Memory Fan1 | `0x9B` | `0x66` | `0x11`, ~770 rpm | +2520 |
| Mem3 | Memory Fan2 | `0x9C` | `0x68` | `0x11`, ~730 rpm | +2540 |
| Mem4 | Memory Fan3 | `0x9D` | `0x6A` | `0x11`, ~800 rpm | +2557 |

The BIOS sensor names were matched by pulsing each register to 100 % and watching the `hp_wmi_sensors` readings: only the named sensor moved. For example, `0x9D` took Memory Fan3 from 803 to 2,467 rpm.

In each identify run, only the targeted fan moved. The other fans changed by less than about 170 rpm, which is noise and the effect of airflow.

### Duty range

| Byte | Speed |
|---|---|
| `0x0D`–`0x10` | ~600–800 rpm, the fans' hardware minimum. Lower values give no further drop. |
| `0x2B` | ~1,300 rpm |
| `0x40` | ~1,900–2,000 rpm |
| `0x80` | Full speed, ~3,000–3,400 rpm |
| `0xC0`, `0xFF` | Same as `0x80` |

Because of this, the map uses `minByte 0x0D` and `maxByte 0x80`. Percentages are mapped linearly: `byte = round(min + (pct − 5) / 95 × (max − min))`, so 5 % is the minimum and 100 % is full speed.

The BIOS already idles at the hardware minimum, so no setting makes an idle Z840 quieter than the BIOS. What this tool changes is how the fans behave under load and afterwards.

### Tach quirk

After any PWM change, the affected fan's tach on the chip reads **0 for about 10–15 seconds** before it shows the new speed. The BIOS WMI sensors don't have this gap. Without them, the daemon keeps showing the last good value for up to 20 s after a write and marks it as settling.

## BIOS WMI sensors and the chassis fans

HP's BIOS publishes its sensors through WMI (GUID `8F1F6435-9F42-42C8-BADC-0E9424F20C9A`). Linux 6.5 and newer reads them with the read-only `hp_wmi_sensors` driver, which creates an hwmon device named `hp_wmi_sensors`. On the Z840 it reports CPU0, CPU1 and ambient temperatures, plus ten fans:

| BIOS sensor | Idle rpm | Source |
|---|---|---|
| CPU0 Fan, CPU1 Fan | ~600 | NPCD379H; controlled here |
| Memory Fan0 to Fan3 | 710–800 | NPCD379H; controlled here |
| Rear Chassis Fan0, Fan1 | ~920, ~1,090 | **not on the NPCD379H** |
| Front Chassis Fan0, Fan1 | ~650, ~645 | **not on the NPCD379H** |

The four chassis fans:
- **Not on the chip:** a read-only search of all 16 pages of the chip's register window found none of their rpm values. Page 0 `0x6C`/`0x6E`, the remaining tach slots, read 0.
- **Not driven by our registers:** pulsing each of the six PWM registers left all four unchanged.
- **Conclusion:** they are run by another controller, so this tool only shows their rpm.

The sensor readings are cached by the driver, so a full read takes under 1 ms. They don't drop to 0 after a PWM change (see the tach quirk below), so the daemon prefers them over the chip's tachs when the driver is loaded.

## No coupling register

On the Z440, page 1 `0xA9` is a "coupling" mask (`0x03` under BIOS control) that links fans together. **The Z840 has no equivalent at that address.** Page 1 `0xA0`–`0xAB` holds a 16-bit table:

```
01 00  0A 00  14 00  20 00  40 00  80 00
```

Writing `0x03` to `0xA9` would corrupt that table. No coupling register is needed on the Z840, because every fan responds to its own PWM register.

## Physical layout

This is the HP service-guide view, with the left side panel removed:

- The rear of the chassis is on the left and the front is on the right.
- The PSU runs along the top and has its own fans.
- CPU1 is upper rear and CPU0 is lower front. Each socket has 4 DIMM slots above and 4 below, under an air shroud with a memory fan.
- PCIe slots are in the lower rear. Drive bays are upper front, and the front chassis fans sit behind the lower front mesh.
- The two rear and two front chassis fans are BIOS-controlled. The PSU's own fans are not reported.

## Mapping another model

1. **Probe (read-only).**
   - Run `sudo python3 -I tools/z840_probe.py --force`. It dumps pages 0 and 1 as text and JSON.
   - Then run `--watch 120` while you load the CPUs (for example with `stress-ng --cpu 0`). The registers that rise with load are temperatures.
   - 16-bit values that sit around 500–3,000 are tachs.
2. **Identify (raise-only).**
   - Put your candidate PWM offsets in a map file's `pwmCandidates`.
   - Run `sudo python3 z840_fan.py --map yours.json --force identify`.
   - Each register is raised to `0x40` (or `--byte`) for a few seconds. The rpm change of every tach is measured, and the original value is written back, even on Ctrl+C.
   - Results are saved in `probe-output/identify-*.json`.
3. **Check the range.** With the service stopped, use `set <fan> 100` and look at the rpm. Then try higher bytes until the rpm stops rising; that byte is `maxByte`.
4. **Look for tables before writing anything else.** Check the probe dumps for regular patterns such as the `0xA0` table above. Never write to an offset you have not identified.
