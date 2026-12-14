"""A tiny assembler and disassembler for RSX (NV40) fragment programs, as stored in a CgBinaryProgram.

An instruction is four 32-bit words (OPDEST, SRC0, SRC1, SRC2). In the file each word is big endian with its two 16-bit
halves swapped, which is the form the RSX reads. A source that is a constant is followed by one more block of four
floats (also half swapped) holding the constants of that instruction. The bit layout comes from the public RPCS3
decoder (`RSXFragmentProgram.h`); `tests/test_fpasm.py` checks it against every instruction of the stock emulator's own
programs (decode then encode must give the same bits).

Only what `sharp.py` needs is offered in symbolic form (`Src`, `Inst`); `fields`/`pack` give the raw bit access.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

# (name, bit width) from the least significant bit up, one list per word
OPDEST = (("end", 1), ("dest", 6), ("fp16", 1), ("set_cond", 1), ("mask", 4), ("attr", 4), ("tex", 4), ("exp_tex", 1),
          ("prec", 2), ("opcode", 6), ("no_dest", 1), ("sat", 1))
SRC0 = (("type", 2), ("reg", 6), ("fp16", 1), ("swz", 8), ("neg", 1), ("exec_lt", 1), ("exec_eq", 1), ("exec_gt", 1),
        ("cond_swz", 8), ("abs", 1), ("cond_mod", 1), ("cond_reg", 1))
SRC1 = (("type", 2), ("reg", 6), ("fp16", 1), ("swz", 8), ("neg", 1), ("abs", 1), ("p0", 3), ("p1", 3), ("p2", 3),
        ("scale", 3), ("opcode_hi", 1))
SRC2 = (("type", 2), ("reg", 6), ("fp16", 1), ("swz", 8), ("neg", 1), ("abs", 1), ("addr", 11), ("use_index", 1),
        ("persp", 1))
LAYOUT = (OPDEST, SRC0, SRC1, SRC2)

OPS = ("NOP", "MOV", "MUL", "ADD", "MAD", "DP3", "DP4", "DST", "MIN", "MAX", "SLT", "SGE", "SLE", "SGT", "SNE", "SEQ",
       "FRC", "FLR", "KIL", "PK4", "UP4", "DDX", "DDY", "TEX", "TXP", "TXD", "RCP", "RSQ", "EX2", "LG2", "LIT", "LRP",
       "STR", "SFL", "COS", "SIN", "PK2", "UP2", "POW", "PKB", "UPB", "PK16", "UP16", "BEM", "PKG", "UPG", "DP2A", "TXL",
       "NULL", "TXB", "NULL", "TEXBEM", "TXPBEM", "BEMLUM", "REFL", "TIMESWTEX", "DP2", "NRM", "DIV", "DIVSQ", "LIF",
       "FENCT", "FENCB", "NULL", "BRK", "CAL", "IFE", "LOOP", "REP", "RET")
OPCODE = {name: i for i, name in enumerate(OPS) if name != "NULL"}
TEMP, INPUT, CONST = 0, 1, 2  # source register types
ATTR_TEX0 = 4  # f[TEX0] in the attribute field
IDENT = 0b11100100  # swizzle xyzw: x=0 y=1 z=2 w=3, two bits each from the low end
# The condition fields every stock instruction carries when it always executes: all three flags set, identity swizzle
COND_ALWAYS = 0b111
INPUT_ADDR = 2044  # SRC2.addr the stock compiler writes next to an interpolant source
# Unused source slots of the stock compiler: SRC1/SRC2 reading R0 with the identity swizzle and nothing else
FILLER = 0xC8000001


def swap16(word: int) -> int:
    """Swap the two 16-bit halves of a word (the file form and the field form are each other's swap)."""
    return ((word & 0xFFFF) << 16) | (word >> 16)


def unpack(word: int, layout: tuple) -> dict[str, int]:
    """The named bit fields of a word in field form."""
    out, shift = {}, 0
    for name, width in layout:
        out[name] = (word >> shift) & ((1 << width) - 1)
        shift += width
    return out


def pack(values: dict[str, int], layout: tuple) -> int:
    """The inverse of `unpack`; refuses a value that does not fit its field."""
    word, shift = 0, 0
    for name, width in layout:
        v = values.get(name, 0)
        if not 0 <= v < (1 << width):
            raise ValueError(f"{name}={v} does not fit {width} bits")
        word |= v << shift
        shift += width
    return word


def fields(words: tuple[int, ...] | list[int]) -> list[dict[str, int]]:
    """The four field dicts of the instruction at `words` (file form)."""
    return [unpack(swap16(w), lay) for w, lay in zip(words, LAYOUT, strict=True)]


def words_of(parts: list[dict[str, int]]) -> list[int]:
    """The four file-form words of four field dicts."""
    return [swap16(pack(p, lay)) for p, lay in zip(parts, LAYOUT, strict=True)]


def opcode_of(parts: list[dict[str, int]]) -> int:
    """The 7 bit opcode: six bits in OPDEST and the high bit in SRC1."""
    return parts[0]["opcode"] | (parts[2]["opcode_hi"] << 6)


def uses_const(parts: list[dict[str, int]]) -> bool:
    """True when a source is a constant, which means a block of four floats follows the instruction."""
    return any(p["type"] == CONST for p in parts[1:])


def const_words(values: tuple[float, float, float, float]) -> list[int]:
    """Four floats as the half swapped words that follow an instruction."""
    return [swap16(struct.unpack(">I", struct.pack(">f", v))[0]) for v in values]


def const_values(words: list[int]) -> list[float]:
    """The four floats of a constant block."""
    return [struct.unpack(">f", struct.pack(">I", swap16(w)))[0] for w in words]


def swz(text: str) -> int:
    """'xy' -> swizzle bits; a short pattern repeats its last letter ('x' is xxxx)."""
    text = (text + text[-1] * 4)[:4]
    return sum("xyzw".index(c) << (2 * i) for i, c in enumerate(text))


def mask(text: str) -> int:
    """'xy' -> write mask bits."""
    return sum(1 << "xyzw".index(c) for c in text)


@dataclass(frozen=True)
class Src:
    """A source operand: a temporary `R<n>`, the interpolant `f[TEX0]` or the instruction's own constants."""

    kind: int  # TEMP, INPUT or CONST
    reg: int = 0
    swizzle: str = "xyzw"
    neg: bool = False
    abs: bool = False


def R(n: int, swizzle: str = "xyzw", neg: bool = False, abs: bool = False) -> Src:  # noqa: A002 - mirrors the ISA
    """Temporary register `n` (32 bit)."""
    return Src(TEMP, n, swizzle, neg, abs)


def TEX0(swizzle: str = "xyzw") -> Src:
    """The first texture coordinate interpolant."""
    return Src(INPUT, 0, swizzle)


def C(swizzle: str = "xxxx") -> Src:
    """The constant block that follows the instruction."""
    return Src(CONST, 0, swizzle)


@dataclass(frozen=True)
class Inst:
    """One symbolic instruction. `consts` is the block of four floats for a constant source, if any."""

    op: str
    dest: int  # temporary register number
    write: str  # components written, e.g. 'xy'
    srcs: tuple[Src, ...]
    consts: tuple[float, float, float, float] | None = None
    tex: int = 0
    end: bool = False
    extra: dict = field(default_factory=dict)


def encode(ins: Inst) -> list[int]:
    """The file-form words of one instruction.

    Args:
        ins: The instruction. Its `consts` must be given exactly when a source is a constant.

    Returns:
        Four words, plus four more when the instruction carries a constant block.

    Raises:
        ValueError: A constant block is missing or not needed, or a field value does not fit.
    """
    srcs = list(ins.srcs) + [None] * (3 - len(ins.srcs))
    parts: list[dict[str, int]] = [{}, {}, {}, {}]
    attr = 0
    for slot, s in enumerate(srcs):
        if s is None:  # an unused source reads R0 untouched, as the stock compiler writes it
            parts[slot + 1].update(type=TEMP, reg=0, swz=IDENT)
            continue
        parts[slot + 1].update(type=s.kind, reg=s.reg, swz=swz(s.swizzle), neg=int(s.neg), abs=int(s.abs))
        if s.kind == INPUT:
            attr = ATTR_TEX0
            if srcs[2] is not None:
                raise ValueError("an interpolant source needs SRC2 for its perspective flag")
            parts[3].update(addr=INPUT_ADDR, persp=1)  # what the stock compiler writes next to an interpolant
    parts[1].update(exec_lt=1, exec_eq=1, exec_gt=1, cond_swz=IDENT)  # always execute
    code = OPCODE[ins.op]
    parts[0].update(end=int(ins.end), dest=ins.dest, mask=mask(ins.write), attr=attr, tex=ins.tex,
                    opcode=code & 0x3F)
    parts[2].update(opcode_hi=code >> 6)
    parts[0].update(ins.extra.get("opdest", {}))
    words = words_of(parts)
    if (ins.consts is not None) != uses_const(parts):
        raise ValueError(f"{ins.op}: constants given/needed mismatch")
    if ins.consts is not None:
        words += const_words(ins.consts)
    return words


def assemble(program: list[Inst]) -> list[int]:
    """The words of a whole program; the last instruction gets the end flag."""
    if not program:
        raise ValueError("empty program")
    last = program[-1]
    marked = [*program[:-1], Inst(last.op, last.dest, last.write, last.srcs, last.consts, last.tex, True, last.extra)]
    return [w for ins in marked for w in encode(ins)]


def split(words: list[int] | tuple[int, ...]) -> list[tuple[list[int], list[int] | None]]:
    """Cut a program into (instruction words, constant words or None) following the constant blocks."""
    out: list[tuple[list[int], list[int] | None]] = []
    i = 0
    while i < len(words):
        ins = list(words[i:i + 4])
        i += 4
        if uses_const(fields(ins)):
            out.append((ins, list(words[i:i + 4])))
            i += 4
        else:
            out.append((ins, None))
        if fields(ins)[0]["end"]:
            break
    return out


def describe(ins: list[int], consts: list[int] | None = None) -> str:
    """A readable line for one instruction (for failures and for the tests' golden listings)."""
    f = fields(ins)
    op = OPS[opcode_of(f)]
    names = ("R", "f[TEX0]", "#c")

    def one(p: dict[str, int]) -> str:
        t = names[p["type"]] if p["type"] < 3 else "?"
        base = f"{t}{p['reg']}" if p["type"] == TEMP else t
        sw = "".join("xyzw"[(p["swz"] >> (2 * i)) & 3] for i in range(4))
        return ("-" if p["neg"] else "") + ("|" if p["abs"] else "") + base + (f".{sw}" if sw != "xyzw" else "") \
            + ("|" if p["abs"] else "")

    m = "".join(c for i, c in enumerate("xyzw") if f[0]["mask"] >> i & 1)
    text = f"{op} R{f[0]['dest']}.{m} " + ", ".join(one(p) for p in f[1:])
    if consts is not None:
        text += " " + str(const_values(consts))
    return text + (" END" if f[0]["end"] else "")
