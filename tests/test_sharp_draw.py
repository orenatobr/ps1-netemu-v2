"""The sharp picture in the display function: the second draw (the only one that scales) runs the sharp program.

The tests run the real display function of the emulator (0x113f08, up to its return) in the PowerPC simulator
`ppcsim.py` for one frame of a 320x240 game, and read what it sends to the RSX: the calls of the graphics library
(recorded, their arguments kept) and the commands the function writes inline into the command buffer (decoded back into
methods). The state the init code builds is set the way that code builds it, from the same TOC slots (the init
instructions that do it are checked below). The stock build must show the filtering the owner sees today.
Needs a stock ps1_netemu.self in PS1_NETEMU_SELF; skipped otherwise.
"""
import os
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sharp as N
import ppcsim as S
import ps1_netemu_patch as P

pytestmark = pytest.mark.skipif("PS1_NETEMU_SELF" not in os.environ, reason="stock SELF not provided")

TOC = 0x1C3D30
VP0, FP0, VP1, FP5 = N.VP0, N.FP0_VA, N.VP1, N.FP5
CTX, BUF, STACK, DESC = 0x30000000, 0x40000000, 0x7000000, 0x32000000
PROGRAMS = {0x1BE864: "vp0", 0x1BE9D4: "vp1", 0x1BECB4: "fp1", 0x1BEEA4: "fp2", 0x1BF214: "fp3", 0x1BF6B4: "fp4",
            0x1BEBA4: "fp0", 0x1BFC24: "fp5", 0x1BFEE4: "fp6"}
NEAREST, LINEAR = 1, 2
# libgcm wrappers of the display function and what they are (arguments r3.. as the call sees them)
WRAPPERS = {0x28B74: "filter", 0x28C58: "address", 0x28D64: "control", 0x2C168: "texture", 0x2BDA8: "fragment",
            0x31474: "vertex", 0x2E7EC: "draw", 0x2C580: "surface", 0x2B0B0: "surface2", 0x29418: "a", 0x290FC: "b",
            0x2BAF0: "array", 0x270D8: "c", 0x271A0: "d", 0x27B94: "e"}


@pytest.fixture(scope="module")
def elfs():
    stock = P.unpack(Path(os.environ["PS1_NETEMU_SELF"]).read_bytes())
    return stock, P.apply_patches(P.extend_text(stock))


def glob(elf: bytes, slot: int) -> int:
    """The value of the TOC slot at r2 + slot (an address of a global, or of a program)."""
    off = P._va_to_off(elf, TOC + slot)
    return struct.unpack(">I", elf[off:off + 4])[0]


def word(elf: bytes, va: int) -> int:
    off = P._va_to_off(elf, va)
    return struct.unpack(">I", elf[off:off + 4])[0]


def lwz(rt: int, offset: int, ra: int = 2) -> int:
    return 0x80000000 | rt << 21 | ra << 16 | offset & 0xFFFF


def stw(rs: int, offset: int, ra: int) -> int:
    return 0x90000000 | rs << 21 | ra << 16 | offset & 0xFFFF


class Frame:
    """What one frame sent to the RSX."""

    def __init__(self, calls: list[tuple[str, list[int]]], words: list[int]):
        self.calls, self.words = calls, words

    def args(self, name: str) -> list[list[int]]:
        return [a for n, a in self.calls if n == name]

    @property
    def commands(self) -> list[tuple[int, list[int]]]:
        out, i = [], 0
        while i < len(self.words):
            header = self.words[i]
            count = (header >> 18) & 0x7FF
            if header & 0xE0000003 or not count or i + 1 + count > len(self.words):
                i += 1
                continue
            out.append((header & 0xFFFC, self.words[i + 1:i + 1 + count]))
            i += 1 + count
        return out

    def inline(self, method: int) -> list[list[int]]:
        return [v for m, v in self.commands if m == method]

    @property
    def draws(self) -> int:
        return len(self.args("draw")) + sum(1 for v in self.inline(0x1808) if v == [8])


