"""The fragment program assembler: field layout, symbolic encoding against the stock compiler's own words, and a
decode/encode round trip over every instruction of the emulator's programs (needs PS1_NETEMU_SELF for the last)."""
import os
import random
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import fpasm as F
import ps1_netemu_patch as P

# the CgBinaryProgram of every fragment program of the emulator (virtual address)
STOCK_PROGRAMS = (0x1BEBA4, 0x1BECB4, 0x1BEEA4, 0x1BF214, 0x1BF6B4, 0x1BFC24, 0x1BFEE4, 0x1C08D4, 0x1C09E4, 0x1C0D94,
                  0x1C1484, 0x1C1B84, 0x1C1DE4, 0x1C2054, 0x1C23C4)
needs_stock = pytest.mark.skipif("PS1_NETEMU_SELF" not in os.environ, reason="stock SELF not provided")


def stock_words(elf: bytes, va: int) -> tuple[int, ...]:
    """The microcode words of the program at `va` (header: size at +0x18, offset at +0x1c)."""
    off = P._va_to_off(elf, va)
    size, code = struct.unpack(">II", elf[off + 0x18:off + 0x20])
    return struct.unpack(f">{size // 4}I", elf[off + code:off + code + size])


@pytest.mark.parametrize("layout", F.LAYOUT)
def test_every_word_layout_covers_exactly_32_bits(layout):
    assert sum(width for _, width in layout) == 32


def test_pack_and_unpack_are_inverses():
    rng = random.Random(1)
    for layout in F.LAYOUT:
        for _ in range(200):
            word = rng.getrandbits(32)
            assert F.pack(F.unpack(word, layout), layout) == word


def test_pack_refuses_a_value_that_does_not_fit():
    with pytest.raises(ValueError, match="does not fit"):
        F.pack({"dest": 64}, F.OPDEST)


def test_a_constant_block_round_trips_through_the_half_swapped_form():
    block = (255.0, 0.5, -0.25, 16.0)
    assert F.const_values(F.const_words(block)) == list(block)
    assert F.const_words((255.0, 0.5, 0.0, 0.0))[:2] == [0x437F, 0x3F00]  # as the stock fp1 stores them


def test_the_opcode_numbers_are_the_ones_the_stock_programs_use():
    assert (F.OPCODE["MOV"], F.OPCODE["MUL"], F.OPCODE["ADD"], F.OPCODE["MAD"]) == (1, 2, 3, 4)
    assert (F.OPCODE["FLR"], F.OPCODE["TEX"], F.OPCODE["RCP"]) == (0x11, 0x17, 0x1A)  # the stock FLR and TEX words show 0x11, 0x17
    assert (F.OPCODE["MIN"], F.OPCODE["MAX"], F.OPCODE["DDX"], F.OPCODE["DDY"]) == (8, 9, 0x15, 0x16)


@pytest.mark.parametrize("ins,stock", [
    # fp1: TEX R0, f[TEX0], tex0 (interpolant source: attribute 4 and the perspective flag in SRC2)
    (F.Inst("TEX", 0, "xyzw", (F.TEX0(),), None, 0), [0x9E001700, 0xC8011C9D, 0xC8000001, 0xC800BFE1]),
    # fp1: MAD R0, R0, #c.xxxx, #c.yyyy with c = (255, 0.5)
    (F.Inst("MAD", 0, "xyzw", (F.R(0), F.C("x"), F.C("y")), (255.0, 0.5, 0.0, 0.0)),
     [0x1E000400, 0xC8001C9D, 0x00020000, 0xAA020000, 0x437F, 0x3F00, 0, 0]),
    # fp12: MOV R0.xy, f[TEX0]
    (F.Inst("MOV", 0, "xy", (F.TEX0(),)), [0x86000100, 0xC8011C9D, 0xC8000001, 0xC800BFE1]),
    # fp12: the last instruction, TEX R0, R0, tex0 with the end flag
    (F.Inst("TEX", 0, "xyzw", (F.R(0),), None, 0, True), [0x1E011700, 0xC8001C9D, 0xC8000001, 0xC8000001]),
])
def test_symbolic_encoding_matches_the_stock_compilers_words(ins, stock):
    assert F.encode(ins) == stock


def test_a_constant_without_a_block_or_a_block_without_a_constant_is_refused():
    with pytest.raises(ValueError, match="mismatch"):
        F.encode(F.Inst("ADD", 0, "x", (F.R(0), F.C("x"))))
    with pytest.raises(ValueError, match="mismatch"):
        F.encode(F.Inst("ADD", 0, "x", (F.R(0), F.R(1)), (1.0, 0.0, 0.0, 0.0)))


def test_the_last_instruction_of_a_program_gets_the_end_flag():
    words = F.assemble([F.Inst("MOV", 0, "x", (F.R(1),)), F.Inst("MOV", 2, "y", (F.R(3),))])
    first, second = F.split(words)
    assert F.fields(first[0])[0]["end"] == 0 and F.fields(second[0])[0]["end"] == 1


def test_the_description_names_op_mask_and_sources():
    words = F.encode(F.Inst("ADD", 3, "xy", (F.TEX0("xy"), F.R(2, neg=True))))
    assert F.describe(words) == "ADD R3.xy f[TEX0].xyyy, -R2, R0"


@needs_stock
def test_every_stock_instruction_survives_decode_then_encode():
    stock = P.unpack(Path(os.environ["PS1_NETEMU_SELF"]).read_bytes())
    count = 0
    for va in STOCK_PROGRAMS:
        words = stock_words(stock, va)
        for ins, consts in F.split(words):
            assert F.words_of(F.fields(ins)) == ins
            count += 1
            assert (consts is not None) == F.uses_const(F.fields(ins))
    assert count > 500


@needs_stock
def test_every_stock_program_ends_exactly_at_its_microcode_size():
    stock = P.unpack(Path(os.environ["PS1_NETEMU_SELF"]).read_bytes())
    for va in STOCK_PROGRAMS:
        words = stock_words(stock, va)
        used = sum(8 if c is not None else 4 for _, c in F.split(words))
        assert used == len(words), hex(va)
