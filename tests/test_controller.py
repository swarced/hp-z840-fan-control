"""Controller logic against a simulated chip: scaling, curve + hysteresis, snapshot/restore, emergency, BIOS override, lost sensor."""
import sys, types, json, os, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.modules["fcntl"] = types.SimpleNamespace(flock=lambda *a: None, LOCK_EX=1, LOCK_UN=2)
sys.path.insert(0, ROOT)
import z840_fan as zf

class FakeChip(zf.Hwm):
    """Simulated NPCD379H: 16 pages, page port at base+0xFF, records writes while unlocked.
    With nct={reg: value} it also emulates the EC SMBus mailbox (page 0 0xE5-0xF0) to an NCT7491 at 0x2E."""
    def __init__(self, base=0x800, nct=None, stuck=()):
        self.base, self.page_port = base, base + 0xFF
        self.mem = {p: bytearray(0xFF) for p in range(16)}
        self.page = 0
        self.mem[0][0x04] = 0x01
        self.log = []
        self.nct, self.stuck, self.nct_log = nct, set(stuck), []
    def _locked(self, fn): return fn()
    def _in(self, port):
        if port == self.page_port: return self.page
        if getattr(self, "busy", False) and self.page == 0 and port - self.base == 0xF0: return 1
        return self.mem[self.page][port - self.base]
    def _out(self, port, val):
        if port == self.page_port: self.page = val & 0x0F; return
        off = port - self.base
        if self.page == 0 and 0xE5 <= off <= 0xF0:          # EC mailbox: no unlock bracket
            self.mem[0][off] = val
            if off == 0xF0 and val & 1:
                m = self.mem[0]
                if self.nct is not None and m[0xE5] == 0x2E:
                    if m[0xE6] == 1:
                        m[0xE8] = self.nct.get(m[0xE8], 0)
                    elif m[0xE9] not in self.stuck:
                        self.nct[m[0xE9]] = m[0xE8]
                        self.nct_log.append((m[0xE9], m[0xE8]))
                m[0xF0] = 0
            return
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
# ---- chassis fans on the NCT7491 behind the EC mailbox
assert fc.cchannels == [] and "no NCT7491" in fc.nct_note, fc.nct_note   # plain chip: no mailbox device

def nct_regs(over=None):
    r = {0x3E: 0x1A, 0x1D: 0x91, 0x40: 0x85,
         0x64: 0x4C, 0x65: 0x59, 0x66: 0x33, 0x38: 0xD8, 0x39: 0xD8, 0x3A: 0xCC,
         0x30: 0x4C, 0x31: 0x59, 0x32: 0x33,
         0x28: 0xD6, 0x29: 0x13, 0x2A: 0xB6, 0x2B: 0x10, 0x2C: 0xFA, 0x2D: 0x1B, 0x2E: 0x72, 0x2F: 0x1C}
    r.update(over or {})
    return r

def chassis_setup(state, **kw):
    ch = FakeChip(nct=kw.pop("nct", None) or nct_regs(), stuck=kw.pop("stuck", ()))
    ch.mem[0][0x50], ch.mem[0][0x51], ch.mem[0][0x54] = 45, 60, 25
    for off, v in [(0x98, 0x25), (0x99, 0x25), (0x9A, 0x2C), (0x9C, 0x23), (0x9D, 0x25)]: ch.mem[1][off] = v
    ch.page = 5
    f = zf.FanControl(json.loads(json.dumps(cfg)), ch, state_dir=state)
    f.wmi = zf.WmiFans(root=tempfile.mkdtemp())       # no hp_wmi_sensors
    return ch, f

d2 = tempfile.mkdtemp()
ch, fc2 = chassis_setup(d2)
assert [c["name"] for c in fc2.cchannels] == ["Rear1", "Rear2", "Front"], fc2.nct_note
assert len(fc2.channels) == len(fc2.main) + 3 and ch.page == 5, "page not restored after mailbox use"
rear1, rear2, front = fc2.cchannels
assert fc2.to_byte(rear1, 5) == 0x4C and fc2.to_byte(rear1, 100) == 0xD8 and fc2.to_byte(front, 100) == 0xCC
assert fc2.chassis_rpm(fc2.chassis[0]) == 4680000 // 0x13D6 and fc2.chassis_duty(front) == 20
fc2.status()

