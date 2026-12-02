"""Controller logic against a simulated chip: scaling, curve + hysteresis, snapshot/restore, emergency, BIOS override, lost sensor."""
import sys, types, json, os, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.modules["fcntl"] = types.SimpleNamespace(flock=lambda *a: None, LOCK_EX=1, LOCK_UN=2)
sys.path.insert(0, ROOT)
import z840_fan as zf

class FakeChip(zf.Hwm):
    """Simulated NPCD379H: 16 pages, page port at base+0xFF, records writes while unlocked."""
    def __init__(self, base=0x800):
        self.base, self.page_port = base, base + 0xFF
        self.mem = {p: bytearray(0xFF) for p in range(16)}
        self.page = 0
        self.mem[0][0x04] = 0x01
        self.log = []
    def _locked(self, fn): return fn()
    def _in(self, port):
        if port == self.page_port: return self.page
        return self.mem[self.page][port - self.base]
    def _out(self, port, val):
        if port == self.page_port: self.page = val & 0x0F; return
        off = port - self.base
        if not (self.page == 0 and off == 0x04):
            assert self.mem[0][0x04] & 1 == 0, f"write to p{self.page}:{off:02X} while locked"
        self.mem[self.page][off] = val
        self.log.append((self.page, off, val))

cfg = json.load(open(os.path.join(ROOT, "z840-map.json")))
cfg["writesEnabled"] = True
cfg["curve"]["points"] = [{"tempC": 38, "percent": 15}, {"tempC": 55, "percent": 32},
                          {"tempC": 70, "percent": 62}, {"tempC": 82, "percent": 100}]
cfg["coupling"]["offset"] = "0xA9"
for t, off in zip(cfg["temperatures"], ["0x50", "0x51", "0x54"]): t["offset"] = off
for c, (p, r) in zip(cfg["channels"], [("0x98", "0x72"), ("0x99", "0x74"), ("0x9A", "0x64"), ("0x9C", "0x6A"), ("0x9D", "0x6E")]):
    c["pwmOffset"], c["rpmOffset"] = p, r

chip = FakeChip()
chip.mem[0][0x50], chip.mem[0][0x51], chip.mem[0][0x54] = 45, 60, 25
chip.mem[0][0x72], chip.mem[0][0x73] = 0xB0, 0x04          # 1200 rpm
chip.mem[1][0xA9] = 0x03
for off, v in [(0x98, 0x25), (0x99, 0x25), (0x9A, 0x2C), (0x9C, 0x23), (0x9D, 0x25)]: chip.mem[1][off] = v
chip.page = 3

d = tempfile.mkdtemp()
fc = zf.FanControl(cfg, chip, state_dir=d)
fc.status()
assert chip.page == 3, "page not restored after reads"

# scaling
c0 = fc.channels[0]
assert fc.to_byte(c0, 5) == 0x0D and fc.to_byte(c0, 100) == 0x80 and fc.to_byte(c0, 1) == 0x0D
assert fc.to_byte(dict(c0, maxByte="0xCC"), 100) == 0xCC

# curve + hysteresis
assert fc.curve_percent(30) == 15
assert fc.curve_percent(70) == 62
assert fc.curve_percent(69) == 62, "should hold within hysteresis"
assert fc.curve_percent(67) == 56, "should drop after >2C fall"
assert fc.curve_percent(95) == 100
fc.effective = 0

# one curve tick at max(45,60)=60C, then restore via finally
fc.run_curve(once=True)
snap = json.load(open(os.path.join(d, "bios-snapshot.json")))
assert snap["coupling"] == 3 and snap["pwm"][c0["name"]] == 0x25, snap
assert chip.mem[1][0xA9] == 0x03, "coupling not restored"
assert chip.mem[1][0x98] == 0x25 and chip.mem[1][0x9A] == 0x2C, "PWM not restored"
assert chip.mem[0][0x04] & 1 == 1, "left unlocked"
assert chip.page == 3
pct60 = fc.curve_percent(60)
assert (1, 0xA9, 0x00) in chip.log and (1, 0x98, fc.to_byte(c0, pct60)) in chip.log, chip.log

# panic
chip.log.clear(); chip.mem[0][0x51] = 92; fc.effective = 0
fc.run_curve(once=True)
assert (1, 0x98, 0x80) in chip.log

# BIOS overwrites a PWM byte mid-curve -> curve re-applies it on the next poll
chip.mem[0][0x51] = 60; fc.effective = 0
ticks = {"n": 0}
def fake_sleep(s):
    ticks["n"] += 1
    if ticks["n"] == 1:
        chip.mem[1][0x98] = 0x10          # "BIOS" writes its own value
    elif ticks["n"] == 2:
        assert chip.mem[1][0x98] == fc.to_byte(c0, fc.curve_percent(60)), "not re-applied"
        chip.mem[0][0x50] = chip.mem[0][0x51] = 0   # then lose the sensor to end the loop
zf.time.sleep = fake_sleep
assert fc.run_curve() == 1

# lost sensor -> returns 1 and restores
chip.mem[0][0x50] = chip.mem[0][0x51] = 0
zf.time.sleep = lambda s: None
assert fc.run_curve() == 1 and chip.mem[1][0xA9] == 0x03

# BIOS WMI sensors (hp_wmi_sensors): fake sysfs tree with one unrelated hwmon and the HP one
sysfs = tempfile.mkdtemp()
def hwmon(n, name, fans):
    p = os.path.join(sysfs, f"hwmon{n}"); os.makedirs(p)
    open(os.path.join(p, "name"), "w").write(name + "\n")
    for i, (label, rpm, fault) in enumerate(fans, 1):
        open(os.path.join(p, f"fan{i}_label"), "w").write(label + "\n")
        open(os.path.join(p, f"fan{i}_input"), "w").write(f"{rpm}\n")
        open(os.path.join(p, f"fan{i}_fault"), "w").write(f"{int(fault)}\n")
    return p
hwmon(0, "coretemp", [])
hp = hwmon(1, "hp_wmi_sensors", [("CPU0 Fan", 1777, False), ("Rear Chassis Fan0", 924, False),
                                 ("Front Chassis Fan1", 0, True)])
fc.wmi = zf.WmiFans(root=sysfs)
assert fc.wmi.read() == {"CPU0 Fan": 1777, "Rear Chassis Fan0": 924, "Front Chassis Fan1": None}
fc.status()

chip.mem[0][0x50], chip.mem[0][0x51] = 45, 60
dm = zf.Daemon(fc, os.path.join(d, "profile.json"))
dm.tick()
st = dm.get_status()
f0 = next(f for f in st["fans"] if f["name"] == c0["name"])
assert st["rpmSource"] == "bios-wmi" and f0["rpm"] == 1777 and not f0["settling"], f0
ch = {f["name"]: f["rpm"] for f in st["chassisFans"]}
assert ch["Rear1"] == 924 and ch["Front2"] is None and ch["Rear2"] is None, ch

# driver unloaded -> chip tach, no chassis fans
open(os.path.join(hp, "name"), "w").write("gone\n")
dm.tick()
st = dm.get_status()
f0 = next(f for f in st["fans"] if f["name"] == c0["name"])
assert st["rpmSource"] == "chip" and st["chassisFans"] == [] and f0["rpm"] == 1200, (st["rpmSource"], f0)
print("ALL TESTS PASSED")
