"""The sharp bilinear picture: the shader (run in a small simulator, against the formula and against a bilinear sampler),
the two new programs inside the patched emulator, and the filter the real code hands to the RSX.

The simulator only knows the instructions the shader uses and raises on any other, like the PowerPC one. What it cannot
tell is how the real RSX treats the same bits (that needs the console); the encoding is checked against the stock
compiler's words in test_fpasm.py.
"""
import math
import os
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fpasm as F
import ps1_netemu_patch as P
import sharp as S
from test_emulation import STACK, TOC, Cpu
from test_fpasm import STOCK_PROGRAMS, stock_words

needs_stock = pytest.mark.skipif("PS1_NETEMU_SELF" not in os.environ, reason="stock SELF not provided")


# ---- a small simulator of the RSX fragment instructions the shader uses ------------------------------------------

class Shader:
    """Runs microcode for one pixel. `uv` is the interpolated coordinate and `step` = ((du/dx, dv/dx), (du/dy, dv/dy)) the
    change of it to the next pixel; a derivative instruction is evaluated the way the hardware does, as the difference of
    the same register between this pixel and its neighbour."""

    def __init__(self, uv, step):
        self.uv, self.step = uv, step
        self.r = {i: [0.0] * 4 for i in range(64)}
        self.sampled: tuple[float, float] | None = None

    def read(self, p, consts):
        if p["type"] == F.TEMP:
            v = list(self.r[p["reg"]])
        elif p["type"] == F.INPUT:
            v = [*self.uv, 0.0, 1.0]
        elif p["type"] == F.CONST:
            v = list(consts)
        else:
            raise NotImplementedError(f"source type {p['type']}")
        v = [v[(p["swz"] >> (2 * i)) & 3] for i in range(4)]
        v = [abs(x) for x in v] if p["abs"] else v
        return [-x for x in v] if p["neg"] else v

    def run(self, words, upto=None):
        cut = F.split(words)
        for n, (ins, cwords) in enumerate(cut[:upto]):
            f = F.fields(ins)
            op = F.OPS[F.opcode_of(f)]
            consts = F.const_values(cwords) if cwords else None
            if f[0]["fp16"] or f[0]["sat"] or f[0]["set_cond"] or f[0]["prec"] or any(p["fp16"] for p in f[1:]):
                raise NotImplementedError(f"{op}: half precision, saturate or condition codes")
            dst = f[0]["dest"]
            lanes = [i for i in range(4) if f[0]["mask"] >> i & 1]
            a = self.read(f[1], consts)
            if op in ("DDX", "DDY"):
                axis = 0 if op == "DDX" else 1
                near = Shader((self.uv[0] + self.step[axis][0], self.uv[1] + self.step[axis][1]), self.step)
                near.run(words, upto=n)  # the neighbouring pixel, up to this instruction
                a = [x - y for x, y in zip(near.read(f[1], consts), a)]
            if op == "TEX":
                self.sampled = (a[0], a[1])
                out = [0.0] * 4
            else:
                b = self.read(f[2], consts)
                out = {
                    "MOV": lambda: a,
                    "ADD": lambda: [x + y for x, y in zip(a, b)],
                    "MUL": lambda: [x * y for x, y in zip(a, b)],
                    "MAX": lambda: [max(x, y) for x, y in zip(a, b)],
                    "MIN": lambda: [min(x, y) for x, y in zip(a, b)],
                    "FLR": lambda: [math.floor(x) for x in a],
                    "DDX": lambda: a,
                    "DDY": lambda: a,
                    "RCP": lambda: [(math.inf if a[0] == 0 else 1 / a[0])] * 4,
                }.get(op, lambda: (_ for _ in ()).throw(NotImplementedError(op)))()
            for i in lanes:
                self.r[dst][i] = out[i]


def sample_point(u, v, du_dx, dv_dy):
    """Run the new fp1 prefix for a pixel whose interpolated coordinate is (u, v) and whose gradient is axis aligned."""
    sh = Shader((u, v), ((du_dx, 0.0), (0.0, dv_dy)))
    sh.run([w for ins in S.prefix() for w in F.encode(ins)] + F.encode(F.Inst("MOV", 6, "x", (F.R(0),), None, 0, True)))
    assert sh.sampled is not None
    return sh.sampled


