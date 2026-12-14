"""A PowerPC (64 bit, big endian) simulator for whole functions of the emulator, compiled C of the PS3 toolchain.

It covers the integer, load/store, rotate, branch and floating point instructions those functions use and raises on any
other. Calls are resolved by the caller: `calls` maps an address to a Python stand-in, and `real` decides which others
run as the emulator's own code. Memory is a byte dict over the ELF image, so constants and TOC slots read as in the file.
"""
from __future__ import annotations

import struct
from collections.abc import Callable
from dataclasses import dataclass, field

import ps1_netemu_patch as P

M64, M32 = (1 << 64) - 1, (1 << 32) - 1


def s16(x: int) -> int:
    x &= 0xFFFF
    return x - 0x10000 if x & 0x8000 else x


def s32(x: int) -> int:
    x &= M32
    return x - (1 << 32) if x & 0x80000000 else x


def s64(x: int) -> int:
    x &= M64
    return x - (1 << 64) if x & (1 << 63) else x


def rotl64(x: int, n: int) -> int:
    x &= M64
    n &= 63
    return ((x << n) | (x >> (64 - n))) & M64 if n else x


def mask64(mb: int, me: int) -> int:
    m = 0
    i = mb
    while True:
        m |= 1 << (63 - i)
        if i == me:
            break
        i = (i + 1) & 63
    return m


def f32(x: float) -> float:
    try:
        return struct.unpack(">f", struct.pack(">f", x))[0]
    except OverflowError:
        return float("inf") if x > 0 else float("-inf")


