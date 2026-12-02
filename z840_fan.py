#!/usr/bin/env python3
"""HP Z840 fan control for Linux hosts. Inspired by mihaisg/HP-Z440-Fan-Control.

Talks to the NPCD379H hardware monitor through /dev/port, using the register map in
z840-map.json. Run as root on the Z840 host.

  z840_fan.py status                    temps, RPM, current PWM (read-only)
  z840_fan.py set Mem3 40               one channel to 40 %
  z840_fan.py set Rear1 50              a chassis channel (Rear1, Rear2, Front): raises its minimum
  z840_fan.py set all 30                every channel to 30 %
  z840_fan.py curve                     4-point CPU-temp curve; restores the BIOS on exit/SIGTERM
  z840_fan.py restore                   hand fan control back to the BIOS
  z840_fan.py identify                  raise each candidate PWM register briefly to find its fan
  z840_fan.py serve --port 8840         control loop + web dashboard (BIOS / Manual / Curve modes)
"""
import argparse, base64, collections, fcntl, glob, hmac, json, os, shutil, signal, socket, subprocess, sys, threading, time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_MAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "z840-map.json")
STATE_DIR = "/var/lib/z840-fan"
PASSWORD_FILE = "/etc/z840-fan/password"
LOCK_PATH = "/run/z840-fan.lock"
CTRL_OFFSET = 0x04


def hx(v):
    """Map value -> int. Accepts "0x80", 128 or None."""
    if v is None:
        return None
    return int(v, 16) if isinstance(v, str) else int(v)