# ---- the shader against the formula --------------------------------------------------------------------------

SCALES = (1.0, 1.5, 1.875, 2.0, 2.5, 3.0, 3.1, 3.75, 4.0, 5.0, 8.0)


@pytest.mark.parametrize("s", SCALES)
def test_the_shader_computes_the_formula_on_both_axes(s):
    rng = __import__("random").Random(7)
    for _ in range(300):
        u, v = rng.uniform(0, 640), rng.uniform(0, 480)
        got = sample_point(u, v, 1 / s, 1 / s)
        assert got[0] == pytest.approx(S.reference(u, s), abs=1e-9)
        assert got[1] == pytest.approx(S.reference(v, s), abs=1e-9)


def test_the_axes_are_independent():
    got = sample_point(10.3, 20.3, 1 / 3, 1 / 2)
    assert got == pytest.approx((S.reference(10.3, 3), S.reference(20.3, 2)))


def test_the_derivative_may_be_negative_for_a_flipped_picture():
    assert sample_point(10.3, 20.3, -1 / 3, -1 / 4) == pytest.approx((S.reference(10.3, 3), S.reference(20.3, 4)))


@pytest.mark.parametrize("grad,expected", [(0.0, S.S_MAX), (1e-9, S.S_MAX), (4.0, S.S_MIN), (1.0, S.S_MIN)])
def test_the_scale_is_kept_inside_its_range_so_a_bad_derivative_cannot_make_nans(grad, expected):
    u = 12.3
    got = sample_point(u, 5.5, grad, grad)
    assert not any(math.isnan(x) for x in got)
    assert got[0] == pytest.approx(S.reference(u, expected))


def test_the_sample_point_stays_within_half_a_texel_of_the_nearest_edge():
    for s in SCALES:
        for u in (0.0, 0.49, 0.5, 0.51, 3.25, 100.75, 319.999):
            b = math.floor(u + 0.5)
            assert abs(sample_point(u, 0, 1 / s, 1 / s)[0] - b) <= 0.5 + 1e-9


# ---- the picture it makes: crisp, even, and no wider transition than one output pixel -------------------------

def bilinear(texels: list[float], x: float) -> float:
    """Hardware bilinear sampling of a row of texels at the unnormalised coordinate x (centres at i + 0.5)."""
    t = x - 0.5
    i = math.floor(t)
    f = t - i

    def at(k: int) -> float:
        return texels[min(max(k, 0), len(texels) - 1)]

    return at(i) * (1 - f) + at(i + 1) * f


def row(texels, s, width, sharp):
    """The output row: `width` pixels, `s` pixels per texel, sampled with the sharp shader or the plain filter."""
    out = []
    for px in range(width):
        u = (px + 0.5) / s
        out.append(bilinear(texels, sample_point(u, 0, 1 / s, 1 / s)[0] if sharp else u))
    return out


STRIPES = [float(i % 2) for i in range(64)]  # a white/black texel row: the hardest case for blur


@pytest.mark.parametrize("s", (1.5, 1.875, 2.0, 2.5, 3.0, 3.75, 5.0))
def test_stripes_stay_crisp_at_every_scale(s):
    out = row(STRIPES, s, int(60 * s), True)
    blended = [x for x in out if 0.02 < x < 0.98]
    edges = 59  # texel edges inside the row
    assert len(blended) <= edges  # one blended output pixel per edge at most (the band is one pixel wide)
    plain = [x for x in row(STRIPES, s, int(60 * s), False) if 0.02 < x < 0.98]
    assert len(plain) > 2 * len(blended) or s <= 2.0  # plain bilinear smears far more (at 2x the two roughly meet)


@pytest.mark.parametrize("s", (1.5, 1.875, 2.5, 3.1, 3.75))
def test_pixels_show_a_texel_for_its_fair_share_not_double_or_none(s):
    """Nearest at a scale that is not a whole number shows some texels one pixel wider; here the widths differ by
    the same one pixel at most, and no texel disappears."""
    out = row(STRIPES, s, int(60 * s), True)
    runs, last, n = [], None, 0
    for x in out:
        v = round(x)
        if v == last:
            n += 1
        else:
            if last is not None:
                runs.append(n)
            last, n = v, 1
    assert max(runs) - min(runs) <= 2  # the blended pixel of an edge goes to either side
    assert len(runs) >= 59  # every texel shows