@dataclass
class Ppc:
    """Registers, memory and the instruction loop."""

    elf: bytes
    r: list[int] = field(default_factory=lambda: [0] * 32)
    f: list[float] = field(default_factory=lambda: [0.0] * 32)
    cr: list[list[int]] = field(default_factory=lambda: [[0, 0, 0, 0] for _ in range(8)])  # lt gt eq so
    lr: int = 0
    ca: int = 0
    ctr: int = 0
    mem: dict[int, int] = field(default_factory=dict)
    calls: dict[int, Callable[[Ppc], None]] = field(default_factory=dict)
    real: Callable[[int], bool] = lambda t: False  # True: run the code at `t` instead of a stand-in
    default_call: Callable[[Ppc, int], None] | None = None
    steps: int = 0

    # -- memory ---------------------------------------------------------------------------------------------------
    def byte(self, a: int) -> int:
        a &= M64
        if a in self.mem:
            return self.mem[a]
        try:
            return self.elf[P._va_to_off(self.elf, a)]
        except ValueError:
            return 0

    def rd(self, a: int, n: int) -> int:
        return int.from_bytes(bytes(self.byte(a + i) for i in range(n)), "big")

    def wr(self, a: int, n: int, v: int) -> None:
        for i, b in enumerate((v & ((1 << (8 * n)) - 1)).to_bytes(n, "big")):
            self.mem[(a + i) & M64] = b

    def code(self, pc: int) -> int:
        return struct.unpack(">I", self.elf[P._va_to_off(self.elf, pc):][:4])[0]

    def ra0(self, ra: int) -> int:
        return 0 if ra == 0 else self.r[ra]

    def setcr(self, field_: int, a: int, b: int) -> None:
        self.cr[field_][:3] = [int(a < b), int(a > b), int(a == b)]

    # -- the loop -------------------------------------------------------------------------------------------------
    def run(self, pc: int, stop: set[int], limit: int = 5_000_000) -> int:
        """Execute from `pc` until it reaches an address in `stop`; returns that address."""
        for _ in range(limit):
            if pc in stop:
                return pc
            self.steps += 1
            pc = self.step(pc)
        raise AssertionError(f"did not stop (last pc {pc:#x})")

    def call(self, target: int, link: int) -> int | None:
        """Handle a branch to `target`: a stand-in (returns the next pc) or None to run the real code."""
        if target in self.calls:
            self.calls[target](self)
        elif not self.real(target) and self.default_call is not None:
            self.default_call(self, target)
        else:
            return None
        for reg in range(4, 13):
            self.r[reg] = 0xDEAD0000 + reg
        return link

    def step(self, pc: int) -> int:
        w = self.code(pc)
        op, rt, ra, rb = w >> 26, (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        d = s16(w)
        nxt = pc + 4
        r = self.r
        if op == 14:  # addi
            r[rt] = (self.ra0(ra) + d) & M64
        elif op == 15:  # addis
            r[rt] = (self.ra0(ra) + (d << 16)) & M64
        elif op == 12 or op == 13:  # addic addic.
            total = (r[ra] & M64) + (d & M64)
            self.ca = int(total > M64)
            r[rt] = total & M64
        elif op == 8:  # subfic
            total = (~r[ra] & M64) + (d & M64) + 1
            self.ca = int(total > M64)
            r[rt] = total & M64
        elif op == 7:  # mulli
            r[rt] = (s64(r[ra]) * d) & M64
        elif op == 24:  # ori
            r[ra] = r[rt] | (w & 0xFFFF)
        elif op == 25:  # oris
            r[ra] = r[rt] | ((w & 0xFFFF) << 16)
        elif op == 26:  # xori
            r[ra] = r[rt] ^ (w & 0xFFFF)
        elif op == 27:  # xoris
            r[ra] = r[rt] ^ ((w & 0xFFFF) << 16)
        elif op in (28, 29):  # andi. andis.
            v = r[rt] & ((w & 0xFFFF) << (16 if op == 29 else 0))
            r[ra] = v
            self.cr[0][:3] = [int(s64(v) < 0), int(s64(v) > 0), int(v == 0)]
        elif op in (32, 33):  # lwz lwzu
            ea = ((self.ra0(ra) if op == 32 else r[ra]) + d) & M64
            r[rt] = self.rd(ea, 4)
            if op == 33:
                r[ra] = ea
        elif op in (34, 35):  # lbz lbzu
            ea = ((self.ra0(ra) if op == 34 else r[ra]) + d) & M64
            r[rt] = self.rd(ea, 1)
            if op == 35:
                r[ra] = ea
        elif op in (40, 41):  # lhz lhzu
            ea = ((self.ra0(ra) if op == 40 else r[ra]) + d) & M64
            r[rt] = self.rd(ea, 2)
            if op == 41:
                r[ra] = ea
        elif op in (42, 43):  # lha lhau
            ea = ((self.ra0(ra) if op == 42 else r[ra]) + d) & M64
            r[rt] = s16(self.rd(ea, 2)) & M64
            if op == 43:
                r[ra] = ea
        elif op in (36, 37):  # stw stwu
            ea = ((self.ra0(ra) if op == 36 else r[ra]) + d) & M64
            self.wr(ea, 4, r[rt])
            if op == 37:
                r[ra] = ea
        elif op in (38, 39):  # stb stbu
            ea = ((self.ra0(ra) if op == 38 else r[ra]) + d) & M64
            self.wr(ea, 1, r[rt])
            if op == 39:
                r[ra] = ea
        elif op in (44, 45):  # sth sthu
            ea = ((self.ra0(ra) if op == 44 else r[ra]) + d) & M64
            self.wr(ea, 2, r[rt])
            if op == 45:
                r[ra] = ea
        elif op == 58:  # ld ldu lwa
            ea = (self.ra0(ra) + s16(w & 0xFFFC)) & M64
            sub = w & 3
            r[rt] = self.rd(ea, 8) if sub == 0 else s32(self.rd(ea, 4)) & M64 if sub == 2 else self._ldu(rt, ra, ea)
        elif op == 62:  # std stdu
            ea = (self.ra0(ra) + s16(w & 0xFFFC)) & M64
            self.wr(ea, 8, r[rt])
            if w & 3 == 1:
                r[ra] = ea
        elif op in (48, 49, 50, 51):  # lfs lfsu lfd lfdu
            ea = ((self.ra0(ra) if op in (48, 50) else r[ra]) + d) & M64
            self.f[rt] = struct.unpack(">f", struct.pack(">I", self.rd(ea, 4)))[0] if op < 50 else \
                struct.unpack(">d", struct.pack(">Q", self.rd(ea, 8)))[0]
            if op in (49, 51):
                r[ra] = ea
        elif op in (52, 53, 54, 55):  # stfs stfsu stfd stfdu
            ea = ((self.ra0(ra) if op in (52, 54) else r[ra]) + d) & M64
            if op < 54:
                self.wr(ea, 4, struct.unpack(">I", struct.pack(">f", f32(self.f[rt])))[0])
            else:
                self.wr(ea, 8, struct.unpack(">Q", struct.pack(">d", self.f[rt]))[0])
            if op in (53, 55):
                r[ra] = ea
        elif op == 10:  # cmplwi
            self.setcr((w >> 23) & 7, r[ra] & M32 if not (w >> 21) & 1 else r[ra], w & 0xFFFF)
        elif op == 11:  # cmpwi / cmpdi
            a = s64(r[ra]) if (w >> 21) & 1 else s32(r[ra])
            self.setcr((w >> 23) & 7, a, d)
        elif op in (21, 23):  # rlwinm rlwnm
            sh = rb if op == 21 else r[rb] & 31
            mb, me = (w >> 6) & 31, (w >> 1) & 31
            x = r[rt] & M32
            r[ra] = rotl64((x << 32) | x, sh) & mask64(mb + 32, me + 32)
            if w & 1:
                self._rc(r[ra])
        elif op == 20:  # rlwimi
            sh, mb, me = rb, (w >> 6) & 31, (w >> 1) & 31
            x = r[rt] & M32
            m = mask64(mb + 32, me + 32)
            r[ra] = (rotl64((x << 32) | x, sh) & m) | (r[ra] & ~m & M64)
        elif op == 30:
            xo = (w >> 2) & 7
            sh = rb | (((w >> 1) & 1) << 5)
            mbe = ((w >> 6) & 31) | (((w >> 5) & 1) << 5)
            if xo == 0:  # rldicl
                r[ra] = rotl64(r[rt], sh) & mask64(mbe, 63)
            elif xo == 1:  # rldicr
                r[ra] = rotl64(r[rt], sh) & mask64(0, mbe)
            elif xo == 2:  # rldic
                r[ra] = rotl64(r[rt], sh) & mask64(mbe, 63 - sh)
            elif xo == 3:  # rldimi
                m = mask64(mbe, 63 - sh)
                r[ra] = (rotl64(r[rt], sh) & m) | (r[ra] & ~m & M64)
            else:
                raise NotImplementedError(f"{pc:#x}: rld* {xo} in {w:08x}")
        elif op == 31:
            nxt = self._op31(pc, w, op, rt, ra, rb) or nxt
        elif op in (59, 63):
            self._float(pc, w, op, rt, ra, rb)
        elif op == 16:  # bc
            bo, bi = rt, ra
            if not bo & 4:
                self.ctr = (self.ctr - 1) & M64
            ok_ctr = bo & 4 or ((self.ctr != 0) != bool(bo & 2))
            ok_cond = bo & 16 or (self.cr[bi // 4][bi % 4] == (bo >> 3 & 1))
            if w & 1:
                self.lr = pc + 4
            if ok_ctr and ok_cond:
                nxt = (pc + s16(w & 0xFFFC)) if not w & 2 else s16(w & 0xFFFC)
        elif op == 18:  # b bl ba bla
            li = w & 0x03FFFFFC
            li = li - (1 << 26) if li & (1 << 25) else li
            target = li if w & 2 else pc + li
            if w & 1:
                self.lr = pc + 4
                done = self.call(target, pc + 4)
                nxt = done if done is not None else target
            elif target in self.calls:  # a tail call into something stood in for: it returns to our caller
                self.calls[target](self)
                nxt = self.lr
            else:
                nxt = target
        elif op == 19:
            xo = (w >> 1) & 0x3FF
            if xo in (16, 528):  # bclr bcctr
                bo, bi = rt, ra
                if not bo & 4:
                    self.ctr = (self.ctr - 1) & M64
                ok_ctr = bo & 4 or ((self.ctr != 0) != bool(bo & 2))
                ok_cond = bo & 16 or (self.cr[bi // 4][bi % 4] == (bo >> 3 & 1))
                target = self.lr if xo == 16 else self.ctr
                if w & 1:
                    self.lr = pc + 4
                if ok_ctr and ok_cond:
                    nxt = target & ~3
            elif xo == 449 or xo == 193 or xo == 289:  # cror crxor creqv
                a, b = self.cr[rb // 4][rb % 4], self.cr[ra // 4][ra % 4]
                v = a | b if xo == 449 else a ^ b if xo == 193 else int(a == b)
                self.cr[rt // 4][rt % 4] = v
            else:
                raise NotImplementedError(f"{pc:#x}: op19 xo {xo} in {w:08x}")
        elif op == 17:  # sc
            r[3] = 0
        else:
            raise NotImplementedError(f"{pc:#x}: opcode {op} in {w:08x}")
        return nxt

    def _ldu(self, rt: int, ra: int, ea: int) -> int:
        self.r[ra] = ea
        return self.rd(ea, 8)

    def _rc(self, v: int) -> None:
        self.cr[0][:3] = [int(s64(v) < 0), int(s64(v) > 0), int(v == 0)]

    def _op31(self, pc: int, w: int, op: int, rt: int, ra: int, rb: int) -> int | None:
        r = self.r
        xo = (w >> 1) & 0x3FF
        rc = w & 1
        res: int | None = None
        if xo == 266:
            res = (r[ra] + r[rb]) & M64
            r[rt] = res
        elif xo == 40:
            res = (r[rb] - r[ra]) & M64
            r[rt] = res
        elif xo == 104:
            res = (-r[ra]) & M64
            r[rt] = res
        elif xo == 235:
            res = (s32(r[ra]) * s32(r[rb])) & M32
            r[rt] = res
        elif xo == 233:  # mulld
            res = (s64(r[ra]) * s64(r[rb])) & M64
            r[rt] = res
        elif xo == 459:  # divwu
            res = (r[ra] & M32) // (r[rb] & M32) if r[rb] & M32 else 0
            r[rt] = res
        elif xo == 491:  # divw
            a, b = s32(r[ra]), s32(r[rb])
            q = abs(a) // abs(b) if b else 0
            res = (q if (a < 0) == (b < 0) else -q) & M32
            r[rt] = res
        elif xo == 489:  # divd
            a, b = s64(r[ra]), s64(r[rb])
            q = abs(a) // abs(b) if b else 0
            res = (q if (a < 0) == (b < 0) else -q) & M64
            r[rt] = res
        elif xo == 28:  # and
            res = r[rt] & r[rb]
            r[ra] = res
        elif xo == 444:  # or
            res = r[rt] | r[rb]
            r[ra] = res
        elif xo == 316:  # xor
            res = r[rt] ^ r[rb]
            r[ra] = res
        elif xo == 60:  # andc
            res = r[rt] & ~r[rb] & M64
            r[ra] = res
        elif xo == 124:  # nor
            res = ~(r[rt] | r[rb]) & M64
            r[ra] = res
        elif xo == 24:  # slw
            res = (r[rt] << (r[rb] & 63)) & M32 if r[rb] & 32 == 0 else 0
            r[ra] = res
        elif xo == 536:  # srw
            res = (r[rt] & M32) >> (r[rb] & 63) if r[rb] & 32 == 0 else 0
            r[ra] = res
        elif xo in (824, 792):  # srawi sraw
            sh = rb if xo == 824 else min(r[rb] & 63, 31)
            x = s32(r[rt])
            self.ca = int(x < 0 and (x & ((1 << sh) - 1)) != 0)
            res = (x >> sh) & M64
            r[ra] = res
        elif xo == 202:  # addze
            total = (r[ra] & M64) + self.ca
            self.ca = int(total > M64)
            res = total & M64
            r[rt] = res
        elif xo in (10, 138):  # addc adde
            total = (r[ra] & M64) + (r[rb] & M64) + (self.ca if xo == 138 else 0)
            self.ca = int(total > M64)
            res = total & M64
            r[rt] = res
        elif xo == 27:  # sld
            res = (r[rt] << (r[rb] & 127)) & M64 if r[rb] & 64 == 0 else 0
            r[ra] = res
        elif xo == 539:  # srd
            res = r[rt] >> (r[rb] & 127) if r[rb] & 64 == 0 else 0
            r[ra] = res
        elif xo == 986:  # extsw
            res = s32(r[rt]) & M64
            r[ra] = res
        elif xo == 954:  # extsb
            res = (r[rt] & 0xFF) - 0x100 if r[rt] & 0x80 else r[rt] & 0xFF
            res &= M64
            r[ra] = res
        elif xo == 922:  # extsh
            res = s16(r[rt]) & M64
            r[ra] = res
        elif xo == 26:  # cntlzw
            v = r[rt] & M32
            res = 32 - v.bit_length()
            r[ra] = res
        elif xo == 0 or xo == 32:  # cmpw cmplw / cmpd cmpld
            long = (w >> 21) & 1
            a, b = (r[ra], r[rb]) if long else (r[ra] & M32, r[rb] & M32)
            if xo == 0:
                a, b = (s64(a), s64(b)) if long else (s32(a), s32(b))
            self.setcr((w >> 23) & 7, a, b)
        elif xo in (23, 55):  # lwzx lwzux
            ea = ((self.ra0(ra) if xo == 23 else r[ra]) + r[rb]) & M64
            r[rt] = self.rd(ea, 4)
            if xo == 55:
                r[ra] = ea
        elif xo in (87, 119):  # lbzx lbzux
            ea = ((self.ra0(ra) if xo == 87 else r[ra]) + r[rb]) & M64
            r[rt] = self.rd(ea, 1)
            if xo == 119:
                r[ra] = ea
        elif xo == 279:  # lhzx
            r[rt] = self.rd((self.ra0(ra) + r[rb]) & M64, 2)
        elif xo == 343:  # lhax
            r[rt] = s16(self.rd((self.ra0(ra) + r[rb]) & M64, 2)) & M64
        elif xo == 21:  # ldx
            r[rt] = self.rd((self.ra0(ra) + r[rb]) & M64, 8)
        elif xo == 151:  # stwx
            self.wr((self.ra0(ra) + r[rb]) & M64, 4, r[rt])
        elif xo == 215:  # stbx
            self.wr((self.ra0(ra) + r[rb]) & M64, 1, r[rt])
        elif xo == 407:  # sthx
            self.wr((self.ra0(ra) + r[rb]) & M64, 2, r[rt])
        elif xo == 149:  # stdx
            self.wr((self.ra0(ra) + r[rb]) & M64, 8, r[rt])
        elif xo == 534:  # lwbrx
            r[rt] = int.from_bytes(self.rd((self.ra0(ra) + r[rb]) & M64, 4).to_bytes(4, "big"), "little")
        elif xo == 535:  # lfsx
            self.f[rt] = struct.unpack(">f", struct.pack(">I", self.rd((self.ra0(ra) + r[rb]) & M64, 4)))[0]
        elif xo == 599:  # lfdx
            self.f[rt] = struct.unpack(">d", struct.pack(">Q", self.rd((self.ra0(ra) + r[rb]) & M64, 8)))[0]
        elif xo == 663:  # stfsx
            self.wr((self.ra0(ra) + r[rb]) & M64, 4, struct.unpack(">I", struct.pack(">f", f32(self.f[rt])))[0])
        elif xo == 727:  # stfdx
            self.wr((self.ra0(ra) + r[rb]) & M64, 8, struct.unpack(">Q", struct.pack(">d", self.f[rt]))[0])
        elif xo == 339:  # mfspr (lr or ctr)
            spr = ((w >> 16) & 31) | (((w >> 11) & 31) << 5)
            r[rt] = self.lr if spr == 8 else self.ctr if spr == 9 else self._bad(pc, w)
        elif xo == 467:  # mtspr
            spr = ((w >> 16) & 31) | (((w >> 11) & 31) << 5)
            if spr == 8:
                self.lr = r[rt]
            elif spr == 9:
                self.ctr = r[rt]
            else:
                self._bad(pc, w)
        elif xo == 19:  # mfcr
            r[rt] = sum(self.cr[i // 4][i % 4] << (31 - i) for i in range(32))
        elif xo == 144:  # mtcrf
            for i in range(8):
                if (w >> (12 - i)) & 1:
                    for j in range(4):
                        self.cr[i][j] = (r[rt] >> (31 - 4 * i - j)) & 1
        elif xo == 598 or xo == 854 or xo == 982:  # sync eieio icbi
            pass
        elif xo == 4:  # tw (trap) as a no-op
            pass
        else:
            raise NotImplementedError(f"{pc:#x}: op31 xo {xo} in {w:08x}")
        if rc and res is not None:
            self._rc(res)
        return None

    def _bad(self, pc: int, w: int) -> int:
        raise NotImplementedError(f"{pc:#x}: spr in {w:08x}")

    def _float(self, pc: int, w: int, op: int, frt: int, fra: int, frb: int) -> None:
        f = self.f
        frc = (w >> 6) & 31
        xo5, xo10 = (w >> 1) & 31, (w >> 1) & 0x3FF
        single = op == 59

        def out(v: float) -> float:
            return f32(v) if single else v

        if xo5 == 21:
            f[frt] = out(f[fra] + f[frb])
        elif xo5 == 20:
            f[frt] = out(f[fra] - f[frb])
        elif xo5 == 25:
            f[frt] = out(f[fra] * f[frc])
        elif xo5 == 18:
            f[frt] = out(f[fra] / f[frb]) if f[frb] else (float("inf") if f[fra] >= 0 else float("-inf"))
        elif xo5 == 29:
            f[frt] = out(f[fra] * f[frc] + f[frb])
        elif xo5 == 28:
            f[frt] = out(f[fra] * f[frc] - f[frb])
        elif xo5 == 31:
            f[frt] = out(-(f[fra] * f[frc] + f[frb]))
        elif xo5 == 30:
            f[frt] = out(-(f[fra] * f[frc] - f[frb]))
        elif op == 63 and xo5 == 23:  # fsel
            f[frt] = f[frc] if f[fra] >= 0 else f[frb]
        elif op == 63 and xo10 == 0:  # fcmpu
            a, b = f[fra], f[frb]
            self.cr[(w >> 23) & 7][:3] = [int(a < b), int(a > b), int(a == b)]
        elif op == 63 and xo10 == 846:  # fcfid
            f[frt] = float(s64(struct.unpack(">Q", struct.pack(">d", f[frb]))[0]))
        elif op == 63 and xo10 == 815:  # fctidz
            f[frt] = struct.unpack(">d", struct.pack(">Q", int(f[frb]) & M64))[0]
        elif op == 63 and xo10 == 15:  # fctiwz
            f[frt] = struct.unpack(">d", struct.pack(">Q", int(f[frb]) & M32))[0]
        elif op == 63 and xo10 == 72:
            f[frt] = f[frb]
        elif op == 63 and xo10 == 40:
            f[frt] = -f[frb]
        elif op == 63 and xo10 == 264:
            f[frt] = abs(f[frb])
        elif op == 63 and xo10 == 12:  # frsp
            f[frt] = f32(f[frb])
        elif op == 63 and xo10 == 583:  # mffs
            f[frt] = 0.0
        elif op == 63 and xo10 == 711:  # mtfsf
            pass
        else:
            raise NotImplementedError(f"{pc:#x}: float op {op}/{xo5}/{xo10} in {w:08x}")
