"""The remote console drops only the ControlStatus bullet from every translation."""

import json
from pathlib import Path

import pytest

from windows_mcp.remote.server import CONTROL_TOOL, strip_control_guidance

LANGUAGE_DIR = Path(__file__).resolve().parents[1] / "src" / "windows_mcp" / "language"


def _instructions():
    for path in sorted(LANGUAGE_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        for variant in data["variants"]:
            if variant.get("instructions"):
                yield pytest.param(variant["instructions"], id=f"{path.stem}-{variant['tags'][0]}")


def _bullets(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("- ")]


@pytest.mark.parametrize("text", list(_instructions()))
def test_strip_removes_only_the_control_bullet(text):
    stripped = strip_control_guidance(text)

    assert CONTROL_TOOL in text
    assert CONTROL_TOOL not in stripped
    assert len(_bullets(stripped)) == len(_bullets(text)) - 1
    # The paragraph after the bullet list (PowerShell, FileSystem, ...) stays.
    assert text.rstrip().splitlines()[-1] == stripped.rstrip().splitlines()[-1]


def test_strip_keeps_text_without_control_bullet():
    text = "Intro.\n\n- First step\n  continues here.\n- Second step\n\nOutro."
    assert strip_control_guidance(text) == text