def run_frame(elf: bytes, bpp24: int = 0, upconvert: int = 0, setting49: int = 0, field: int = 0, width: int = 320,
              height: int = 240, special: int = 0) -> Frame:
    """Run the display function once. `bpp24`: the display is 24 bit; `upconvert`: 0 Normal, 1 or 2 Full Screen;
    `field`: the interlaced field flag the function derives its filter from (bytes 72..83 of the state struct);
    `width`, `height`: the displayed area; `special`: the descriptor word at +40 (it skips the per-width geometry)."""
    cpu = S.Ppc(elf)
    cpu.r[1], cpu.r[2], cpu.r[3] = STACK, TOC, DESC
    for off, value in ((8, width), (12, height), (16, bpp24), (28, 16), (32, 256), (40, special)):
        cpu.wr(DESC + off, 4, value)  # the displayed area at (0, 0), the colour depth flag at +16
    cpu.wr(CTX, 4, BUF)
    cpu.wr(CTX + 4, 4, BUF + 0x100000)
    cpu.wr(CTX + 8, 4, BUF)
    cpu.wr(glob(elf, -30776), 4, CTX)  # the global that holds the command context
    state = glob(elf, -30712)
    cpu.wr(state + 72, 4, 0)
    cpu.wr(state + 80, 4, field)
    render = glob(elf, -30772)  # the render state object, filled by the init code from the TOC slots below
    for field_off, slot in ((340, -30412), (364, -30408), (384, -30400)):
        cpu.wr(render + field_off, 4, glob(elf, slot))
    cpu.wr(render + 372, 4, 0x15000)
    for slot, program in ((-30616, -30484), (-30632, -30480), (-30624, -30476), (-30640, -30472)):
        cpu.wr(glob(elf, slot), 4, glob(elf, program))  # the colour programs of the first draw
    cpu.wr(glob(elf, -30600), 4, glob(elf, -30452))  # the program of the second draw of Full Screen
    cpu.wr(glob(elf, -30720), 4, glob(elf, -30488))  # and its vertex program (and the one of the first draw)
    cpu.wr(glob(elf, -30644), 1, 0xE2)  # A1R5G5B5|LN|UN: the VRAM as the 15 bit picture
    cpu.wr(glob(elf, -30656), 1, 0xE1)  # B8|LN|UN: the VRAM as bytes, for the 24 bit picture
    for off, value in ((404, 0xE5), (405, 1), (406, 2)):
        cpu.wr(render + off, 1, value)  # the 720x512 A8R8G8B8 buffer the second draw reads
    cpu.wr(render + 412, 2, 720)
    cpu.wr(render + 414, 2, 512)
    cpu.wr(glob(elf, -30796), 4, upconvert)
    cpu.wr(glob(elf, -30788), 4, 1280)  # the output width
    cpu.wr(glob(elf, -30784), 4, 0x50000000)
    cpu.wr(glob(elf, -30768), 4, 0x51000000)
    calls: list[tuple[str, list[int]]] = []

    def record(name: str):
        def stand_in(c: S.Ppc) -> None:
            calls.append((name, [c.r[i] & 0xFFFFFFFF for i in range(3, 11)]))
            c.r[3] = 0
        return stand_in

    for target, name in WRAPPERS.items():
        cpu.calls[target] = record(name)
    cpu.calls[0xB65F0] = lambda c: setattr_r3(c, setting49 if c.r[3] == 49 else 0)
    cpu.real = lambda t: 0x113900 <= t < 0x11611D
    cpu.default_call = lambda c, t: setattr_r3(c, 0)
    cpu.lr = 0xDEAD0000
    cpu.run(0x113F08, {0xDEAD0000}, limit=2_000_000)
    words = [cpu.rd(a, 4) for a in range(BUF, cpu.rd(CTX + 8, 4), 4)]
    return Frame(calls, words)


def setattr_r3(cpu: S.Ppc, value: int) -> None:
    cpu.r[3] = value


def filters(frame: Frame) -> list[tuple[int, int]]:
    """(min, mag) of every texture filter the frame set, library calls and inline commands in program order."""
    out = [(a[3], a[4]) for a in frame.args("filter")]
    out += [((v[0] >> 16) & 0xFF, (v[0] >> 24) & 0xFF) for v in frame.inline(0x1A14)]
    return out


def bound(frame: Frame, name: str) -> list[str]:
    return [PROGRAMS.get(a[1], hex(a[1])) for a in frame.args(name)]


# ---- the init code builds the state the harness sets ---------------------------------------------------------------

def test_the_init_code_reads_the_programs_of_the_second_draw_from_the_two_toc_slots(elfs):
    stock, _ = elfs
    assert (word(stock, 0x117180), word(stock, 0x117188)) == (lwz(0, -30412), stw(0, 340, 29))  # vertex program
    assert (word(stock, 0x117200), word(stock, 0x117210)) == (lwz(9, -30408), stw(9, 364, 29))  # fragment program
    assert (word(stock, 0x115290), word(stock, 0x11527C)) == (lwz(4, 364, 20), lwz(4, 340, 20))
    assert (glob(stock, -30412), glob(stock, -30408)) == (VP1, FP5)
    assert (glob(stock, -30452), glob(stock, -30488)) == (FP0, VP0)  # what Full Screen draws with


