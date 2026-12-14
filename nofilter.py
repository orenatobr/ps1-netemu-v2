"""Patches that remove the filtering of the emulated PS1 picture: every stretch of it is nearest neighbour.

The picture reaches the screen in two draws of the RSX (found by running the display function, `tests/ppcsim.py`):

  1. The part of the 1024x512 VRAM the game displays (A1R5G5B5, or B8 for the 24 bit pictures of FMVs) is drawn with
     the colour program `fp1`/`fp2` (`fp3`/`fp4` for 24 bit) into a 720x512 A8R8G8B8 buffer. The 15 bit picture asked
     for LINEAR filtering (`r31 = 2 - flag`, nearest only for an interlaced field), so every edge of a game pixel was
     smeared over about a pixel before the second draw.
  2. That buffer is drawn on the 1280x720 screen. Screen Mode "Normal" used `vp1` + `fp5`, a shader that blends
     the two nearest texels with a cosine weight (taps at integer coordinates, NEAREST); `vp1` adds half a texel to u
     for it. "Full Screen" used `vp0` + `fp0` (a plain texture read) with the LINEAR filter.

The two LINEAR filters become NEAREST (`li r31,1`; `li r6,1` and `li r7,1` of the filter call of Full Screen), and
Normal binds the pair Full Screen already uses, `vp0` + `fp0`, by pointing the two TOC slots the init code reads
(`0x1bc664`, `0x1bc668`) at them. No new shader and no new microcode: only programs the emulator already draws with. The
constant NEAREST filters of the 24 bit picture and of the interlaced field are untouched.

What this does not do: the scale from the game to the screen is almost never a whole number (320 wide to 960 is 3x, but
240 lines to 720 is 3.1x, 512 wide to 960 is 1.9x), so with no blending some game pixels are one output pixel wider
than the next. That is what nearest neighbour is; it is the price of having no blur.
"""
from __future__ import annotations

TOC = 0x1C3D30
VP_SLOT, FP_SLOT = TOC - 30412, TOC - 30408  # the programs of the second draw in Normal: read once, at init
VP0, FP0 = 0x1BE864, 0x1BEBA4  # the vertex program and the plain texture read Full Screen draws with
VP1, FP5 = 0x1BE9D4, 0x1BFC24  # the stock programs of Normal: (u + 0.5) and the cosine blend

FILTER_VA = 0x114214  # stock: subfic r31,r31,2 (r31 = 2 - flag: LINEAR, or NEAREST for an interlaced field)
FULL_MIN_VA, FULL_MAG_VA = 0x115D78, 0x115D7C  # stock: li r6,2 / li r7,2, the min and mag of the Full Screen filter call

PATCHES = (
    (FILTER_VA, 0x23FF0002, 0x3BE00001, "li r31,1: the 15 bit picture is always filtered NEAREST"),
    (FULL_MIN_VA, 0x38C00002, 0x38C00001, "li r6,1: Full Screen min filter NEAREST"),
    (FULL_MAG_VA, 0x38E00002, 0x38E00001, "li r7,1: Full Screen mag filter NEAREST"),
    (VP_SLOT, VP1, VP0, "TOC: the second draw of Normal uses the plain vertex program"),
    (FP_SLOT, FP5, FP0, "TOC: the second draw of Normal uses the plain texture read, not the cosine blend"),
)
