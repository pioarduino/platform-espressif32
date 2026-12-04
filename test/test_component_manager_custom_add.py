import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "builder" / "frameworks"))
from component_manager import (
    ComponentHandler,
    ComponentLogger,
    ComponentManager,
    custom_component_add_fingerprint,
)


class FakeEnvironment:
    def __init__(self, custom_add, project_dir):
        self.custom_add = custom_add
        self.project_dir = str(project_dir)

    def GetProjectOption(self, name, default=None):
        return self.custom_add if name == "custom_component_add" else default

    def subst(self, value):
        if value == "$PIOFRAMEWORK":
            return "arduino"
        if value == "$PROJECT_DIR":
            return self.project_dir
        if value == "$PROJECT_SRC_DIR":
            return str(Path(self.project_dir) / "src")
        return value


class TestCustomComponentAdd(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.project_dir = self.root / "project"
        self.managed_dir = self.project_dir / "managed_components"
        self.libs_mcu_dir = self.root / "libs" / "esp32"
        self.lib_dir = self.libs_mcu_dir / "lib"
        self.managed_dir.mkdir(parents=True)
        self.lib_dir.mkdir(parents=True)

        self.build_file = self.libs_mcu_dir / "pioarduino-build.py"
        self.original = '''if "ZIGBEE_MODE_ZCZR" in flatten_cppdefines:
    env.Append(
        LIBS=[
            "-lesp-zigbee-core.zczr.release",
        ]
    )

env.Append(
    CPPPATH=[
        join(FRAMEWORK_SDK_DIR, "esp32", "include", "espressif__cjson", "cJSON"),
    ],
    LIBS=[
        "-lespressif__cjson",
        "-lc",
    ],
)
'''
        self.build_file.write_text(self.original, encoding="utf-8")

    def _make_manager(self, custom_add):
        env = FakeEnvironment(custom_add, self.project_dir)
        manager = ComponentManager.__new__(ComponentManager)
        manager.config = SimpleNamespace(
            env=env,
            arduino_libs_mcu=str(self.libs_mcu_dir),
            arduino_framework_dir=None,
            project_dir=str(self.project_dir),
            project_src_dir=str(self.project_dir / "src"),
            mcu="esp32",
        )
        manager.logger = ComponentLogger()
        manager.component_handler = ComponentHandler(manager.config, manager.logger)
        return manager

    def test_adds_lvgl_paths_and_lib_to_main_libs(self):
        lvgl_dir = self.managed_dir / "lvgl__lvgl"
        (lvgl_dir / "include").mkdir(parents=True)
        (lvgl_dir / "lvgl.h").write_text("// lvgl", encoding="utf-8")
        (self.lib_dir / "liblvgl__lvgl.a").write_bytes(b"!<arch>\n" + b"0" * 32)

        manager = self._make_manager("lvgl/lvgl@9.2.0")
        self.assertTrue(manager.apply_custom_component_add())

        result = self.build_file.read_text(encoding="utf-8")
        ast.parse(result)

        self.assertIn(repr(str(lvgl_dir / "include")), result)
        self.assertIn(repr(str(lvgl_dir)), result)
        # Added to main LIBS, not Zigbee LIBS
        zigbee_section, main_section = result.split("env.Append(", 1)
        self.assertNotIn("-llvgl__lvgl", zigbee_section)
        self.assertIn(repr("-llvgl__lvgl"), main_section)

    def test_includes_transitive_dependency_and_skips_builtin(self):
        # Built-in component already in pioarduino-build.py
        cjson_dir = self.managed_dir / "espressif__cjson"
        (cjson_dir / "cJSON").mkdir(parents=True)
        (cjson_dir / "cJSON" / "cJSON.h").write_text("// cjson", encoding="utf-8")
        (self.lib_dir / "libespressif__cjson.a").write_bytes(b"!<arch>\n" + b"0" * 32)

        # Direct component + transitive dependency
        port_dir = self.managed_dir / "espressif__esp_lvgl_port"
        (port_dir / "include").mkdir(parents=True)
        (self.lib_dir / "libespressif__esp_lvgl_port.a").write_bytes(b"!<arch>\n" + b"0" * 32)

        lvgl_dir = self.managed_dir / "lvgl__lvgl"
        (lvgl_dir / "include").mkdir(parents=True)
        (self.lib_dir / "liblvgl__lvgl.a").write_bytes(b"!<arch>\n" + b"0" * 32)

        manager = self._make_manager("espressif/esp_lvgl_port")
        self.assertTrue(manager.apply_custom_component_add())

        result = self.build_file.read_text(encoding="utf-8")
        ast.parse(result)

        self.assertIn(repr("-lespressif__esp_lvgl_port"), result)
        self.assertIn(repr("-llvgl__lvgl"), result)
        self.assertEqual(result.count('"-lespressif__cjson"'), 1)
        self.assertIn(repr(str(port_dir / "include")), result)
        self.assertIn(repr(str(lvgl_dir / "include")), result)

    def test_retains_header_only_dependency_without_archive(self):
        types_dir = self.managed_dir / "acme__types"
        (types_dir / "include").mkdir(parents=True)
        (types_dir / "include" / "types.h").write_text("// types", encoding="utf-8")

        port_dir = self.managed_dir / "espressif__esp_lvgl_port"
        (port_dir / "include").mkdir(parents=True)
        (self.lib_dir / "libespressif__esp_lvgl_port.a").write_bytes(b"!<arch>\n" + b"0" * 32)

        manager = self._make_manager("espressif/esp_lvgl_port")
        self.assertTrue(manager.apply_custom_component_add())

        result = self.build_file.read_text(encoding="utf-8")
        ast.parse(result)

        self.assertIn(repr(str(types_dir / "include")), result)
        self.assertNotIn("-lacme__types", result)
        self.assertIn(repr("-lespressif__esp_lvgl_port"), result)

    def test_uses_cmake_include_dirs_metadata_when_present(self):
        comp_dir = self.managed_dir / "acme__proto"
        (comp_dir / "include").mkdir(parents=True)
        (comp_dir / "protocol").mkdir(parents=True)
        (comp_dir / "CMakeLists.txt").write_text(
            'idf_component_register(SRCS "a.c" INCLUDE_DIRS "include" "protocol" PRIV_INCLUDE_DIRS "priv")\n',
            encoding="utf-8",
        )
        (self.lib_dir / "libacme__proto.a").write_bytes(b"!<arch>\n" + b"0" * 32)

        manager = self._make_manager("acme/proto")
        self.assertTrue(manager.apply_custom_component_add())

        result = self.build_file.read_text(encoding="utf-8")
        ast.parse(result)

        self.assertIn(repr(str((comp_dir / "include").resolve())), result)
        self.assertIn(repr(str((comp_dir / "protocol").resolve())), result)
        self.assertNotIn("acme__proto/priv", result)

    def test_preserves_unicode_paths_and_deduplicates(self):
        unicode_project = self.root / "proj_ümlaut"
        managed = unicode_project / "managed_components"
        comp_dir = managed / "acme__uni"
        (comp_dir / "include").mkdir(parents=True)

        env = FakeEnvironment("acme/uni", unicode_project)
        manager = ComponentManager.__new__(ComponentManager)
        manager.config = SimpleNamespace(
            env=env,
            arduino_libs_mcu=str(self.libs_mcu_dir),
            arduino_framework_dir=None,
            project_dir=str(unicode_project),
            project_src_dir=str(unicode_project / "src"),
            mcu="esp32",
        )
        manager.logger = ComponentLogger()
        manager.component_handler = ComponentHandler(manager.config, manager.logger)

        self.assertTrue(manager.apply_custom_component_add())
        first = self.build_file.read_text(encoding="utf-8")
        ast.parse(first)
        self.assertIn(repr(str(comp_dir / "include")), first)
        self.assertIn("proj_ümlaut", first)

        self.assertTrue(manager.apply_custom_component_add())
        second = self.build_file.read_text(encoding="utf-8")
        self.assertEqual(first, second)

    def test_custom_component_add_fingerprint(self):
        self.assertEqual(custom_component_add_fingerprint(FakeEnvironment(None, self.project_dir)), "")
        self.assertEqual(custom_component_add_fingerprint(FakeEnvironment("  \n ", self.project_dir)), "")
        fp_v1 = custom_component_add_fingerprint(FakeEnvironment("lvgl/lvgl@8.3.0", self.project_dir))
        fp_v2 = custom_component_add_fingerprint(FakeEnvironment("lvgl/lvgl@9.2.0", self.project_dir))
        fp_ws = custom_component_add_fingerprint(FakeEnvironment("  lvgl/lvgl@8.3.0 \n ", self.project_dir))
        self.assertEqual(fp_v1, fp_ws)
        self.assertNotEqual(fp_v1, fp_v2)

    def test_links_nested_static_archives_from_manifest(self):
        comp_dir = self.managed_dir / "acme__widget"
        (comp_dir / "include").mkdir(parents=True)
        (self.lib_dir / "libacme__widget.a").write_bytes(b"!<arch>\n" + b"0" * 32)
        (self.lib_dir / "libwidget_core.a").write_bytes(b"!<arch>\n" + b"0" * 32)
        (self.libs_mcu_dir / "custom_component_libs.json").write_text(
            json.dumps({"acme__widget": ["acme__widget", "widget_core"]}),
            encoding="utf-8",
        )

        manager = self._make_manager("acme/widget")
        self.assertTrue(manager.apply_custom_component_add())

        result = self.build_file.read_text(encoding="utf-8")
        ast.parse(result)
        self.assertIn(repr("-lacme__widget"), result)
        self.assertIn(repr("-lwidget_core"), result)

    def test_expands_cmake_variables_and_uses_evaluated_includes_manifest(self):
        comp_dir = self.managed_dir / "acme__varproto"
        (comp_dir / "include").mkdir(parents=True)
        (comp_dir / "protocol").mkdir(parents=True)
        (comp_dir / "CMakeLists.txt").write_text(
            'set(protocol_dir "protocol")\n'
            'idf_component_register(INCLUDE_DIRS "include" ${protocol_dir})\n',
            encoding="utf-8",
        )

        manager = self._make_manager("acme/varproto")
        self.assertTrue(manager.apply_custom_component_add())

        result = self.build_file.read_text(encoding="utf-8")
        ast.parse(result)
        self.assertIn(repr(str((comp_dir / "include").resolve())), result)
        self.assertIn(repr(str((comp_dir / "protocol").resolve())), result)

        # Also verify evaluated manifest overrides fallback, filters examples/demos, and ensures include/
        self.build_file.write_text(self.original, encoding="utf-8")
        evaluated_dir = str((comp_dir / "generated_inc").resolve())
        nested_configs_dir = str((comp_dir / "src" / "configs").resolve())
        (comp_dir / "generated_inc").mkdir(parents=True)
        (comp_dir / "src" / "configs").mkdir(parents=True)
        (comp_dir / "examples").mkdir(parents=True)
        (comp_dir / "demos").mkdir(parents=True)
        (self.libs_mcu_dir / "custom_component_includes.json").write_text(
            json.dumps({
                "acme__varproto": [
                    evaluated_dir,
                    nested_configs_dir,
                    str((comp_dir / "examples").resolve()),
                    str((comp_dir / "demos").resolve()),
                ]
            }),
            encoding="utf-8",
        )
        self.assertTrue(manager.apply_custom_component_add())
        result2 = self.build_file.read_text(encoding="utf-8")
        self.assertIn(repr(evaluated_dir), result2)
        self.assertIn(repr(nested_configs_dir), result2)
        self.assertIn(repr(str(comp_dir / "include")), result2)
        self.assertNotIn("examples", result2)
        self.assertNotIn("demos", result2)

    def test_idempotent_when_applied_twice(self):
        lvgl_dir = self.managed_dir / "lvgl__lvgl"
        (lvgl_dir / "include").mkdir(parents=True)
        (self.lib_dir / "liblvgl__lvgl.a").write_bytes(b"!<arch>\n" + b"0" * 32)

        manager = self._make_manager("lvgl/lvgl")
        self.assertTrue(manager.apply_custom_component_add())
        first = self.build_file.read_text(encoding="utf-8")
        self.assertTrue(manager.apply_custom_component_add())
        second = self.build_file.read_text(encoding="utf-8")
        self.assertEqual(first, second)

    def test_custom_component_add_fingerprint(self):
        self.assertEqual(custom_component_add_fingerprint(FakeEnvironment(None, self.project_dir)), "")
        self.assertEqual(custom_component_add_fingerprint(FakeEnvironment("  \n ", self.project_dir)), "")
        fp_v1 = custom_component_add_fingerprint(FakeEnvironment("lvgl/lvgl@8.3.0", self.project_dir))
        fp_v2 = custom_component_add_fingerprint(FakeEnvironment("lvgl/lvgl@9.2.0", self.project_dir))
        fp_ws = custom_component_add_fingerprint(FakeEnvironment("  lvgl/lvgl@8.3.0 \n ", self.project_dir))
        self.assertEqual(fp_v1, fp_ws)
        self.assertNotEqual(fp_v1, fp_v2)

    def test_links_nested_static_archives_from_manifest(self):
        comp_dir = self.managed_dir / "acme__widget"
        (comp_dir / "include").mkdir(parents=True)
        (self.lib_dir / "libacme__widget.a").write_bytes(b"!<arch>\n" + b"0" * 32)
        (self.lib_dir / "libwidget_core.a").write_bytes(b"!<arch>\n" + b"0" * 32)
        (self.libs_mcu_dir / "custom_component_libs.json").write_text(
            json.dumps({"acme__widget": ["acme__widget", "widget_core"]}),
            encoding="utf-8",
        )

        manager = self._make_manager("acme/widget")
        self.assertTrue(manager.apply_custom_component_add())

        result = self.build_file.read_text(encoding="utf-8")
        ast.parse(result)
        self.assertIn(repr("-lacme__widget"), result)
        self.assertIn(repr("-lwidget_core"), result)

    def test_expands_cmake_variables_and_uses_evaluated_includes_manifest(self):
        comp_dir = self.managed_dir / "acme__varproto"
        (comp_dir / "include").mkdir(parents=True)
        (comp_dir / "protocol").mkdir(parents=True)
        (comp_dir / "CMakeLists.txt").write_text(
            'set(protocol_dir "protocol")\n'
            'idf_component_register(INCLUDE_DIRS "include" ${protocol_dir})\n',
            encoding="utf-8",
        )

        manager = self._make_manager("acme/varproto")
        self.assertTrue(manager.apply_custom_component_add())

        result = self.build_file.read_text(encoding="utf-8")
        ast.parse(result)
        self.assertIn(repr(str((comp_dir / "include").resolve())), result)
        self.assertIn(repr(str((comp_dir / "protocol").resolve())), result)

        # Also verify evaluated manifest overrides fallback, filters examples/demos, and ensures include/
        self.build_file.write_text(self.original, encoding="utf-8")
        evaluated_dir = str((comp_dir / "generated_inc").resolve())
        nested_configs_dir = str((comp_dir / "src" / "configs").resolve())
        (comp_dir / "generated_inc").mkdir(parents=True)
        (comp_dir / "src" / "configs").mkdir(parents=True)
        (comp_dir / "examples").mkdir(parents=True)
        (comp_dir / "demos").mkdir(parents=True)
        (self.libs_mcu_dir / "custom_component_includes.json").write_text(
            json.dumps({
                "acme__varproto": [
                    evaluated_dir,
                    nested_configs_dir,
                    str((comp_dir / "examples").resolve()),
                    str((comp_dir / "demos").resolve()),
                ]
            }),
            encoding="utf-8",
        )
        self.assertTrue(manager.apply_custom_component_add())
        result2 = self.build_file.read_text(encoding="utf-8")
        self.assertIn(repr(evaluated_dir), result2)
        self.assertIn(repr(nested_configs_dir), result2)
        self.assertIn(repr(str(comp_dir / "include")), result2)
        self.assertNotIn("examples", result2)
        self.assertNotIn("demos", result2)


if __name__ == "__main__":
    unittest.main()