def test_only_the_init_code_and_the_display_function_read_the_two_slots(elfs):
    stock, _ = elfs
    readers = [va for va in range(0x10230, 0x1A9368, 4)
               if word(stock, va) in {lwz(r, -30412) for r in range(32)} | {lwz(r, -30408) for r in range(32)}]
    assert readers == [0x117180, 0x117200]


# ---- the frame as it is in the stock emulator ----------------------------------------------------------------------

@pytest.mark.parametrize("setting49", [0, 1, 2, 3])
def test_stock_15_bit_first_draw_is_linear_and_normal_second_draw_is_the_cosine_blend(elfs, setting49):
    stock, _ = elfs
    frame = run_frame(stock, setting49=setting49)
    assert filters(frame) == [(LINEAR, LINEAR), (NEAREST, NEAREST)]  # VRAM -> buffer LINEAR, buffer -> screen NEAREST taps
    assert bound(frame, "fragment")[:2] == ["fp1" if setting49 in (0, 2) else "fp2", "fp5"]
    assert bound(frame, "vertex") == ["vp0", "vp1", "vp0"]  # first draw, second draw, back to the first draw's
    assert frame.draws == 2


@pytest.mark.parametrize("upconvert", [1, 2])
def test_stock_full_screen_second_draw_is_linear_with_the_plain_programs(elfs, upconvert):
    stock, _ = elfs
    frame = run_frame(stock, upconvert=upconvert)
    assert filters(frame) == [(LINEAR, LINEAR), (LINEAR, LINEAR)]
    assert bound(frame, "fragment")[1] == "fp0" and set(bound(frame, "vertex")) == {"vp0"}
    assert frame.draws == 2


def test_stock_interlaced_field_and_24_bit_first_draws_are_nearest(elfs):
    stock, _ = elfs
    assert filters(run_frame(stock, field=1, setting49=2))[0] == (NEAREST, NEAREST)  # the field flag counts with setting 49 bit 1
    assert filters(run_frame(stock, field=1, setting49=0))[0] == (LINEAR, LINEAR)  # and not without it
    frame = run_frame(stock, bpp24=1)
    assert filters(frame)[0] == (NEAREST, NEAREST) and bound(frame, "fragment")[0] == "fp3"


# ---- the frame in the patched emulator -----------------------------------------------------------------------------

def sharp_va() -> int:
    return P.SHARP_VA


def second_draw(frame: Frame) -> tuple[str, str]:
    """(vertex program, fragment program) of the second draw, by name."""
    names = {**PROGRAMS, sharp_va(): "sharp"}
    return names.get(frame.args("vertex")[1][1], "?") if len(frame.args("vertex")) > 1 else "?", \
        names.get(frame.args("fragment")[1][1], "?")


@pytest.mark.parametrize("bpp24", [0, 1])
@pytest.mark.parametrize("setting49", [0, 1, 2, 3])
@pytest.mark.parametrize("field", [0, 1])
def test_full_screen_second_draw_runs_the_sharp_program_with_the_linear_filter(elfs, bpp24, setting49, field):
    stock, patched = elfs
    for upconvert in (1, 2):
        frame = run_frame(patched, bpp24=bpp24, upconvert=upconvert, setting49=setting49, field=field)
        before = run_frame(stock, bpp24=bpp24, upconvert=upconvert, setting49=setting49, field=field)
        assert bound(frame, "fragment")[1] == "0x%x" % sharp_va() and bound(before, "fragment")[1] == "fp0"
        assert filters(frame) == filters(before)  # the filter is LINEAR as before: the shader moves the sample point
        assert frame.draws == 2


@pytest.mark.parametrize("bpp24", [0, 1])
@pytest.mark.parametrize("setting49", [0, 1, 2, 3])
def test_normal_second_draw_runs_the_sharp_program_with_the_plain_vertex_program_and_linear(elfs, bpp24, setting49):
    stock, patched = elfs
    frame = run_frame(patched, bpp24=bpp24, setting49=setting49)
    before = run_frame(stock, bpp24=bpp24, setting49=setting49)
    assert bound(frame, "fragment")[1] == "0x%x" % sharp_va() and bound(before, "fragment")[1] == "fp5"
    assert bound(frame, "vertex") == ["vp0"] * 3 and bound(before, "vertex") == ["vp0", "vp1", "vp0"]
    assert filters(frame) == [filters(before)[0], (LINEAR, LINEAR)]  # the cosine blend took NEAREST taps; the shader needs LINEAR
    assert frame.draws == 2


