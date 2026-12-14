"""Sharp bilinear picture: the 15 bit picture is no longer blurred by bilinear filtering or shown as uneven nearest pixels.

The PS1 GPU is rendered in software at native size into a 1024x512 VRAM, and the RSX only draws that picture on one
quad, 1280x720 on the console. The emulator offers two ways to stretch it, both poor at 720p:

  * hardware bilinear (filter LINEAR) blurs every pixel edge, because the scale (3x for a 320 wide game) is never 1;
  * nearest (filter NEAREST) is crisp, but a scale that is not a whole number (240 lines to 720 is 3.1x, 512 wide to
    960 is 1.9x) gives pixels of two different sizes, which shows as uneven lines and columns.

This is DuckStation's "Bilinear (Sharp)": the texture coordinate is pulled to the middle of the texel everywhere
but in a band one output pixel wide around each texel edge, and the hardware bilinear filter then blends only inside
that band. With u in texels, b = floor(u + 0.5) the nearest edge, d = u - b in [-0.5, 0.5) and s the output pixels per
texel (1 / |du/dx|, from the derivative of the interpolated coordinate), the shader samples at `b + clamp(d * s, -0.5, 0.5)`,
and the same for v with 1 / |dv/dy|. Whatever the game's width or Screen Mode, the transition is one pixel, so the
picture is as sharp as nearest and as even as bilinear. s is kept inside [1, 16] so a bad derivative cannot make NaNs.

How it is wired (found by reading the emulator, see the README):

  * the 15 bit picture is drawn with program `fp1` (setting 49 bit 0 clear) or `fp2` (set); `fp3` and `fp4` are the 24 bit
    pictures, which read three texels per pixel by hand and need nearest sampling, so they are left alone;
  * `fp1` and `fp2` start with `TEX R0, f[TEX0], tex0`, the texture coordinate is in texels (the texture is
    `A8R8G8B8|LN|UN`, unnormalised, so no size constant is needed). Their copies in the cave start with the instructions
    above and then the same `TEX` on the new coordinate, followed by the stock instructions untouched. The init code
    reads each program's address from a TOC slot (`0x1bc61c`, `0x1bc620`) and copies its microcode to the RSX, so
    pointing the two slots to the new programs is all it takes; the stock programs stay in the data segment unused;
  * the filter of that picture is set at `0x1159f4` from r31, which is NEAREST when the emulator's smoothing flag is
    on and LINEAR when not (`subfic r31,r31,2` at `0x114214`). It is LINEAR now in every case: the shader moves the
    sample point, so the hardware blend is exactly what is wanted (the 24 bit picture keeps its constant NEAREST).
"""
from __future__ import annotations

import struct

import fpasm as F

FP1_VA, FP2_VA = 0x1BECB4, 0x1BEEA4  # stock CgBinaryProgram of the 15 bit picture (setting 49 bit 0 clear / set)
TOC_FP1, TOC_FP2 = 0x1BC61C, 0x1BC620  # the TOC slots the init code reads them from (0x116850, 0x116838)
FILTER_VA = 0x114214  # stock: subfic r31,r31,2 (r31 = 2 - smoothing flag = LINEAR or NEAREST); now li r31,2
FILTER_STOCK, FILTER_NEW = 0x23FF0002, 0x3BE00002
HEAD_BYTES = 0x140  # header, parameters and strings of the two programs; the microcode starts right after
UCODE_SIZE_OFF, TOTAL_SIZE_OFF = 0x18, 0x08  # header fields: microcode size, total size
CONF_OFF = 0x120  # the fragment program configuration: +0 slots, +0x10 (register count << 8 | flags)
STOCK_CONF_REGS = 0x200  # two registers, the stock fp1/fp2 value of the word at +0x10
REGISTERS = 6  # R0..R5 are used
S_MIN, S_MAX = 1.0, 16.0  # output pixels per texel is kept inside this range

