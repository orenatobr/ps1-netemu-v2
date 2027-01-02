"""Package metadata: the XMB column the app lands in comes from CATEGORY in PARAM.SFO."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

SFO = Path(__file__).resolve().parents[1] / "installer" / "pkg" / "sfo.xml"

# Codes the PS3 accepts (RPCS3 PSF.cpp, same check as the firmware).
VALID = {"GD", "DG", "HG", "AM", "AP", "AS", "AT", "AV", "BV", "WT", "HM", "CB", "SF",
         "2P", "2G", "1P", "PP", "MN", "PE", "2D", "SD", "MS"}


def _value(name: str) -> str:
    for v in ET.parse(SFO).getroot().iter("value"):
        if v.get("name") == name:
            return (v.text or "").strip()
    raise AssertionError(f"{name} missing from {SFO}")


def test_category_is_a_code_the_console_accepts() -> None:
    assert _value("CATEGORY") in VALID


def test_category_puts_the_app_in_the_video_column() -> None:
    # HG (the old value) groups the app with the PS3 PSN games in the Game column.
    assert _value("CATEGORY") == "AV"