def test_at_an_integer_scale_every_texel_is_the_same_width():
    out = row(STRIPES, 3.0, 180, True)
    assert [round(x) for x in out] == [i // 3 % 2 for i in range(180)]


# ---- the new programs --------------------------------------------------------------------------------------------

def test_the_prefix_listing():
    words = [w for ins in S.prefix() for w in F.encode(ins)]
    lines = [F.describe(ins, c) for ins, c in F.split(words)]
    assert lines == [
        "MOV R1.xy f[TEX0].xyyy, R0, R0",
        "ADD R2.xy R1, #c.xyyy, R0 [0.5, 0.5, 0.0, 0.0]",
        "FLR R2.xy R2, R0, R0",
        "ADD R3.xy R1, -R2, R0",
        "DDX R4.xy R1, R0, R0",
        "DDY R5.xy R1, R0, R0",
        "RCP R4.x |R4.xxxx|, R0, R0",
        "RCP R4.y |R5.yyyy|, R0, R0",
        "MAX R4.xy R4, #c.xyyy, R0 [1.0, 1.0, 0.0, 0.0]",
        "MIN R4.xy R4, #c.xyyy, R0 [16.0, 16.0, 0.0, 0.0]",
        "MUL R3.xy R3, R4, R0",
        "MAX R3.xy R3, #c.xyyy, R0 [-0.5, -0.5, 0.0, 0.0]",
        "MIN R3.xy R3, #c.xyyy, R0 [0.5, 0.5, 0.0, 0.0]",
        "ADD R3.xy R2, R3, R0",
        "TEX R0.xyzw R3, R0, R0",
    ]


def test_only_one_instruction_reads_the_interpolant_and_it_reads_nothing_else():
    """No stock instruction mixes the interpolant with a constant or another register; neither does the prefix."""
    for ins in S.prefix():
        types = [s.kind for s in ins.srcs]
        if F.INPUT in types:
            assert ins.op == "MOV" and len(types) == 1 and ins.consts is None


def test_no_instruction_but_the_last_has_the_end_flag_in_the_prefix():
    words = [w for ins in S.prefix() for w in F.encode(ins)]
    assert all(F.fields(ins)[0]["end"] == 0 for ins, _ in F.split(words))


def test_the_registers_used_are_the_registers_declared():
    words = [w for ins in S.prefix() for w in F.encode(ins)]
    used = 0
    for ins, _ in F.split(words):
        f = F.fields(ins)
        used = max(used, f[0]["dest"], *(p["reg"] for p in f[1:] if p["type"] == F.TEMP))
    assert used + 1 <= S.REGISTERS


@pytest.mark.parametrize("head,tail,slots", [(S.FP1_HEAD, S.FP1_TAIL, 11), (S.FP2_HEAD, S.FP2_TAIL, 35)])
def test_a_new_program_has_consistent_header_and_code(head, tail, slots):
    blob = S.program(head, tail)
    size, code = struct.unpack(">II", blob[0x18:0x20])
    assert code == S.HEAD_BYTES and len(blob) == S.HEAD_BYTES + size
    assert struct.unpack(">I", blob[8:12])[0] == len(blob)  # total size
    assert size % 16 == 0 and struct.unpack(">I", blob[S.CONF_OFF:S.CONF_OFF + 4])[0] == size // 16
    assert size // 16 == slots - 1 + len(S.prefix()) + sum(1 for i in S.prefix() if i.consts is not None)
    regs = struct.unpack(">I", blob[S.CONF_OFF + 0x10:S.CONF_OFF + 0x14])[0]
    assert regs >> 8 == S.REGISTERS and regs & 0xFF == struct.unpack(">I", head[S.CONF_OFF + 0x10:S.CONF_OFF + 0x14])[0] & 0xFF
    assert blob[S.HEAD_BYTES + size - len(tail):] == tail  # the stock instructions come last, untouched
    words = struct.unpack(f">{size // 4}I", blob[S.HEAD_BYTES:])
    cut = F.split(words)
    assert sum(8 if c is not None else 4 for _, c in cut) == len(words)  # the program parses to the very end
    assert F.fields(cut[-1][0])[0]["end"] == 1
    assert sum(F.fields(i)[0]["end"] for i, _ in cut) == 1  # and has one end flag


def test_everything_before_the_microcode_is_the_stock_head_but_for_the_sizes_and_registers():
    for head, tail in ((S.FP1_HEAD, S.FP1_TAIL), (S.FP2_HEAD, S.FP2_TAIL)):
        new = S.program(head, tail)[:S.HEAD_BYTES]
        changed = {i // 4 * 4 for i in range(S.HEAD_BYTES) if new[i] != head[i]}
        assert changed == {S.TOTAL_SIZE_OFF, S.UCODE_SIZE_OFF, S.CONF_OFF, S.CONF_OFF + 0x10}


def test_the_programs_fit_the_space_the_patcher_gives_them():
    patches, nbytes = S.build(P.SHARP_VA)
    assert nbytes == S.size() and P.CAVE_VA + P.CAVE_SIZE >= P.SHARP_VA + nbytes
    assert P.CAVE_VA + P.CAVE_SIZE <= 0x1B0000  # the loader maps the page up to here
    cave = [p for p in patches if P.SHARP_VA <= p[0] < P.SHARP_VA + nbytes]
    assert cave and all(p[1] == 0 for p in cave)  # only zero words are overwritten


# ---- inside the patched emulator ---------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def elfs():
    stock = P.unpack(Path(os.environ["PS1_NETEMU_SELF"]).read_bytes())
    return stock, P.apply_patches(P.extend_text(stock))


def word(elf: bytes, va: int) -> int:
    return struct.unpack(">I", elf[P._va_to_off(elf, va):P._va_to_off(elf, va) + 4])[0]


@needs_stock
def test_the_embedded_stock_pieces_are_the_stock_programs(elfs):
    stock, _ = elfs
    for va, head, tail in ((S.FP1_VA, S.FP1_HEAD, S.FP1_TAIL), (S.FP2_VA, S.FP2_HEAD, S.FP2_TAIL)):
        off = P._va_to_off(stock, va)
        assert stock[off:off + S.HEAD_BYTES] == head
        size = struct.unpack(">I", head[0x18:0x1C])[0]
        assert stock[off + S.HEAD_BYTES + 16:off + S.HEAD_BYTES + size] == tail
        first = stock[off + S.HEAD_BYTES:off + S.HEAD_BYTES + 16]
        assert first == bytes.fromhex("9e001700c8011c9dc8000001c800bfe1")  # TEX R0, f[TEX0], tex0


def lwz(rt: int, offset: int) -> int:
    """`lwz rt,offset(r2)`."""
    return 0x80020000 | rt << 21 | offset & 0xFFFF


@needs_stock
def test_the_two_toc_slots_hold_the_stock_programs_and_the_init_code_reads_only_them(elfs):
    stock, _ = elfs
    assert (word(stock, S.TOC_FP1), word(stock, S.TOC_FP2)) == (S.FP1_VA, S.FP2_VA)
    assert S.TOC_FP1 == TOC - 30484 and S.TOC_FP2 == TOC - 30480
    # the init code loads them with `lwz r8,-30484(r2)` at 0x116850 and `lwz r9,-30480(r2)` at 0x116838
    assert (word(stock, 0x116850), word(stock, 0x116838)) == (lwz(8, -30484), lwz(9, -30480))
    users = [va for va in range(0x10230, 0x1A9368, 4) if word(stock, va) in {lwz(r, -30484) for r in range(32)}
             | {lwz(r, -30480) for r in range(32)}]
    assert users == [0x116838, 0x116850]


@needs_stock
def test_the_patched_slots_point_at_new_programs_that_parse(elfs):
    _, patched = elfs
    first, second = word(patched, S.TOC_FP1), word(patched, S.TOC_FP2)
    assert P.SHARP_VA <= first < second < P.CAVE_VA + P.CAVE_SIZE and first % 16 == 0 and second % 16 == 0
    for va, (head, tail) in ((first, (S.FP1_HEAD, S.FP1_TAIL)), (second, (S.FP2_HEAD, S.FP2_TAIL))):
        off = P._va_to_off(patched, va)
        total = struct.unpack(">I", patched[off + 8:off + 12])[0]
        assert patched[off:off + total] == S.program(head, tail)
        words = stock_words(patched, va)
        assert sum(8 if c is not None else 4 for _, c in F.split(words)) == len(words)


@needs_stock
def test_the_other_programs_are_untouched(elfs):
    stock, patched = elfs
    for va in STOCK_PROGRAMS:
        if va in (S.FP1_VA, S.FP2_VA):
            continue
        off = P._va_to_off(stock, va)
        end = off + struct.unpack(">I", stock[off + 8:off + 12])[0]
        assert patched[off:end] == stock[off:end], hex(va)
    for slot in (-30476, -30472):  # the two 24 bit pictures read three texels by hand and keep NEAREST
        assert word(patched, TOC + slot) == word(stock, TOC + slot)
    for site in (0x1155B4, 0x1155BC):  # the constant NEAREST filter word of the 24 bit picture, lis r0,257 / ori r0,r0,8192
        assert word(patched, site) == word(stock, site)
    assert (word(stock, 0x1155B4) << 16 | word(stock, 0x1155BC) & 0xFFFF) & 0xFFFFFFFF == 0x01012000


# ---- the filter handed to the RSX, from the real emulator code --------------------------------------------------

FRAME = 0x32000000


def filter_calls(elf: bytes, smoothing_flag: int) -> list[list[int]]:
    """Run the 15 bit branch (display descriptor field 16 is 0) from the filter selection to the end of its texture
    state and return the arguments of every call to the texture filter setter (0x28b74): ctx, index, bias, min, mag, conv."""
    cpu = Cpu(elf)
    cpu.r[1], cpu.r[2], cpu.r[22], cpu.r[19], cpu.r[31] = STACK, TOC, FRAME, 0x33000000, 0
    for off in range(0, 0x40, 4):
        cpu.wr(FRAME + off, 4, 0)
    cpu.wr(FRAME + 8, 4, 320)
    cpu.wr(FRAME + 12, 4, 240)
    cpu.wr(0x33000000, 4, 0x34000000)
    cpu.r[29] = smoothing_flag
    cpu.cr[6] = (0, 0, int(smoothing_flag == 0))
    for slot, value in ((-30648, 0x35000000), (-30644, 0x36000000), (-30752, 0x37000000), (-30756, 0x37000100),
                        (-30656, 0x38000000)):
        cpu.wr(TOC + slot, 4, value)
    calls: list[list[int]] = []
    for target in (0x29418, 0x2C168, 0x28D64, 0x28C58, 0x2BAF0, 0x290FC):
        cpu.mocks[target] = lambda c: None
    cpu.mocks[0x28B74] = lambda c: calls.append([c.r[i] & 0xFFFFFFFF for i in range(3, 9)])
    cpu.run(0x1141F8, {0x115A24})
    return calls


@needs_stock
@pytest.mark.parametrize("flag,expected", [(0, 2), (1, 1)])
def test_stock_filters_linear_or_nearest_by_the_emulators_flag(elfs, flag, expected):
    stock, _ = elfs
    (call,) = filter_calls(stock, flag)
    assert call[3] == call[4] == expected  # min == mag: 2 = LINEAR, 1 = NEAREST (CELL_GCM_TEXTURE_*)


@needs_stock
@pytest.mark.parametrize("flag", [0, 1])
def test_the_patched_emulator_filters_linear_whatever_the_flag(elfs, flag):
    _, patched = elfs
    (call,) = filter_calls(patched, flag)
    assert call[3] == call[4] == 2
    assert call[2] == 0 and call[5] == 1  # bias and convolution as the stock call has them


@needs_stock
def test_the_sharp_patches_change_only_their_own_words(elfs):
    stock, patched = elfs
    sharp_sites = {va for va, *_ in S.build(P.SHARP_VA)[0]}
    without = P.apply_patches(P.extend_text(stock), tuple(p for p in P.PATCHES if p.va not in sharp_sites))
    diff = {i // 4 * 4 for i in range(len(patched)) if patched[i] != without[i]}
    assert {P._va_to_off(patched, va) for va in sharp_sites if word(without, va) != word(patched, va)} == diff
    assert word(without, S.FILTER_VA) == S.FILTER_STOCK and word(patched, S.FILTER_VA) == S.FILTER_NEW