# ---------------------------------------------------------------- port I/O
class Hwm:
    def __init__(self, base, port_path="/dev/port"):
        self.base = base
        self.page_port = base + 0xFF
        try:
            self.fd = os.open(port_path, os.O_RDWR)
        except PermissionError:
            sys.exit("Cannot open /dev/port: run as root. If you are root, kernel lockdown (Secure Boot) "
                     "may be blocking it: check `cat /sys/kernel/security/lockdown`.")
        os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
        self.lockf = open(LOCK_PATH, "w")

    def _in(self, port):
        return os.pread(self.fd, 1, port)[0]

    def _out(self, port, val):
        os.pwrite(self.fd, bytes([val & 0xFF]), port)

    def _read(self, off):
        v = self._in(self.base + off)
        return self._in(self.base + off) if v == 0xFF else v  # retry transient 0xFF once

    def _locked(self, fn):
        fcntl.flock(self.lockf, fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            fcntl.flock(self.lockf, fcntl.LOCK_UN)

    def read(self, page, off):
        def go():
            prev = self._in(self.page_port) & 0x0F
            self._out(self.page_port, page & 0x0F)
            try:
                return self._read(off)
            finally:
                self._out(self.page_port, prev)
        return self._locked(go)

    def write_batch(self, page, pairs):
        """Write [(offset, byte), ...] on one page inside a single unlock/commit bracket."""
        def go():
            prev = self._in(self.page_port) & 0x0F
            self._out(self.page_port, 0x00)
            ctrl = self._in(self.base + CTRL_OFFSET)
            self._out(self.base + CTRL_OFFSET, ctrl & 0xFE)          # unlock
            try:
                self._out(self.page_port, page & 0x0F)
                for off, val in pairs:
                    self._out(self.base + off, val)
            finally:
                self._out(self.page_port, 0x00)
                self._out(self.base + CTRL_OFFSET, ctrl | 0x01)       # commit + relock
                self._out(self.page_port, prev)
        self._locked(go)


class Nct7491:
    """The NCT7491 fan controller that runs the rear and front chassis fans. It sits on an SMBus
    behind the EC, which proxies transactions through page 0 of the same window (0xE5-0xF0).
    Protocol from github.com/kiwimato/hpz-ecfan. The BIOS also polls through this mailbox, so every
    read is taken twice and must agree, and every write is read back."""
    MB_ADDR, MB_RX, MB_TX, MB_DATA, MB_REG, MB_GO = 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0xF0
    WRITABLE = (0x64, 0x65, 0x66)          # PWM1-3 minimum duty: the only registers we ever write
    ECFAN_LOCK = "/var/lock/ecmbox"        # the lock hpz-ecfan uses, taken too so both tools can coexist

    def __init__(self, hwm, addr=0x2E):
        self.hwm, self.addr = hwm, addr
        try:
            self.ecfan = open(self.ECFAN_LOCK, "a")
        except OSError:
            self.ecfan = None

    def _wait(self):
        h = self.hwm
        for _ in range(250):
            if not h._in(h.base + self.MB_GO) & 1:
                return
            time.sleep(0.001)
        raise OSError("EC SMBus mailbox stayed busy")

    def _xfer(self, reg, value=None):
        h = self.hwm

        def go():
            prev = h._in(h.page_port) & 0x0F
            h._out(h.page_port, 0x00)
            try:
                self._wait()
                h._out(h.base + self.MB_ADDR, self.addr)
                if value is None:
                    h._out(h.base + self.MB_DATA, reg)
                    h._out(h.base + self.MB_TX, 1)
                    h._out(h.base + self.MB_RX, 1)
                else:
                    h._out(h.base + self.MB_DATA, value)
                    h._out(h.base + self.MB_REG, reg)
                    h._out(h.base + self.MB_TX, 2)
                    h._out(h.base + self.MB_RX, 0)
                h._out(h.base + self.MB_GO, 1)
                self._wait()
                return h._in(h.base + self.MB_DATA) if value is None else None
            finally:
                h._out(h.page_port, prev)

        if self.ecfan:
            fcntl.flock(self.ecfan, fcntl.LOCK_EX)
        try:
            return h._locked(go)
        finally:
            if self.ecfan:
                fcntl.flock(self.ecfan, fcntl.LOCK_UN)

    def read(self, reg):
        for _ in range(3):
            a, b = self._xfer(reg), self._xfer(reg)
            if a == b:
                return a
        raise OSError(f"NCT7491 register 0x{reg:02X}: reads disagree")

    def write(self, reg, value):
        if reg not in self.WRITABLE:
            raise ValueError(f"refusing to write NCT7491 register 0x{reg:02X}")
        for _ in range(3):
            self._xfer(reg, value & 0xFF)
            if self.read(reg) == value & 0xFF:
                return
        raise OSError(f"NCT7491 register 0x{reg:02X}: write of 0x{value:02X} did not stick")

    def rpm(self, reg):
        cnt = self.read(reg) | (self.read(reg + 1) << 8)     # low byte first: it latches the high byte
        return None if cnt in (0, 0xFFFF) else 4680000 // cnt

    def check(self):
        """None if the chip is there and running its automatic curves, else the reason it is not usable."""
        try:
            vendor, device, cfg1 = self.read(0x3E), self.read(0x1D), self.read(0x40)
        except OSError as e:
            return str(e)
        if (vendor, device) != (0x1A, 0x91):
            return f"no NCT7491 at SMBus 0x{self.addr:02X} (id 0x{vendor:02X}/0x{device:02X})"
        if cfg1 & 0x02:
            return "NCT7491 is locked (Config1 LOCK bit), its limits cannot be changed"
        if not cfg1 & 0x01:
            return "NCT7491 is not running its fan curves (Config1 START bit clear)"
        return None


# ---------------------------------------------------------------- controller
class FanControl:
    def __init__(self, cfg, hwm, state_dir=STATE_DIR):
        self.cfg, self.hwm = cfg, hwm
        self.main = [c for c in cfg["channels"] if c.get("pwmOffset") is not None]
        self.tachs = [c for c in cfg["channels"] if c.get("rpmOffset") is not None]
        self.temps = [t for t in cfg["temperatures"] if t.get("offset") is not None]
        self.coupling = cfg.get("coupling") or {}
        self.chassis = cfg.get("chassisFans") or []
        self.wmi = WmiFans()
        self.snapshot_path = os.path.join(state_dir, "bios-snapshot.json")
        self.state_dir = state_dir
        self.effective = 0.0
        self.nct, self.cchannels, self.nct_note = None, [], None
        cc = cfg.get("chassisController") or {}
        if cc.get("channels"):
            self._init_chassis(cc)
        self.channels = self.main + self.cchannels   # everything this service can drive

    def _init_chassis(self, cc):
        """Chassis fans on the NCT7491. Control only raises the chip's minimum duty (PWMmin), so its own
        curve and THERM limits stay active. 5 % = the BIOS floor, 100 % = the chip's own maximum duty."""
        nct = Nct7491(self.hwm, hx(cc.get("address", "0x2E")))
        why = nct.check()
        if why:
            self.nct_note = why
            return
        if not cc.get("writesEnabled"):
            self.nct, self.nct_note = nct, "chassis control is disabled in the map"
            return
        bios = self._load_snapshot().get("chassis") or {}
        chans = []
        try:
            for m in cc["channels"]:
                c = dict(m, bus="nct7491")
                floor = bios.get(c["name"])
                if floor is None:
                    floor = nct.read(hx(c["minReg"]))
                top = nct.read(hx(c["maxReg"]))
                if not 0 < floor < top:
                    raise OSError(f"{c['name']}: unexpected floor 0x{floor:02X} / max 0x{top:02X}")
                c["biosByte"], c["minByte"], c["maxByte"] = floor, floor, top
                chans.append(c)
        except OSError as e:
            self.nct_note = f"chassis control off: {e}"
            return
        self.nct, self.cchannels = nct, chans

    @staticmethod
    def is_nct(c):
        return c.get("bus") == "nct7491"

    # reads
    def temp_c(self, t):
        v = self.hwm.read(int(t["page"]), hx(t["offset"]))
        return v if 1 <= v <= 125 else 0

    def rpm(self, c):
        if c.get("rpmOffset") is None:
            return None
        lo = hx(c["rpmOffset"])
        v = self.hwm.read(0, lo) | (self.hwm.read(0, lo + 1) << 8)
        return 0 if v <= 0 or v >= 0xFFFF or v > 12000 else v

    def pwm_byte(self, c):
        if self.is_nct(c):
            return self.nct.read(hx(c["minReg"]))
        return self.hwm.read(int(c["pwmPage"]), hx(c["pwmOffset"]))

    def chassis_duty(self, c):
        """The duty the NCT7491 is actually putting out (its curve or our floor, whichever is higher), %."""
        return round(self.nct.read(hx(c["dutyReg"])) * 100 / 255)

    def chassis_rpm(self, f):
        """rpm of one chassis fan straight from the NCT7491 tach, when the BIOS WMI sensors are missing."""
        if not self.nct or f.get("tachReg") is None:
            return None
        return self.nct.rpm(hx(f["tachReg"]))

    # scaling (same as the Z440 app)
    @staticmethod
    def to_byte(c, pct):
        lo, hi = hx(c["minByte"]), hx(c["maxByte"])
        pct = min(100.0, max(5.0, pct))
        raw = round(lo + (pct - 5) / 95 * (hi - lo))
        return min(hi, max(lo, raw))

    @staticmethod
    def to_percent(c, b):
        lo, hi = hx(c["minByte"]), hx(c["maxByte"])
        if b <= 0:
            return 0
        if b >= hi:
            return 100
        return round(5 + max(0, b - lo) / (hi - lo) * 95)

    # writes
    def require_writes(self):
        if not self.cfg.get("writesEnabled"):
            sys.exit('Writes are disabled in the map. Confirm every register with z840_probe.py, '
                     'then set "writesEnabled": true.')

    def _load_snapshot(self):
        try:
            with open(self.snapshot_path) as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return {}

    def save_snapshot(self):
        """Record the BIOS values once, before the first write. Parts already recorded are never
        overwritten (a restart after a crash must not record our own values as the BIOS ones)."""
        snap, changed = self._load_snapshot(), False
        if "pwm" not in snap:
            snap.update(time=datetime.now().isoformat(), coupling=None,
                        pwm={c["name"]: self.pwm_byte(c) for c in self.main})
            # also by register, so renaming a channel in the map never loses its BIOS value
            snap["regs"] = {self._reg_key(c): snap["pwm"][c["name"]] for c in self.main}
            if self.coupling.get("offset") is not None:
                snap["coupling"] = self.hwm.read(int(self.coupling["page"]), hx(self.coupling["offset"]))
            changed = True
        if self.cchannels and "chassis" not in snap:
            snap["chassis"] = {c["name"]: c["biosByte"] for c in self.cchannels}
            changed = True
        if not changed:
            return
        os.makedirs(self.state_dir, exist_ok=True)
        tmp = self.snapshot_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(snap, f, indent=2)
        os.replace(tmp, self.snapshot_path)
        print(f"Saved BIOS state to {self.snapshot_path}")

    def _write(self, pairs):
        """pairs: [(channel, byte)]. Chip channels go in one unlock/commit bracket per page;
        chassis channels are written one by one through the mailbox and read back."""
        writes = {}
        if self.coupling.get("offset") is not None and any(not self.is_nct(c) for c, _ in pairs):
            writes.setdefault(int(self.coupling["page"]), []).append(
                (hx(self.coupling["offset"]), hx(self.coupling["unlinkedValue"])))
        for c, b in pairs:
            if not self.is_nct(c):
                writes.setdefault(int(c["pwmPage"]), []).append((hx(c["pwmOffset"]), int(b)))
        for page, items in writes.items():
            self.hwm.write_batch(page, items)
        for c, b in pairs:
            if self.is_nct(c):
                self.nct.write(hx(c["minReg"]), min(c["maxByte"], max(c["biosByte"], int(b))))

    def set_channels(self, targets, pct):
        self._write([(c, self.to_byte(c, pct)) for c in targets])

    def set_bytes(self, targets):
        """targets: {channel name: PWM byte}"""
        self._write([(c, targets[c["name"]]) for c in self.channels if c["name"] in targets])

    @staticmethod
    def _reg_key(c):
        return f"{int(c['pwmPage'])}:0x{hx(c['pwmOffset']):02X}"

    def restore(self):
        snap = self._load_snapshot()
        writes, missing = {}, []
        for c in self.main:
            b = snap.get("regs", {}).get(self._reg_key(c), snap.get("pwm", {}).get(c["name"]))
            if b is not None:
                writes.setdefault(int(c["pwmPage"]), []).append((hx(c["pwmOffset"]), int(b)))
            elif snap:
                missing.append(c["name"])
        if missing:
            print(f"No BIOS value saved for {', '.join(missing)}; left as is (a reboot resets them).", file=sys.stderr)
        if self.coupling.get("offset") is not None:  # coupling last
            writes.setdefault(int(self.coupling["page"]), []).append(
                (hx(self.coupling["offset"]), hx(self.coupling["biosValue"])))
        for page, items in writes.items():
            self.hwm.write_batch(page, items)
        try:
            for c in self.cchannels:
                b = snap.get("chassis", {}).get(c["name"], c["biosByte"])
                if self.pwm_byte(c) != b:
                    self.nct.write(hx(c["minReg"]), int(b))
        except OSError as e:
            print(f"Could not restore the chassis fans' BIOS floor ({e}); a reboot resets them.", file=sys.stderr)
        print("Fan control handed back to BIOS.")

    # curve
    def curve_percent(self, live):
        h = float(self.cfg["curve"]["hysteresisC"])
        if live > 0:
            if self.effective <= 0 or live > self.effective or live < self.effective - h:
                self.effective = float(live)
        t = self.effective
        pts = sorted(self.cfg["curve"]["points"], key=lambda p: p["tempC"])
        if not pts:
            return 15
        if t <= pts[0]["tempC"]:
            return int(pts[0]["percent"])
        if t >= pts[-1]["tempC"]:
            return int(pts[-1]["percent"])
        for a, b in zip(pts, pts[1:]):
            if t <= b["tempC"]:
                return int(round(a["percent"] + (t - a["tempC"]) / (b["tempC"] - a["tempC"]) * (b["percent"] - a["percent"])))

    def run_curve(self, once=False):
        sensors = [t for t in self.temps if t.get("useForCurve")]
        if not sensors:
            sys.exit("No temperature sensor has useForCurve = true.")
        cv = self.cfg["curve"]
        self.save_snapshot()
        bad, last = 0, None
        print("Curve mode running. Ctrl+C or SIGTERM hands control back to the BIOS.", flush=True)
        try:
            while True:
                t = max(self.temp_c(s) for s in sensors)
                if t <= 0:
                    bad += 1
                    if bad >= 3:
                        print("Lost the temperature reading three times in a row. Handing control back to the BIOS.",
                              file=sys.stderr)
                        return 1
                else:
                    bad = 0
                    pct = 100 if t >= cv["panicTempC"] else self.curve_percent(t)
                    if pct != last:
                        self.set_channels(self.channels, pct)
                        print(f"{datetime.now():%H:%M:%S}  CPU max {t:3} C -> {pct:3}%", flush=True)
                        last = pct
                    else:
                        drifted = [c["name"] for c in self.channels if self.pwm_byte(c) != self.to_byte(c, pct)]
                        if drifted:
                            self.set_channels(self.channels, pct)
                            print(f"{datetime.now():%H:%M:%S}  {', '.join(drifted)} changed by BIOS; re-applied {pct}%",
                                  flush=True)
                if once:
                    return 0
                time.sleep(cv["pollSeconds"])
        finally:
            self.restore()

    def status(self):
        for t in self.temps:
            print(f"{t['name']:<10} {self.temp_c(t):3} C")
        for c in self.cfg["channels"]:
            rpm = self.rpm(c)
            line = f"{c['name']:<10} {'-' if rpm is None else rpm:>5} rpm"
            if c.get("pwmOffset") is not None:
                b = self.pwm_byte(c)
                line += f"   PWM 0x{b:02X} ({self.to_percent(c, b):3}%)"
            print(line)
        wmi = self.wmi.read()
        by_name = {c["name"]: c for c in self.cchannels}
        for f in self.chassis:
            rpm = wmi.get(f["wmiLabel"]) if wmi else self.chassis_rpm(f)
            line = f"{f['name']:<10} {'-' if rpm is None else rpm:>5} rpm"
            c = by_name.get(f.get("channel"))
            if c:
                b = self.pwm_byte(c)
                line += (f"   duty {self.chassis_duty(c):3}%, floor 0x{b:02X} ({self.to_percent(c, b):3}%)"
                         f"  [NCT7491 {c['name']}]")
            else:
                line += "   BIOS-controlled, read-only"
            print(line)
        if self.chassis and not self.cchannels:
            print(f"(chassis control unavailable: {self.nct_note or 'not configured'})")
        if self.chassis and not wmi and not self.nct:
            print("(chassis fan rpm needs the hp_wmi_sensors driver: modprobe hp_wmi_sensors)")
        cands = self.cfg.get("pwmCandidates") or []
        if cands and not self.channels:
            page = int(self.cfg.get("pwmCandidatePage", 1))
            print("PWM candidates (page %d): " % page +
                  "  ".join(f"{hx(r):02X}=0x{self.hwm.read(page, hx(r)):02X}" for r in cands))

    # identify: pair each PWM register with the fan it drives
    def _avg_rpms(self, samples):
        acc = {c["name"]: 0 for c in self.tachs}
        for i in range(samples):
            if i:
                time.sleep(1)
            for c in self.tachs:
                acc[c["name"]] += self.rpm(c) or 0
        return {k: v / samples for k, v in acc.items()}

    def identify(self, test_byte=0x40, hold=8, settle=8, outdir=None):
        page = int(self.cfg.get("pwmCandidatePage", 1))
        regs = [hx(r) for r in self.cfg.get("pwmCandidates") or []]
        if not regs or not self.tachs:
            sys.exit("Map needs pwmCandidates and channels with rpmOffset.")
        orig = {r: self.hwm.read(page, r) for r in regs}
        print("Original PWM bytes: " + "  ".join(f"0x{r:02X}=0x{v:02X}" for r, v in orig.items()))
        print(f"Raising one register at a time to 0x{test_byte:02X} for {hold} s, then putting it back.\n", flush=True)
        results = []
        try:
            for r in regs:
                if test_byte <= orig[r]:
                    print(f"0x{r:02X}: already at 0x{orig[r]:02X} (>= test byte), skipped")
                    continue
                before = self._avg_rpms(3)
                self.hwm.write_batch(page, [(r, test_byte)])
                seen = []
                for _ in range(hold):
                    time.sleep(1)
                    seen.append(self.hwm.read(page, r))
                after = self._avg_rpms(3)
                self.hwm.write_batch(page, [(r, orig[r])])
                deltas = {k: round(after[k] - before[k]) for k in before}
                fan, d = max(deltas.items(), key=lambda kv: kv[1])
                held = all(v == test_byte for v in seen)
                res = {"register": f"0x{r:02X}", "original": f"0x{orig[r]:02X}", "heldByChip": held,
                       "readBack": [f"0x{v:02X}" for v in seen], "rpmDelta": deltas,
                       "fan": fan if d >= 150 else None}
                results.append(res)
                verdict = f"drives {fan} (+{d} rpm)" if res["fan"] else f"no clear fan (best {fan} +{d} rpm)"
                kept = "value held" if held else "BIOS/EC overwrote it: " + " ".join(res["readBack"])
                print(f"0x{r:02X}: {verdict}; {kept}", flush=True)
                print("       " + "  ".join(f"{k} {v:+d}" for k, v in deltas.items()), flush=True)
                time.sleep(settle)
        finally:
            self.hwm.write_batch(page, [(r, v) for r, v in orig.items()])
            print("\nAll PWM registers put back to their original values.")
        if outdir:
            os.makedirs(outdir, exist_ok=True)
            path = os.path.join(outdir, f"identify-{datetime.now():%Y%m%d-%H%M%S}.json")
            with open(path, "w") as f:
                json.dump({"time": datetime.now().isoformat(), "testByte": f"0x{test_byte:02X}",
                           "results": results}, f, indent=2)
            print(f"Saved {path}")
        return results


# ---------------------------------------------------------------- daemon + web UI
CURVE_LABELS = ["Idle", "Light", "Load", "Max"]
MODES = ("bios", "manual", "curve")
RPM_SETTLE_S = 20  # tach reads 0 for a few seconds after any PWM change
LOCATE_S = 6       # how long "Locate" runs one fan at full speed
NVSMI_FIELDS = ["name", "fan.speed", "temperature.gpu", "power.draw", "power.limit",
                "utilization.gpu", "memory.used", "memory.total"]


def dashboard_urls(bind, port):
    """Addresses people can actually open. For 0.0.0.0, find the LAN IP of the default route."""
    if bind not in ("0.0.0.0", "", "::"):
        return [f"http://{bind}:{port}/"]
    ips = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # UDP connect sends nothing; it only picks the outgoing interface
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    hosts = ips or [socket.gethostname()]
    return [f"http://{h}:{port}/" for h in hosts]


class WmiFans:
    """Fan tachs from HP's BIOS WMI sensors (Linux hp_wmi_sensors driver), read-only.
    read() returns {BIOS label: rpm or None on fault}, or {} when the driver is not loaded."""
    def __init__(self, root="/sys/class/hwmon"):
        self.root, self.dir = root, None

    @staticmethod
    def _text(path):
        with open(path) as f:
            return f.read().strip()

    def _find(self):
        for name in sorted(glob.glob(os.path.join(self.root, "hwmon*", "name"))):
            try:
                if self._text(name) == "hp_wmi_sensors":
                    return os.path.dirname(name)
            except OSError:
                pass
        return None

    def _still_ours(self):
        try:
            return self._text(os.path.join(self.dir, "name")) == "hp_wmi_sensors"
        except OSError:
            return False   # driver unloaded (hwmon numbers can be reused by another device)

    def read(self):
        if not (self.dir and self._still_ours()):
            self.dir = self._find()
            if not self.dir:
                return {}
        out = {}
        for lab in glob.glob(os.path.join(self.dir, "fan*_label")):
            base = lab[:-len("_label")]
            try:
                label = self._text(lab)
                fault = os.path.exists(base + "_fault") and self._text(base + "_fault") == "1"
                out[label] = None if fault else int(self._text(base + "_input"))
            except (OSError, ValueError):
                continue
        return out


def read_nvidia(exe):
    """First NVIDIA GPU via nvidia-smi, read-only. None if unavailable."""
    try:
        out = subprocess.run([exe, "--query-gpu=" + ",".join(NVSMI_FIELDS), "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = out.stdout.strip().splitlines()
    if out.returncode or not lines:
        return None
    parts = [p.strip() for p in lines[0].split(",")]
    if len(parts) != len(NVSMI_FIELDS):
        return None

    def num(s):
        try:
            return float(s)
        except ValueError:
            return None  # "[N/A]" etc.
    return {"name": parts[0], "fanPercent": num(parts[1]), "tempC": num(parts[2]), "powerW": num(parts[3]),
            "powerLimitW": num(parts[4]), "utilPercent": num(parts[5]), "memUsedMiB": num(parts[6]),
            "memTotalMiB": num(parts[7])}


def sanitize_points(points):
    """4 points, temps strictly ascending in 20..100 C, duty 5..100 % and never decreasing."""
    pts = sorted(points, key=lambda p: float(p["tempC"]))
    if len(pts) != 4:
        raise ValueError("curve needs exactly 4 points")
    out, lo_t, lo_p = [], 20, 5
    for i, p in enumerate(pts):
        t = int(round(min(100 - (3 - i), max(lo_t, float(p["tempC"])))))
        pct = int(round(min(100, max(lo_p, float(p["percent"])))))
        out.append({"label": CURVE_LABELS[i], "tempC": t, "percent": pct})
        lo_t, lo_p = t + 1, pct
    return out


class Daemon:
    def __init__(self, fc, profile_path):
        self.fc = fc
        self.profile_path = profile_path
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.log = collections.deque(maxlen=80)
        self.applied = None          # {name: byte} we last wrote; None = BIOS in control
        self.last_write = 0.0
        self.last_rpm = {}
        self.bad = 0
        self.panic = False
        self.target_pct = None
        self.status = {}
        self.locate = {}             # {name: until (epoch s)}
        self.nvsmi = shutil.which("nvidia-smi")
        self.by_name = {c["name"]: c for c in fc.channels}
        names = [c["name"] for c in fc.channels]
        self.profile = {"mode": "curve", "manual": {n: 30 for n in names},
                        "curve": sanitize_points(fc.cfg["curve"]["points"]),
                        "hysteresisC": float(fc.cfg["curve"]["hysteresisC"])}
        try:
            with open(profile_path) as f:
                saved = json.load(f)
            if saved.get("mode") in MODES:
                self.profile["mode"] = saved["mode"]
            for n, v in (saved.get("manual") or {}).items():
                if n in self.profile["manual"]:
                    self.profile["manual"][n] = int(min(100, max(5, v)))
            if saved.get("curve"):
                self.profile["curve"] = sanitize_points(saved["curve"])
            if saved.get("hysteresisC") is not None:
                self.profile["hysteresisC"] = float(min(10, max(0, saved["hysteresisC"])))
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as e:
            self._log(f"Ignored unreadable profile: {e}")
        self._push_curve()
        self._log(f"Started in {self.profile['mode']} mode")
        gpu = self._read_gpu()
        if gpu:
            self._log(f"GPU: {gpu['name']} (monitor only; its fan is controlled by the card)")
        if fc.cchannels:
            self._log("Chassis fans: NCT7491 found; " + ", ".join(
                f"{c['name']} floor 0x{c['biosByte']:02X}-0x{c['maxByte']:02X}" for c in fc.cchannels))
        elif fc.chassis and fc.nct_note:
            self._log(f"Chassis fans monitor-only: {fc.nct_note}")
        if fc.chassis and not fc.nct and not fc.wmi.read():
            self._log("Chassis fans hidden: the hp_wmi_sensors driver is not loaded (modprobe hp_wmi_sensors)")

    def _read_gpu(self):
        return read_nvidia(self.nvsmi) if self.nvsmi else None

    # helpers
    def _log(self, msg):
        line = f"{datetime.now():%H:%M:%S}  {msg}"
        self.log.append(line)
        print(line, flush=True)

    def _push_curve(self):
        self.fc.cfg["curve"]["points"] = self.profile["curve"]
        self.fc.cfg["curve"]["hysteresisC"] = self.profile["hysteresisC"]

    def _save_profile(self):
        os.makedirs(os.path.dirname(self.profile_path), exist_ok=True)
        tmp = self.profile_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.profile, f, indent=2)
        os.replace(tmp, self.profile_path)

    # API actions (called from HTTP threads)
    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        with self.lock:
            if mode != self.profile["mode"]:
                self.profile["mode"] = mode
                self.fc.effective = 0.0
                self._save_profile()
                self._log({"bios": "BIOS Auto mode", "manual": "Manual mode", "curve": "Curve mode"}[mode])
        self.wake.set()

    def set_manual(self, values):
        with self.lock:
            for n, v in values.items():
                if n not in self.profile["manual"]:
                    raise ValueError(f"unknown fan {n}")
                self.profile["manual"][n] = int(min(100, max(5, float(v))))
            self._save_profile()
            self._log("Manual speeds: " + ", ".join(f"{n} {v}%" for n, v in self.profile["manual"].items()))
        self.wake.set()

    def set_curve(self, points, hysteresis=None):
        pts = sanitize_points(points)
        with self.lock:
            self.profile["curve"] = pts
            if hysteresis is not None:
                self.profile["hysteresisC"] = float(min(10, max(0, float(hysteresis))))
            self._push_curve()
            self._save_profile()
            self._log("Curve: " + ", ".join(f"{p['tempC']}C {p['percent']}%" for p in pts))
        self.wake.set()

    def locate_fan(self, name):
        if name not in self.by_name:
            raise ValueError(f"unknown fan {name}")
        with self.lock:
            self.locate = {name: time.time() + LOCATE_S}  # one fan at a time
        self._log(f"Locate {name}: full speed for {LOCATE_S} s")
        self.wake.set()

    def get_status(self):
        with self.lock:
            s = dict(self.status)
            now = time.time()
            s["locate"] = {n: round(u - now, 1) for n, u in self.locate.items() if u > now}
            s["mode"] = self.profile["mode"]
            s["manual"] = dict(self.profile["manual"])
            s["curve"] = {"points": [dict(p) for p in self.profile["curve"]],
                          "hysteresisC": self.profile["hysteresisC"],
                          "panicTempC": self.fc.cfg["curve"]["panicTempC"]}
            s["log"] = list(self.log)
            s["host"] = {"name": socket.gethostname(), "urls": getattr(self, "urls", [])}
            return s

    # control loop
    def _apply(self, targets, now):
        fc = self.fc
        if targets is None:
            if self.applied is not None:
                fc.restore()
                self.applied, self.last_write = None, now
            return
        if self.applied is None:
            fc.save_snapshot()
        current = {}
        for c in fc.channels:
            try:
                current[c["name"]] = fc.pwm_byte(c)
            except OSError:
                if not fc.is_nct(c):
                    raise
                current[c["name"]] = None   # mailbox hiccup: rewrite it; the chip fans are written first anyway
        drift = [n for n, b in targets.items() if current.get(n) != b]
        if targets != self.applied or drift:
            if targets == self.applied:
                self._log(f"{', '.join(drift)} changed by BIOS; re-applied")
            fc.set_bytes(targets)
            self.applied, self.last_write = dict(targets), now

    def tick(self):
        fc, now = self.fc, time.time()
        temps = [{"name": t["name"], "c": fc.temp_c(t), "curve": bool(t.get("useForCurve"))} for t in fc.temps]
        cpu = max([t["c"] for t in temps if t["curve"]] or [0])
        with self.lock:
            mode, manual = self.profile["mode"], dict(self.profile["manual"])
        panic_t = fc.cfg["curve"]["panicTempC"]

        if cpu <= 0:
            self.bad += 1
        else:
            self.bad = 0
        if 0 < self.bad < 3:
            pass  # one or two bad reads: keep current output
        else:
            targets, pct = None, None
            if cpu <= 0:
                if self.applied is not None:
                    self._log("Lost CPU temperature reading; BIOS in control until it returns")
            elif cpu >= panic_t:
                pct = 100
                targets = {c["name"]: fc.to_byte(c, 100) for c in fc.channels}
            elif mode == "manual":
                targets = {c["name"]: fc.to_byte(c, manual.get(c["name"], 30)) for c in fc.channels}
            elif mode == "curve":
                pct = fc.curve_percent(cpu)
                targets = {c["name"]: fc.to_byte(c, pct) for c in fc.channels}
            if (cpu >= panic_t) != self.panic:
                self.panic = cpu >= panic_t
                self._log(f"CPU {cpu} C: all fans to 100%" if self.panic else f"CPU {cpu} C: back to {mode} mode")
            if mode == "curve" and pct is not None and pct != self.target_pct:
                self._log(f"CPU max {cpu} C -> {pct}%")
            self.target_pct = pct
            with self.lock:
                self.locate = {n: u for n, u in self.locate.items() if u > now}
                locating = list(self.locate)
            if locating and cpu > 0 and not self.panic:
                # In BIOS mode only the located fan is written; restore() puts it back afterwards.
                targets = dict(targets or {})
                for n in locating:
                    targets[n] = fc.to_byte(self.by_name[n], 100)
            self._apply(targets, now)

        # rpm: the BIOS WMI sensors when available (no dropout after a PWM change), else the chip's tach
        wmi = fc.wmi.read()
        fans = []
        for c in fc.main:
            n, b = c["name"], fc.pwm_byte(c)
            w = wmi.get(c.get("wmiLabel"))
            if w is not None:
                rpm, settling = w, False
            else:
                raw = fc.rpm(c) or 0
                # the chip's tach reads 0 for ~10-15 s after a PWM change: show the last good value meanwhile
                settling = raw == 0 and now - self.last_write < RPM_SETTLE_S and self.last_rpm.get(n, 0) > 0
                if raw > 0:
                    self.last_rpm[n] = raw
                rpm = self.last_rpm.get(n, 0) if settling else raw
            fans.append({"name": n, "rpm": rpm, "settling": settling, "byte": b, "percent": fc.to_percent(c, b)})
        # chassis fans: rpm from the BIOS WMI sensors, else the NCT7491 tachs; duty and floor from the NCT7491
        cchan = []
        for c in fc.cchannels:
            try:
                b = fc.pwm_byte(c)
                cchan.append({"name": c["name"], "fans": c.get("fans", []), "byte": b, "biosByte": c["biosByte"],
                              "percent": fc.to_percent(c, b), "duty": fc.chassis_duty(c)})
            except OSError:
                cchan.append({"name": c["name"], "fans": c.get("fans", []), "byte": None, "biosByte": c["biosByte"],
                              "percent": None, "duty": None})
        chassis = []
        if wmi or fc.nct:
            for f in fc.chassis:
                rpm = wmi.get(f["wmiLabel"]) if wmi else None
                if not wmi:
                    try:
                        rpm = fc.chassis_rpm(f)
                    except OSError:
                        rpm = None
                chassis.append({"name": f["name"], "label": f["wmiLabel"], "rpm": rpm,
                                "channel": f.get("channel") if fc.cchannels else None})
        gpu = self._read_gpu()
        with self.lock:
            self.status = {"time": datetime.now().isoformat(timespec="seconds"), "temps": temps, "cpuMax": cpu,
                           "effectiveTemp": fc.effective, "targetPercent": self.target_pct, "panic": self.panic,
                           "biosControl": self.applied is None, "fans": fans, "chassisFans": chassis,
                           "chassisChannels": cchan, "chassisControl": bool(fc.cchannels),
                           "chassisNote": fc.nct_note,
                           "rpmSource": "bios-wmi" if wmi else "chip", "gpu": gpu}

    def run(self, bind, port, html_path, password=None):
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _authorized(self):
                """Optional HTTP Basic auth; any user name, the password must match."""
                if not password:
                    return True
                h = self.headers.get("Authorization", "")
                if h.startswith("Basic "):
                    try:
                        _, _, given = base64.b64decode(h[6:]).decode("utf-8").partition(":")
                        if hmac.compare_digest(given.encode(), password.encode()):
                            return True
                    except (ValueError, UnicodeDecodeError):
                        pass
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="Z840 Fan Control", charset="UTF-8"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False

            def _send(self, code, body, ctype):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _json(self, obj, code=200):
                self._send(code, json.dumps(obj).encode(), "application/json")

            def do_GET(self):
                if not self._authorized():
                    return
                path = self.path.split("?")[0]
                if path in ("/", "/index.html"):
                    with open(html_path, "rb") as f:
                        self._send(200, f.read(), "text/html; charset=utf-8")
                elif path == "/api/status":
                    self._json(daemon.get_status())
                else:
                    self._json({"error": "not found"}, 404)

            def do_POST(self):
                if not self._authorized():
                    return
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 65536:
                        raise ValueError("request too large")
                    body = json.loads(self.rfile.read(n) or b"{}")
                    path = self.path.split("?")[0]
                    if path == "/api/mode":
                        daemon.set_mode(body.get("mode"))
                    elif path == "/api/manual":
                        daemon.set_manual(body.get("values") or {})
                    elif path == "/api/curve":
                        daemon.set_curve(body.get("points") or [], body.get("hysteresisC"))
                    elif path == "/api/locate":
                        daemon.locate_fan(body.get("fan"))
                    else:
                        return self._json({"error": "not found"}, 404)
                    time.sleep(0.3)  # let the loop apply it so the reply shows the new state
                    self._json(daemon.get_status())
                except (ValueError, KeyError, TypeError) as e:
                    self._json({"error": str(e)}, 400)

        srv = ThreadingHTTPServer((bind, port), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.urls = dashboard_urls(bind, port)
        for u in self.urls:
            self._log(f"Dashboard on {u}" + (" (password protected)" if password else ""))
        poll = float(self.fc.cfg["curve"].get("pollSeconds", 2))
        last_err, last_err_t = None, 0.0
        try:
            while True:
                try:
                    self.tick()
                except OSError as e:
                    if str(e) != last_err or time.time() - last_err_t > 60:   # don't flood the log
                        self._log(f"Hardware read/write error: {e}")
                        last_err, last_err_t = str(e), time.time()
                self.wake.wait(poll)
                self.wake.clear()
        finally:
            srv.shutdown()
            self.fc.restore()


# ---------------------------------------------------------------- CLI
def check_machine(force):
    try:
        with open("/sys/class/dmi/id/product_name") as f:
            model = f.read().strip()
    except OSError:
        model = "?"
    if "Z840" not in model.upper() and not force:
        sys.exit(f"This is not an HP Z840 ('{model}'). Refusing to touch hardware ports (--force overrides).")


def _sigterm(signum, frame):
    raise SystemExit(0)  # unwinds into the curve loop's finally -> restore


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--map", default=DEFAULT_MAP)
    ap.add_argument("--force", action="store_true", help="skip the Z840 model check")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    s = sub.add_parser("set")
    s.add_argument("channel", help="channel name from the map, or 'all'")
    s.add_argument("percent", type=int, choices=range(5, 101), metavar="PERCENT(5-100)")
    sub.add_parser("curve")
    sub.add_parser("restore")
    i = sub.add_parser("identify", help="briefly raise each candidate PWM register to see which fan it drives")
    i.add_argument("--byte", type=lambda s: int(s, 0), default=0x40, help="test PWM byte (default 0x40)")
    i.add_argument("--hold", type=int, default=8, help="seconds to hold each test value")
    sv = sub.add_parser("serve", help="run the control loop and web dashboard")
    sv.add_argument("--bind", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8840)
    sv.add_argument("--password-file", default=PASSWORD_FILE,
                    help=f"if this file exists and is not empty, the dashboard asks for its password (default {PASSWORD_FILE})")
    a = ap.parse_args()

    if os.geteuid() != 0:
        sys.exit("Run as root (sudo).")
    check_machine(a.force)
    with open(a.map) as f:
        cfg = json.load(f)
    fc = FanControl(cfg, Hwm(hx(cfg.get("base", "0x800"))))

    if a.cmd == "status":
        fc.status()
    elif a.cmd == "set":
        fc.require_writes()
        targets = fc.channels if a.channel.lower() == "all" else \
            [c for c in fc.channels if c["name"].lower() == a.channel.lower()]
        if not targets:
            sys.exit(f"Unknown channel '{a.channel}'. Known: {', '.join(c['name'] for c in fc.channels)}")
        fc.save_snapshot()
        fc.set_channels(targets, a.percent)
        print(f"Set {', '.join(c['name'] for c in targets)} to {a.percent}%. "
              "Fans stay here until 'restore' or reboot.")
        fc.status()
    elif a.cmd == "curve":
        fc.require_writes()
        signal.signal(signal.SIGTERM, _sigterm)
        signal.signal(signal.SIGHUP, _sigterm)
        try:
            sys.exit(fc.run_curve())
        except KeyboardInterrupt:
            sys.exit(0)
    elif a.cmd == "restore":
        fc.restore()
        fc.status()
    elif a.cmd == "serve":
        fc.require_writes()
        signal.signal(signal.SIGTERM, _sigterm)
        signal.signal(signal.SIGHUP, _sigterm)
        here = os.path.dirname(os.path.abspath(__file__))
        password = None
        try:
            with open(a.password_file) as f:
                password = f.read().strip() or None
        except FileNotFoundError:
            pass
        try:
            Daemon(fc, os.path.join(STATE_DIR, "profile.json")).run(
                a.bind, a.port, os.path.join(here, "z840-ui.html"), password)
        except KeyboardInterrupt:
            sys.exit(0)
    elif a.cmd == "identify":
        if not 0x10 <= a.byte <= 0xFF:
            sys.exit("--byte must be between 0x10 and 0xFF.")
        signal.signal(signal.SIGTERM, _sigterm)
        signal.signal(signal.SIGHUP, _sigterm)
        try:
            fc.identify(a.byte, a.hold, outdir=os.path.join(os.path.dirname(os.path.abspath(__file__)), "probe-output"))
        except KeyboardInterrupt:
            sys.exit(1)


if __name__ == "__main__":
    main()