FP1_HEAD = bytes.fromhex(
    "00001b5c00000006000001f0000000040000002000000120000000b000000140"
    "0000041600000c9400001005ffffffff000000ea0000000000000000000000e0"
    "000010010000000000000001000000000000041800000ac500001005ffffffff"
    "000000fa0000000000000000000000f300001001000000010000000000000000"
    "0000042c0000080000001006ffffffff00000100000000000000000000000000"
    "000010010000000200000001000000000000041800000ac500001005ffffffff"
    "0000010e00000000000000000000010800001002000000030000000100000000"
    "544558434f4f52443000746578636f6f726400434f4c4f523000636f6c6f7200"
    "7465787475726500434f4c4f52006f436f6c6f72000000000000000000000000"
    "0000000b00004000000000000001ffff00000200000000000000000000000000"
)
FP1_TAIL = bytes.fromhex(
    "1e000400c8001c9d00020000aa0200000000437f00003f000000000000000000"
    "1e001100c8001c9dc8007001c80000011f7e4100c8001c9dc8000001c8000001"
    "1e021100c8003c9dc8000001c80000011e000100c8041c9dc8000001c8000001"
    "1e000100c8041c87c8000001c80000011e7e7e00c8001c9dc8000001c8000001"
    "1e010400c8001c9d00020000aa02000080813d008081bb000000000000000000"
)
# FP1 first instruction (TEX R0, f[TEX0], tex0): 9e001700c8011c9dc8000001c800bfe1
FP2_HEAD = bytes.fromhex(
    "00001b5c00000006000003700000000400000020000001200000023000000140"
    "0000041600000c9400001005ffffffff000000ea0000000000000000000000e0"
    "000010010000000000000001000000000000041800000ac500001005ffffffff"
    "000000fa0000000000000000000000f300001001000000010000000000000000"
    "0000042c0000080000001006ffffffff00000100000000000000000000000000"
    "000010010000000200000001000000000000041800000ac500001005ffffffff"
    "0000010e00000000000000000000010800001002000000030000000100000000"
    "544558434f4f52443000746578636f6f726400434f4c4f523000636f6c6f7200"
    "7465787475726500434f4c4f52006f436f6c6f72000000000000000000000000"
    "0000002300004000000000000001ffff00000200000000000000000000000000"
)
FP2_TAIL = bytes.fromhex(
    "1e000400c8001c9d00020000aa0200000000437f00003f000000000000000000"
    "1e001100c8001c9dc8007001c80000011f7e4100c8001c9dc8000001c8000001"
    "1e021100c8003c9dc8000001c80000011e000100c8041c9dc8000001c8000001"
    "1e000100c8041c87c8000001c800000102000400c8001c9d00020000aa020000"
    "80813d008081bb00000000000000000002001d00c8001c9dc8000001c8000001"
    "02020400fe001c9d00020000aa02000080813d008081bb000000000000000000"
    "02000200c8001c9d00020000c8000001cccd3f4c000000000000000000000000"
    "02001c00c8001c9dc8000001c800000110001d00c8041c9dc8000001c8000001"
    "0202040054001c9d00020000aa02000080813d008081bb000000000000000000"
    "08001d00c8041c9dc8000001c800000102020400aa001c9c00020000aa020000"
    "80813d008081bb00000000000000000004001d00c8041c9dc8000001c8000001"
    "0202020054001c9d00020000c8000001cccd3f4c000000000000000000000000"
    "04000200c8001c9d00020000c8000001cccd3f4c000000000000000000000000"
    "04001c00aa001c9cc8000001c800000108001c00c8041c9dc8000001c8000001"
    "02020200fe001c9d00020000c8000001cccd3f4c000000000000000000000000"
    "10001c00c8041c9dc8000001c80000011e7e7e00c8001c9dc8000001c8000001"
    "1e010200c8001c9d00020000c8000001999a3f19000000000000000000000000"
)
# FP2 first instruction (the same TEX): 9e001700c8011c9dc8000001c800bfe1


def prefix() -> list[F.Inst]:
    """The instructions that compute the sharp sample point R3.xy and sample the texture into R0.

    The interpolant is read by one instruction only (`MOV R1.xy, f[TEX0]`), which is the one way the stock programs read
    it (none mixes it with a constant or a second register); everything after works on R1.
    """
    half, one, mhalf = (0.5, 0.5, 0.0, 0.0), (1.0, 1.0, 0.0, 0.0), (-0.5, -0.5, 0.0, 0.0)
    return [
        F.Inst("MOV", 1, "xy", (F.TEX0("xy"),)),  # R1 = (u, v) in texels
        F.Inst("ADD", 2, "xy", (F.R(1), F.C("xy")), half),  # R2 = u + 0.5
        F.Inst("FLR", 2, "xy", (F.R(2),)),  # R2 = b, the nearest texel edge
        F.Inst("ADD", 3, "xy", (F.R(1), F.R(2, neg=True))),  # R3 = d = u - b
        F.Inst("DDX", 4, "xy", (F.R(1),)),  # R4.x = du/dx
        F.Inst("DDY", 5, "xy", (F.R(1),)),  # R5.y = dv/dy
        F.Inst("RCP", 4, "x", (F.R(4, "xxxx", abs=True),)),  # R4.x = s_x
        F.Inst("RCP", 4, "y", (F.R(5, "yyyy", abs=True),)),  # R4.y = s_y
        F.Inst("MAX", 4, "xy", (F.R(4), F.C("xy")), one),  # s >= 1
        F.Inst("MIN", 4, "xy", (F.R(4), F.C("xy")), (S_MAX, S_MAX, 0.0, 0.0)),  # s <= 16
        F.Inst("MUL", 3, "xy", (F.R(3), F.R(4))),  # R3 = d * s
        F.Inst("MAX", 3, "xy", (F.R(3), F.C("xy")), mhalf),
        F.Inst("MIN", 3, "xy", (F.R(3), F.C("xy")), half),  # R3 = clamp(d * s, -0.5, 0.5)
        F.Inst("ADD", 3, "xy", (F.R(2), F.R(3))),  # R3 = b + clamp(...): the sample point
        F.Inst("TEX", 0, "xyzw", (F.R(3),), None, 0),  # the stock first instruction, on the new coordinate
    ]


