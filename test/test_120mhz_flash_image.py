#!/usr/bin/env python3
"""Tests for the image header values esptool gets with 120 MHz flash."""

import ast
import unittest
from pathlib import Path


BUILDER_DIR = Path(__file__).resolve().parent.parent / "builder"
MAIN_FUNCTIONS = (
    "_get_board_memory_type",
    "_normalize_frequency",
    "_get_board_f_flash",
    "_get_board_f_image",
    "_get_board_flash_mode",
)


def _parse(path):
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _load_functions(path, names):
    """Load functions without importing the script's SCons/PlatformIO side effects."""
    nodes = [n for n in _parse(path).body if isinstance(n, ast.FunctionDef) and n.name in names]
    missing = set(names) - {n.name for n in nodes}
    if missing:
        raise AssertionError(f"{', '.join(sorted(missing))} not found in {path.name}")
    namespace = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


ESPIDF_PATH = BUILDER_DIR / "frameworks" / "espidf.py"
_main = _load_functions(BUILDER_DIR / "main.py", MAIN_FUNCTIONS)
configure = _load_functions(ESPIDF_PATH, ("configure_120mhz_flash_image",))["configure_120mhz_flash_image"]


class FakeEnvironment:
    def __init__(self, mode="qio", f_flash="80000000L", board=None):
        self.board = {"build.flash_mode": mode, **(board or {})}
        self.variables = {"BOARD_FLASH_MODE": mode, "BOARD_F_FLASH": f_flash, "PIOFRAMEWORK": "espidf"}

    def BoardConfig(self):
        return self.board

    def subst(self, value):
        return self.variables[value.lstrip("$")]

    def Replace(self, **variables):
        self.variables.update(variables)


def image_settings(env, sdk_config):
    """The flash mode and frequency main.py passes to esptool."""
    configure(env, sdk_config)
    return _main["_get_board_flash_mode"](env), _main["_get_board_f_image"](env)


class Test120MhzFlashImage(unittest.TestCase):
    AT_120M = {"ESPTOOLPY_FLASHFREQ_120M": True, "BOOTLOADER_FLASH_DC_AWARE": True}

    def test_120mhz_uses_dout_and_80m(self):
        for mode in ("qio", "qout", "dio", "dout"):
            for f_flash in ("80000000L", "120000000L"):
                with self.subTest(mode=mode, f_flash=f_flash):
                    env = FakeEnvironment(mode, f_flash)
                    self.assertEqual(image_settings(env, self.AT_120M), ("dout", "80m"))

    def test_120mhz_without_dc_aware_keeps_the_mode(self):
        sdk_config = {"ESPTOOLPY_FLASHFREQ_120M": True, "BOOTLOADER_FLASH_DC_AWARE": False}
        self.assertEqual(image_settings(FakeEnvironment(f_flash="120000000L"), sdk_config), ("dio", "80m"))

    def test_other_frequencies_keep_the_board_settings(self):
        for sdk_config in (
            {},
            {"BOOTLOADER_FLASH_DC_AWARE": True},
            {"BOOTLOADER_FLASH_DC_AWARE": True, "ESPTOOLPY_FLASHFREQ_80M": True, "ESPTOOLPY_FLASHFREQ_120M": False},
        ):
            for mode, expected in {"qio": "dio", "qout": "dio", "dio": "dio", "dout": "dout"}.items():
                with self.subTest(sdk_config=sdk_config, mode=mode):
                    env = FakeEnvironment(mode, "40000000L")
                    self.assertEqual(image_settings(env, sdk_config), (expected, "40m"))

    def test_f_image_has_priority(self):
        env = FakeEnvironment(board={"build.f_image": "40000000L"})
        self.assertEqual(image_settings(env, self.AT_120M), ("dout", "40m"))

    def test_opi_flash_stays_dout(self):
        env = FakeEnvironment(board={"build.memory_type": "opi_opi"})
        self.assertEqual(image_settings(env, {}), ("dout", "80m"))

    def test_applied_before_the_bootloader_is_built(self):
        """build_bootloader() clones the environment, so later changes would be lost."""
        lines = {}
        for statement in _parse(ESPIDF_PATH).body:
            if isinstance(statement, ast.FunctionDef):
                continue
            for node in ast.walk(statement):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    lines.setdefault(node.func.id, node.lineno)
        self.assertLess(lines["get_sdk_configuration"], lines["configure_120mhz_flash_image"])
        self.assertLess(lines["configure_120mhz_flash_image"], lines["build_bootloader"])


if __name__ == "__main__":
    unittest.main()
