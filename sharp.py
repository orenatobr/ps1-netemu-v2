"""Sharp bilinear picture: the stretch of the 720x512 buffer to the screen keeps game pixels crisp without uneven widths.

The picture is drawn twice by the RSX (README, feature 15). The first draw is a 1:1 colour conversion into a corner of
a 720x512 buffer; the second draw is the only one that scales it, with the texture coordinate in texels (the buffer is
`A8R8G8B8|LN|UN`, unnormalised). Full Screen draws it with `vp0` + `fp0`, a single `TEX R0, f[TEX0], tex0`, and the
LINEAR filter, which blurs every pixel edge because the scale (3x for a 320 wide game) never makes the pixels line up.
Nearest neighbour (v2.29 `29D`) is crisp but a scale that is not a whole number (240 lines to 720 is 3.1x, 512 wide to
960 is 1.9x) gives pixels of two sizes, which looks like a grid.

This is DuckStation's "Bilinear (Sharp)": the texture coordinate is pulled to the middle of the texel everywhere
but in a band one output pixel wide around each texel edge, and the hardware bilinear filter then blends only inside
that band. With u in texels, b = floor(u + 0.5) the nearest edge, d = u - b in [-0.5, 0.5) and s the output pixels per
texel (1 / |du/dx|, from the derivative of the interpolated coordinate), the shader samples at `b + clamp(d * s, -0.5, 0.5)`,
and the same for v with 1 / |dv/dy|. Whatever the game's width or Screen Mode, the transition is one pixel, so the
picture is as sharp as nearest and as even as bilinear. s is kept inside [1, 16] so a bad derivative cannot make NaNs.

How it is wired:

  * the init code reads the program of the second draw of Full Screen from the TOC slot `0x1bc63c` (it holds `fp0`;
    one reader, `0x116a48`) and uploads its microcode with the size the program header gives, so pointing the slot to a
    new, longer program in the cave is all it takes. The filter of Full Screen is LINEAR already;
  * Normal (`vp1` + `fp5`, a cosine blend taking two NEAREST taps; `vp1` adds half a texel to u) is switched to the same
    program: the slots `0x1bc664` and `0x1bc668` (read once at init, `0x117180`, `0x117200`) name `vp0` and the new
    program, and its filter, an inline command built at `0x1155b4` (`lis r0,0x0101`, NEAREST), becomes LINEAR
    (`lis r0,0x0202`). The first draw is not touched: NEAREST there (`li r31,1`) black-screened Chrono Cross.
"""
from __future__ import annotations

import struct

import fpasm as F

FP0_VA = 0x1BEBA4  # stock CgBinaryProgram of the second draw of Full Screen: one instruction, TEX R0, f[TEX0], tex0
VP0, VP1, FP5 = 0x1BE864, 0x1BE9D4, 0x1BFC24
FS_SLOT = 0x1BC63C  # TOC slot the init code reads the Full Screen program from (stock: FP0_VA)
N_VP_SLOT, N_FP_SLOT = 0x1BC664, 0x1BC668  # TOC slots of the second draw of Normal (stock: VP1, FP5)
N_FILTER_VA = 0x1155B4  # stock: lis r0,0x0101 (min = mag = NEAREST of the inline filter command of Normal)
N_FILTER_STOCK, N_FILTER_NEW = 0x3C000101, 0x3C000202
HEAD_BYTES = 0x100  # header, parameters and strings; the microcode starts right after
UCODE_SIZE_OFF, TOTAL_SIZE_OFF = 0x18, 0x08  # header fields: microcode size, total size
CONF_OFF = 0xE0  # the fragment program configuration: +0 slots, +0x10 (register count << 8 | flags)
REGISTERS = 6  # R0..R5 are used
S_MIN, S_MAX = 1.0, 16.0  # output pixels per texel is kept inside this range

FP0_HEAD = bytes.fromhex(
    "00001b5c00000006000001100000000300000020000000e00000001000000100"
    "0000041600000c9400001005ffffffff000000ba0000000000000000000000b0"
    "000010010000000000000001000000000000042c0000080000001006ffffffff"
    "000000c300000000000000000000000000001001000000010000000100000000"
    "0000041800000ac500001005ffffffff000000d10000000000000000000000cb"
    "00001002000000020000000100000000544558434f4f52443000746578636f6f"
    "7264007465787475726500434f4c4f52006f436f6c6f72000000000000000000"
    "0000000100004000000000000001ffff00000200000000000000000000000000"
)
# the one stock instruction (TEX R0, f[TEX0], tex0, end): 9e011700c8011c9dc8000001c800bfe1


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
        F.Inst("TEX", 0, "xyzw", (F.R(3),), None, 0),  # the stock instruction, on the new coordinate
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


def ucode() -> bytes:
    """The microcode of the new program: the prefix, the last instruction (the TEX) with the end flag."""
    words = F.assemble(prefix())
    return struct.pack(f">{len(words)}I", *words)


def program() -> bytes:
    """The whole CgBinaryProgram, built from the stock `fp0`.

    Returns:
        The stock head with its total size, microcode size, slot count and register count updated, then the new microcode.
    """
    code = ucode()
    out = bytearray(FP0_HEAD)
    struct.pack_into(">I", out, TOTAL_SIZE_OFF, HEAD_BYTES + len(code))
    struct.pack_into(">I", out, UCODE_SIZE_OFF, len(code))
    struct.pack_into(">I", out, CONF_OFF, len(code) // 16)
    regs_at = CONF_OFF + 0x10
    old, = struct.unpack_from(">I", out, regs_at)
    struct.pack_into(">I", out, regs_at, (old & ~0xFF00) | REGISTERS << 8)
    return bytes(out) + code


def size() -> int:
    """Bytes the program takes in the cave."""
    return len(program())


def build(cave_va: int) -> tuple[list[tuple[int, int, int, str]], int]:
    """The patches of the sharp picture, in the form every cave module returns.

    Args:
        cave_va: Where the program starts (16 byte aligned).

    Returns:
        The (va, old, new, what) patches (the program, the three TOC slots, the filter word of Normal) and the bytes
        used from `cave_va`.
    """
    blob = program()
    padded = blob + b"\0" * (-len(blob) % 4)
    patches = [(cave_va + 4 * i, 0, word, "sharp picture program")
               for i, (word,) in enumerate(struct.iter_unpack(">I", padded)) if word]  # the cave is zero already
    patches += [
        (FS_SLOT, FP0_VA, cave_va, "TOC: the second draw of Full Screen uses the sharp program"),
        (N_VP_SLOT, VP1, VP0, "TOC: the second draw of Normal uses the plain vertex program"),
        (N_FP_SLOT, FP5, cave_va, "TOC: the second draw of Normal uses the sharp program, not the cosine blend"),
        (N_FILTER_VA, N_FILTER_STOCK, N_FILTER_NEW, "lis r0,0x0202: the second draw of Normal is filtered LINEAR"),
    ]
    return patches, len(blob)
