#!/usr/bin/env python3
"""READ-ONLY probe of the HP Z840 hardware monitor (NPCD379H) for Linux hosts
(Proxmox, Debian, Ubuntu, TrueNAS SCALE, Unraid...).

Uses /dev/port, so no driver is needed. Must run as root on the Z840 host itself;
a VM cannot reach the host's Super I/O ports.

Only the page-select register (base+0xFF) is written, and it is restored after every read.

  python3 -I z840_probe.py                 # snapshot of pages 0 and 1
  python3 -I z840_probe.py --watch 120     # sample page 0 every second for 120 s
"""
import argparse, fcntl, json, os, sys, time
from datetime import datetime

Z440_HINTS = {
    (0, 0x50): "Z440 CPU temp", (0, 0x54): "Z440 ambient temp",
    (0, 0x64): "Z440 Mem1 RPM lo", (0, 0x66): "Z440 Mem2 RPM lo",
    (0, 0x6A): "Z440 Rear RPM lo", (0, 0x6E): "Z440 Front RPM lo", (0, 0x72): "Z440 CPU RPM lo",
    (0, 0x04): "Host write CTRL",
    (1, 0x98): "Z440 CPU PWM", (1, 0x9A): "Z440 Mem PWM", (1, 0x9C): "Z440 Rear PWM", (1, 0x9D): "Z440 Front PWM",
    (1, 0xA9): "Z440 rear couple mask (03=BIOS)",
}


class Hwm:
    def __init__(self, base):
        self.base = base
        self.page_port = base + 0xFF
        try:
            self.fd = os.open("/dev/port", os.O_RDWR)
        except PermissionError:
            sys.exit("Cannot open /dev/port: run as root. If you already are, kernel lockdown "
                     "(Secure Boot) may be blocking it: check `cat /sys/kernel/security/lockdown`.")
        except FileNotFoundError:
            sys.exit("/dev/port does not exist on this kernel.")
        # Same lock as z840_fan.py, so a running service never sees a page switch mid-read.
        os.makedirs("/run", exist_ok=True)
        self.lockf = open("/run/z840-fan.lock", "w")

    def _in(self, port):
        return os.pread(self.fd, 1, port)[0]

    def _out(self, port, val):
        os.pwrite(self.fd, bytes([val & 0xFF]), port)

    def _read(self, off):
        v = self._in(self.base + off)
        return self._in(self.base + off) if v == 0xFF else v  # retry transient 0xFF once

    def dump_page(self, page):
        fcntl.flock(self.lockf, fcntl.LOCK_EX)
        try:
            prev = self._in(self.page_port) & 0x0F
            self._out(self.page_port, page & 0x0F)
            try:
                return bytes(self._read(i) for i in range(0xFF))
            finally:
                self._out(self.page_port, prev)
        finally:
            fcntl.flock(self.lockf, fcntl.LOCK_UN)


def check_machine(force):
    def dmi(name):
        try:
            with open(f"/sys/class/dmi/id/{name}") as f:
                return f.read().strip()
        except OSError:
            return "?"
    model, board = dmi("product_name"), dmi("board_name")
    print(f"Model: {model}   Board: {board}")
    if "Z840" not in model.upper() and not force:
        sys.exit(f"This is not an HP Z840 ('{model}'). Refusing to touch hardware ports (--force overrides).")
    return model, board


def ioports_claims(base):
    """Show any kernel driver that already claims the HWM window."""
    out = []
    try:
        with open("/proc/ioports") as f:
            for line in f:
                rng = line.split(":")[0].strip()
                lo, hi = (int(x, 16) for x in rng.split("-"))
                if lo <= base + 0xFF and hi >= base:
                    out.append(line.rstrip())
    except OSError:
        pass
    return out


def hexdump(b):
    lines = ["      " + " ".join(f"{i:02X}" for i in range(16))]
    for row in range(0, 0x100, 16):
        cells = [f"{b[i]:02X}" if i < len(b) else "--" for i in range(row, row + 16)]
        lines.append(f"{row:02X}:   " + " ".join(cells))
    return "\n".join(lines)