# set all 50 %: chip PWMs in their bracket, chassis floors raised through the mailbox
fc2.save_snapshot()
fc2.set_channels(fc2.channels, 50)
assert ch.nct[0x64] == fc2.to_byte(rear1, 50) and ch.nct[0x66] == fc2.to_byte(front, 50), ch.nct_log
assert ch.mem[1][0x98] == fc2.to_byte(fc2.main[0], 50) and ch.mem[0][0x04] & 1 and ch.page == 5
assert {r for r, _ in ch.nct_log} <= {0x64, 0x65, 0x66}, "wrote outside PWMmin"
# raise-only: a byte under the BIOS floor is clamped up, over the chip's max clamped down
fc2.set_bytes({"Rear1": 0x10, "Front": 0xFF})
assert ch.nct[0x64] == 0x4C and ch.nct[0x66] == 0xCC
# snapshot has both parts; restore puts the floors back
snap = json.load(open(os.path.join(d2, "bios-snapshot.json")))
assert snap["chassis"] == {"Rear1": 0x4C, "Rear2": 0x59, "Front": 0x33} and snap["pwm"]["CPU0"] == 0x25, snap
assert snap["regs"]["1:0x98"] == 0x25 and len(snap["regs"]) == len({fc2._reg_key(c) for c in fc2.main}), snap
fc2.set_channels(fc2.cchannels, 80)
fc2.restore()
assert (ch.nct[0x64], ch.nct[0x65], ch.nct[0x66]) == (0x4C, 0x59, 0x33) and ch.mem[1][0x98] == 0x25

# refuses any register other than PWMmin; a write that does not stick raises
try: fc2.nct.write(0x40, 0x84); assert False, "wrote Config1"
except ValueError: pass
ch.stuck.add(0x65)
try: fc2.set_channels([rear2], 90); assert False, "unverified write accepted"
except OSError: pass
ch.stuck.clear()

# restart after a crash with raised floors: the BIOS floor comes from the snapshot, not the chip
ch.nct[0x64] = 0x90
_, fc3 = chassis_setup(d2, nct=dict(ch.nct))
assert fc3.cchannels[0]["biosByte"] == 0x4C
# an older snapshot without the chassis part gets it added, the chip part is kept
d3 = tempfile.mkdtemp()
json.dump({"pwm": {"CPU0": 0x11}, "coupling": None}, open(os.path.join(d3, "bios-snapshot.json"), "w"))
_, fc4 = chassis_setup(d3)
fc4.save_snapshot()
snap = json.load(open(os.path.join(d3, "bios-snapshot.json")))
assert snap["pwm"] == {"CPU0": 0x11} and snap["chassis"]["Front"] == 0x33, snap

# restore matches by register, so a channel renamed in the map still gets its BIOS value back
d5 = tempfile.mkdtemp()
json.dump({"pwm": {"OldName": 0x21}, "regs": {"1:0x98": 0x21}, "coupling": None}, open(os.path.join(d5, "bios-snapshot.json"), "w"))
ch5, fc7 = chassis_setup(d5)
ch5.mem[1][0x98] = 0x60
fc7.restore()
assert ch5.mem[1][0x98] == 0x21 and ch5.mem[1][0x99] == 0x25, "renamed channel not restored by register"
# locked or stopped chip -> monitor only
_, fc5 = chassis_setup(tempfile.mkdtemp(), nct=nct_regs({0x40: 0x87}))
assert fc5.cchannels == [] and "locked" in fc5.nct_note
_, fc6 = chassis_setup(tempfile.mkdtemp(), nct=nct_regs({0x40: 0x84}))
assert fc6.cchannels == [] and "START" in fc6.nct_note

# daemon: manual floor, rpm from the NCT7491 tachs, emergency, BIOS mode
ch, fc2 = chassis_setup(tempfile.mkdtemp())
dm2 = zf.Daemon(fc2, os.path.join(d2, "profile2.json"))
assert "Rear1" in dm2.profile["manual"] and "Front" in dm2.profile["manual"]
dm2.set_mode("manual"); dm2.set_manual({"Rear1": 70, "Front": 5})
dm2.tick()
st = dm2.get_status()
cc = {c["name"]: c for c in st["chassisChannels"]}
assert st["chassisControl"] and ch.nct[0x64] == fc2.to_byte(fc2.cchannels[0], 70) and cc["Rear1"]["percent"] == 70, cc
assert ch.nct[0x66] == 0x33 and cc["Front"]["byte"] == 0x33
cf = {f["name"]: f for f in st["chassisFans"]}
assert cf["Rear1"]["rpm"] == 4680000 // 0x13D6 and cf["Front2"]["channel"] == "Front", cf
dm2.locate_fan("Front"); dm2.tick()
assert ch.nct[0x66] == 0xCC
ch.mem[0][0x51] = 95; dm2.locate = {}; dm2.tick()
assert (ch.nct[0x64], ch.nct[0x65], ch.nct[0x66]) == (0xD8, 0xD8, 0xCC), "emergency must max the floors"
ch.mem[0][0x51] = 60
dm2.set_mode("bios"); dm2.tick()
assert (ch.nct[0x64], ch.nct[0x65], ch.nct[0x66]) == (0x4C, 0x59, 0x33) and dm2.get_status()["biosControl"]

# mailbox stuck busy during an emergency: the CPU/memory fans must still go to 100 %
dm2.set_mode("curve"); ch.mem[0][0x51] = 95; ch.busy = True
try:
    dm2.tick(); assert False, "expected the mailbox error to surface"
except OSError:
    pass
assert ch.mem[1][0x98] == 0x80 and ch.mem[1][0x99] == 0x80, "chip fans not at 100 % with a broken mailbox"
ch.busy = False; ch.mem[0][0x51] = 60

print("ALL TESTS PASSED")