@pytest.mark.parametrize("bpp24", [0, 1])
@pytest.mark.parametrize("upconvert", [0, 1, 2])
@pytest.mark.parametrize("setting49", [0, 1, 2, 3])
def test_the_first_draw_and_the_geometry_are_as_before(elfs, bpp24, upconvert, setting49):
    """The first draw (the colour conversion, NEAREST there black-screened Chrono Cross) is not touched at all."""
    stock, patched = elfs
    a = run_frame(stock, bpp24=bpp24, upconvert=upconvert, setting49=setting49)
    b = run_frame(patched, bpp24=bpp24, upconvert=upconvert, setting49=setting49)
    assert [n for n, _ in a.calls] == [n for n, _ in b.calls]
    assert a.commands[:1] == b.commands[:1]
    assert bound(a, "fragment")[0] == bound(b, "fragment")[0] and filters(a)[0] == filters(b)[0]
    assert bound(a, "vertex")[0] == bound(b, "vertex")[0]


def test_full_screen_sends_exactly_the_same_inline_commands(elfs):
    stock, patched = elfs
    assert run_frame(stock, upconvert=1).commands == run_frame(patched, upconvert=1).commands


def test_normal_differs_only_in_the_filter_command(elfs):
    stock, patched = elfs
    a, b = run_frame(stock).commands, run_frame(patched).commands
    assert len(a) == len(b)
    assert [i for i, (x, y) in enumerate(zip(a, b)) if x != y] == [i for i, (x, y) in enumerate(zip(a, b)) if x[0] == 0x1A14 and x != y]
    assert [(x[1], y[1]) for x, y in zip(a, b) if x != y] == [([0x01012000], [0x02022000])]


@pytest.mark.parametrize("upconvert", [0, 1])
@pytest.mark.parametrize("height", [240, 480])
@pytest.mark.parametrize("width", [256, 320, 368, 384, 512, 640])
def test_every_width_and_height_of_a_game_runs_the_sharp_program(elfs, width, height, upconvert):
    """The display function branches on the width (256, 320, 384, 512, 640 and the rest) and the height."""
    stock, patched = elfs
    frame = run_frame(patched, width=width, height=height, upconvert=upconvert)
    before = run_frame(stock, width=width, height=height, upconvert=upconvert)
    assert bound(frame, "fragment")[1] == "0x%x" % sharp_va() and frame.draws == 2
    assert filters(frame)[-1] == (LINEAR, LINEAR)
    assert [n for n, _ in before.calls] == [n for n, _ in frame.calls]


@pytest.mark.parametrize("upconvert", [0, 1])
def test_with_the_special_descriptor_word_only_the_second_draw_runs(elfs, upconvert):
    """The word at +40 skips the first draw (nothing new to convert); the buffer is still stretched with the sharp program."""
    _, patched = elfs
    frame = run_frame(patched, special=1, upconvert=upconvert)
    assert frame.draws == 1 and filters(frame) == [(LINEAR, LINEAR)]
    assert bound(frame, "fragment")[0] == "0x%x" % sharp_va()  # (the first draw's program is bound again after it, as in stock)


# ---- the patch ----------------------------------------------------------------------------------------------------

def test_the_patch_changes_the_three_toc_slots_the_filter_word_and_the_cave(elfs):
    stock, patched = elfs
    assert (word(patched, N.FS_SLOT), word(patched, N.N_VP_SLOT), word(patched, N.N_FP_SLOT)) == (sharp_va(), VP0, sharp_va())
    assert (word(stock, N.FS_SLOT), word(stock, N.N_VP_SLOT), word(stock, N.N_FP_SLOT)) == (FP0, VP1, FP5)
    assert (word(stock, N.N_FILTER_VA), word(patched, N.N_FILTER_VA)) == (0x3C000101, 0x3C000202)


def test_the_first_draw_filter_word_is_stock(elfs):
    """`li r31,1` at 0x114214 (NEAREST in the colour conversion) black-screened Chrono Cross on the console (29C)."""
    stock, patched = elfs
    assert word(patched, 0x114214) == word(stock, 0x114214) == 0x23FF0002  # subfic r31,r31,2


def test_the_programs_the_slots_name_are_in_the_image(elfs):
    _, patched = elfs
    assert word(patched, VP0) == 7003 and word(patched, FP0) == 7004 and word(patched, sharp_va()) == 7004
