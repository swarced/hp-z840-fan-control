"""identify against a simulated Z840 built from a real register dump, including a register the EC refuses."""
import sys, types, json, os, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.modules["fcntl"] = types.SimpleNamespace(flock=lambda *a: None, LOCK_EX=1, LOCK_UN=2)
root = ROOT
sys.path.insert(0, root)
import z840_fan as zf
zf.time.sleep = lambda s: None

snap = json.load(open(os.path.join(root, "tests", "data", "z840-snapshot.json")))
# pwm reg -> tach lo offset (made-up wiring for the simulation); 0x9B is overwritten by the "EC"
WIRING = {0x98: 0x72, 0x99: 0x70, 0x9A: 0x64, 0x9B: 0x66, 0x9C: 0x6A, 0x9D: 0x68}

class Chip(zf.Hwm):
    def __init__(self):
        self.base, self.page_port = 0x800, 0x8FF
        self.mem = {p: bytearray(0xFF) for p in range(16)}
        for p, h in snap["pages"].items():
            self.mem[int(p)][:] = bytes.fromhex(h)
        self.orig = bytes(self.mem[1])
        self.page = 0
        self.writes = 0
    def _locked(self, fn): return fn()
    def _in(self, port):
        if port == self.page_port: return self.page
        off = port - self.base
        if self.page == 1 and off == 0x9B:
            return self.orig[0x9B]  # EC keeps forcing it back
        if self.page == 0:
            for pwm, lo in WIRING.items():
                if off in (lo, lo + 1):
                    rpm = 600 + (self.mem[1][pwm] - 0x10) * 25
                    return rpm & 0xFF if off == lo else rpm >> 8
        return self.mem[self.page][off]
    def _out(self, port, val):
        if port == self.page_port: self.page = val & 0x0F; return
        off = port - self.base
        if self.page == 0 and 0xE5 <= off <= 0xF0:
            self.mem[0][off] = val if off != 0xF0 else 0   # EC mailbox, no device behind it here
            return
        if not (self.page == 0 and off == 0x04):
            assert self.mem[0][0x04] & 1 == 0, "write while locked"
            assert self.page == 1 and 0x98 <= off <= 0x9D, f"unexpected write p{self.page}:{off:02X}"
            self.writes += 1
            if off == 0x9B:
                return  # EC ignores host writes to this one
        self.mem[self.page][off] = val

cfg = json.load(open(os.path.join(root, "z840-map.json")))
chip = Chip()
fc = zf.FanControl(cfg, chip, state_dir=tempfile.mkdtemp())
fc.status()
print()
res = fc.identify(0x40, hold=3, settle=0, outdir=tempfile.mkdtemp())
by = {r["register"]: r for r in res}
assert by["0x98"]["fan"] == "CPU0" and by["0x99"]["fan"] == "CPU1" and by["0x9A"]["fan"] == "Mem1"
assert by["0x9C"]["fan"] == "Mem4" and by["0x9D"]["fan"] == "Mem3"
assert by["0x9B"]["fan"] is None and not by["0x9B"]["heldByChip"]
assert bytes(chip.mem[1]) == chip.orig, "page 1 not restored exactly"
assert chip.mem[0][0x04] & 1 == 1
print("IDENTIFY TEST PASSED")