def reference(u: float, s: float) -> float:
    """What the shader computes for one axis.

    Args:
        u: The interpolated coordinate, in texels.
        s: Output pixels per texel (the shader derives it from the derivative of the coordinate).

    Returns:
        The coordinate to sample at: the nearest texel edge plus the offset scaled by `s` and clamped to half a texel.
    """
    s = min(max(s, S_MIN), S_MAX)
    b = float(int((u + 0.5) // 1))
    return b + min(max((u - b) * s, -0.5), 0.5)


def ucode(tail: bytes) -> bytes:
    """The microcode of a new program: the prefix, then the stock instructions after the first (the last has `end`)."""
    words = [w for ins in prefix() for w in F.encode(ins)]
    return struct.pack(f">{len(words)}I", *words) + tail


def program(head: bytes, tail: bytes) -> bytes:
    """A whole CgBinaryProgram built from a stock one.

    Args:
        head: The stock header, parameters and strings (`HEAD_BYTES`).
        tail: The stock microcode after its first instruction.

    Returns:
        The head with its total size, microcode size, slot count and register count updated, then the new microcode.
    """
    code = ucode(tail)
    out = bytearray(head)
    struct.pack_into(">I", out, TOTAL_SIZE_OFF, HEAD_BYTES + len(code))
    struct.pack_into(">I", out, UCODE_SIZE_OFF, len(code))
    struct.pack_into(">I", out, CONF_OFF, len(code) // 16)
    regs_at = CONF_OFF + 0x10
    old, = struct.unpack_from(">I", out, regs_at)
    struct.pack_into(">I", out, regs_at, (old & ~0xFF00) | REGISTERS << 8)
    return bytes(out) + code


def blobs() -> tuple[bytes, bytes]:
    """The two new programs (for the 15 bit picture with setting 49 bit 0 clear and set)."""
    return program(FP1_HEAD, FP1_TAIL), program(FP2_HEAD, FP2_TAIL)


def _align(n: int) -> int:
    return (n + 15) & ~15


def size() -> int:
    """Bytes the two programs take in the cave, each starting on 16 bytes."""
    one, two = blobs()
    return _align(len(one)) + len(two)


def build(cave_va: int) -> tuple[list[tuple[int, int, int, str]], int]:
    """The patches of the sharp picture, in the form every cave module returns.

    Args:
        cave_va: Where the two programs start (16 byte aligned).

    Returns:
        The (va, old, new, what) patches (the programs, the two TOC slots, the filter word) and the bytes used
        from `cave_va`.
    """
    one, two = blobs()
    second = cave_va + _align(len(one))
    patches = []
    for base, blob in ((cave_va, one), (second, two)):
        padded = blob + b"\0" * (-len(blob) % 4)
        for i, (word,) in enumerate(struct.iter_unpack(">I", padded)):
            if word:  # the cave is zero already
                patches.append((base + 4 * i, 0, word, "sharp picture program"))
    patches.append((TOC_FP1, FP1_VA, cave_va, "TOC: the 15 bit picture program (setting 49 bit 0 clear) is the sharp one"))
    patches.append((TOC_FP2, FP2_VA, second, "TOC: the 15 bit picture program (setting 49 bit 0 set) is the sharp one"))
    patches.append((FILTER_VA, FILTER_STOCK, FILTER_NEW, "li r31,2: the 15 bit picture is always filtered LINEAR"))
    return patches, _align(len(one)) + len(two)