def snapshot(hwm, pages, outdir, stamp, model, board):
    rep = [f"Model: {model}  Board: {board}  Base: 0x{hwm.base:X}"]
    claims = ioports_claims(hwm.base)
    rep.append("/proc/ioports entries overlapping the window: " + ("; ".join(claims) if claims else "none"))
    data = {"time": datetime.now().isoformat(), "model": model, "board": board,
            "base": f"0x{hwm.base:X}", "ioports": claims, "pages": {}}
    for p in pages:
        b = hwm.dump_page(p)
        data["pages"][str(p)] = b.hex().upper()
        rep += [f"\n===== Page {p} =====", hexdump(b)]
        if sum(1 for x in b if x != 0xFF) < 4:
            rep.append(f"!! Page {p} is almost all FF: the HWM window is probably not at 0x{hwm.base:X}.")
            continue
        rep.append("-- Candidate 16-bit little-endian RPM values (300..12000) --")
        for i in range(0xFE):
            v = b[i] | (b[i + 1] << 8)
            if 300 <= v <= 12000:
                rep.append(f"  0x{i:02X}/0x{i+1:02X} = {v:5} rpm  {Z440_HINTS.get((p, i), '')}")
        rep.append("-- Candidate temperatures (15..100 C) --")
        for i in range(0xFF):
            if 15 <= b[i] <= 100:
                rep.append(f"  0x{i:02X} = {b[i]:3} C  {Z440_HINTS.get((p, i), '')}")
        rep.append("-- Bytes at known Z440 offsets --")
        for (hp, off), name in sorted(Z440_HINTS.items()):
            if hp == p:
                rep.append(f"  0x{off:02X} = 0x{b[off]:02X} ({b[off]:3})  {name}")
    text = "\n".join(rep)
    print(text)
    txt = os.path.join(outdir, f"snapshot-{stamp}.txt")
    with open(txt, "w") as f:
        f.write(text + "\n")
    with open(os.path.join(outdir, f"snapshot-{stamp}.json"), "w") as f:
        json.dump(data, f, indent=2)
    print(f"\nSaved {txt}")


def watch(hwm, seconds, interval, outdir, stamp):
    csv = os.path.join(outdir, f"watch-{stamp}.csv")
    lo, hi = [999] * 0xFF, [-1] * 0xFF
    print(f"Sampling page 0 for {seconds} s. Load the CPUs (or slow a fan briefly) now. Ctrl+C stops early.")
    end = time.time() + seconds
    with open(csv, "w") as f:
        f.write("time," + ",".join(f"r{i:02X}" for i in range(0xFF)) + "\n")
        try:
            while time.time() < end:
                b = hwm.dump_page(0)
                for i, v in enumerate(b):
                    lo[i], hi[i] = min(lo[i], v), max(hi[i], v)
                f.write(datetime.now().strftime("%H:%M:%S.%f")[:-5] + "," + ",".join(map(str, b)) + "\n")
                f.flush()
                time.sleep(interval)
        except KeyboardInterrupt:
            pass
    print("\nPage-0 registers that changed during the run:")
    for i in range(0xFF):
        if hi[i] >= 0 and lo[i] != hi[i]:
            print(f"  0x{i:02X}: min {lo[i]:3}  max {hi[i]:3}  {Z440_HINTS.get((0, i), '')}")
    print(f"Saved {csv}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pages", type=int, nargs="+", default=[0, 1])
    ap.add_argument("--watch", type=int, metavar="SECONDS", help="sample page 0 for this many seconds")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--base", type=lambda s: int(s, 0), default=0x800)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()

    if os.geteuid() != 0:
        sys.exit("Run as root (sudo).")
    model, board = check_machine(a.force)
    outdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "probe-output")
    os.makedirs(outdir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    hwm = Hwm(a.base)
    if a.watch:
        watch(hwm, a.watch, a.interval, outdir, stamp)
    else:
        snapshot(hwm, a.pages, outdir, stamp, model, board)


if __name__ == "__main__":
    main()
