import ast
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "builder" / "frameworks"))
from component_manager import LibraryIgnoreHandler


class FakeEnvironment:
    def __init__(self, ignored):
        self.ignored = ignored

    def GetProjectOption(self, name, default=None):
        return self.ignored if name == "lib_ignore" else default

    def subst(self, value):
        return "arduino" if value == "$PIOFRAMEWORK" else value


class TestLibraryIgnoreHandler(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.build_file = self.directory / "pioarduino-build.py"
        self.original = '''env.Append(CPPPATH=[
    join(FRAMEWORK_SDK_DIR, "esp32c6", "include", "espressif__esp-zigbee-lib", "include"),
    join(FRAMEWORK_SDK_DIR, "esp32c6", "include", "espressif__esp_matter", "connectedhomeip", "include"),
    join(FRAMEWORK_SDK_DIR, "esp32c6", "include", "esp_matter", "data_model"),
    join(FRAMEWORK_SDK_DIR, "esp32c6", "include", "esp_matter_console"),
    join(FRAMEWORK_SDK_DIR, "esp32c6", "include", "esp_matter_bridge"),
    join(FRAMEWORK_SDK_DIR, "esp32c6", "include", "espressif__esp_video", "include"),
    join(FRAMEWORK_SDK_DIR, "esp32c6", "include", "espressif__esp-sr", "include"),
    join(FRAMEWORK_SDK_DIR, "esp32c6", "include", "esp_system", "include"),
])
env.Append(LIBS=["-lespressif__esp_matter", "-lesp-zigbee.release"])
'''
        self.build_file.write_text(self.original, encoding="utf-8")

    def process(self, ignored):
        config = SimpleNamespace(
            env=FakeEnvironment(ignored), arduino_libs_mcu=str(self.directory),
            arduino_framework_dir=None, mcu="esp32c6",
        )
        logger = SimpleNamespace(log_change=lambda message: None)
        handler = LibraryIgnoreHandler(config, logger)
        handler.handle_lib_ignore()
        result = self.build_file.read_text(encoding="utf-8")
        ast.parse(result)
        return result

    def test_removes_only_selected_component_includes(self):
        cases = {
            "Zigbee": ("espressif__esp-zigbee-lib",),
            "Matter": ("espressif__esp_matter", "esp_matter", "esp_matter_console", "esp_matter_bridge"),
            "ESP_Video": ("espressif__esp_video",),
            "ESP_SR": ("espressif__esp-sr",),
        }
        for library, components in cases.items():
            with self.subTest(library=library):
                self.build_file.write_text(self.original, encoding="utf-8")
                result = self.process([library])
                for names in cases.values():
                    for name in names:
                        entry = f'"include", "{name}"'
                        if name in components:
                            self.assertNotIn(entry, result)
                        else:
                            self.assertIn(entry, result)
                self.assertIn('"include", "esp_system"', result)
                self.assertIn('env.Append(LIBS=["-lespressif__esp_matter", "-lesp-zigbee.release"])', result)

    def test_ignores_multiple_libraries_case_insensitively(self):
        result = self.process(["zIgBeE", "MATTER", "esp_video", "ESP_SR"])
        for name in ("espressif__esp-zigbee-lib", "espressif__esp_matter",
                     "esp_matter", "esp_matter_console", "esp_matter_bridge",
                     "espressif__esp_video", "espressif__esp-sr"):
            self.assertNotIn(f'"include", "{name}"', result)
        self.assertIn('"include", "esp_system"', result)

    def test_protects_critical_components(self):
        self.assertEqual(self.process(["esp_system"]), self.original)

    def test_protects_critical_paths_under_ignored_library(self):
        self.build_file.write_text('''env.Append(CPPPATH=[
    join(SDK, "libraries", "Matter", "esp_system", "include"),
    "/sdk/Matter/freertos/include",
    join(SDK, "include", "espressif__esp_matter", "espressif__esp_common", "include"),
    join(SDK, "include", "espressif__esp_matter", "connectedhomeip", "src"),
    join(SDK, "libraries", "Matter", "esp_system_extra", "include"),
    join(SDK, "include", "esp_system", "include"),
])
''', encoding="utf-8")
        result = self.process(["Matter"])
        for component in ("freertos", "espressif__esp_common"):
            self.assertIn(component, result)
        self.assertIn('"Matter", "esp_system"', result)
        self.assertNotIn('"connectedhomeip"', result)
        self.assertNotIn('"esp_system_extra"', result)

    def test_handles_path_forms_and_preserves_unrelated_options(self):
        self.build_file.write_text('''env.Append(
    CPPPATH=[
        join(SDK, "include", "esp-idf", "espressif__esp_matter"),
        join(
            SDK, 'include', 'esp_matter', 'data_model'
        ),
        Path(SDK) / "include" / "Matter" / "src",
        "/sdk/include/espressif__esp_matter/connectedhomeip/src",
        join(SDK, "include", "esp_matter_extra"), join(SDK, "include", "esp_system"),
    ],
    OTHER=[join(SDK, "include", "esp_matter")],
)
''', encoding="utf-8")
        result = self.process(["Matter"])
        tree = ast.parse(result)
        cpppath = next(node.value for node in ast.walk(tree)
                       if isinstance(node, ast.keyword) and node.arg == "CPPPATH")
        self.assertEqual(len(cpppath.elts), 2)
        self.assertIn('"esp_matter_extra"', result)
        self.assertIn('OTHER=[join(SDK, "include", "esp_matter")]', result)

    def test_matches_managed_components_for_other_libraries(self):
        self.build_file.write_text('''env.Append(CPPPATH=[
    join(SDK, "include", "espressif__custom_component", "include"),
    join(SDK, "include", "espressif__custom_component_extra", "include"),
    join(SDK, "include", "esp_system", "include"),
])
''', encoding="utf-8")
        result = self.process(["custom_component"])
        self.assertNotIn('"espressif__custom_component"', result)
        self.assertIn('"espressif__custom_component_extra"', result)

    def test_handles_cpppath_assignments(self):
        self.build_file.write_text('''CPPPATH = ["/sdk/Matter/include", "/sdk/esp_system/include"]
env["CPPPATH"] += ["/sdk/esp_matter_console", "/sdk/esp_system"]
env.Append(CPPPATH=["/sdk/espressif__esp_matter", "/sdk/esp_system"])
''', encoding="utf-8")
        result = self.process(["Matter"])
        self.assertNotIn("Matter", result)
        self.assertNotIn("esp_matter", result)
        self.assertEqual(result.count("esp_system"), 3)

    def test_library_mapping_is_shared_with_directory_aliases(self):
        libraries = self.directory / "framework" / "libraries" / "Matter"
        libraries.mkdir(parents=True)
        (libraries / "library.properties").write_text("name=Alternate Matter Name\n", encoding="utf-8")
        config = SimpleNamespace(env=FakeEnvironment(["Alternate Matter Name"]),
                                 arduino_framework_dir=str(self.directory / "framework"))
        handler = LibraryIgnoreHandler(config, SimpleNamespace(log_change=lambda message: None))
        self.assertEqual(handler._map_library_to_include_path("Matter", "Matter"),
                         "espressif__esp_matter")
        self.assertIn("esp_matter_bridge", handler._get_lib_ignore_entries())

    def test_rainmaker_removes_all_managed_components(self):
        original = '''env.Append(CPPPATH=[
    join(SDK, "include", "espressif__esp_rainmaker", "include"),
    join(SDK, "include", "espressif__rmaker_common", "include"),
    join(SDK, "include", "espressif__rmaker_common_events", "include"),
    join(SDK, "include", "espressif__rmaker_future", "include"),
    join(SDK, "include", "other__rmaker_future", "include"),
    join(SDK, "include", "espressif__rmakerish", "include"),
    join(SDK, "include", "esp_system", "include"),
], LIBS=["-lespressif__esp_rainmaker"])
'''
        for name in ("ESP RainMaker", "rainmaker", "ESP_RAINMAKER"):
            with self.subTest(name=name):
                self.build_file.write_text(original, encoding="utf-8")
                result = self.process([name])
                for component in ("espressif__esp_rainmaker", "espressif__rmaker_common",
                                  "espressif__rmaker_common_events", "espressif__rmaker_future"):
                    self.assertNotIn(f'"{component}"', result)
                self.assertIn('"other__rmaker_future"', result)
                self.assertIn('"espressif__rmakerish"', result)
                self.assertIn('"esp_system"', result)
                self.assertIn('LIBS=["-lespressif__esp_rainmaker"]', result)

        self.build_file.write_text(original, encoding="utf-8")
        self.assertEqual(self.process(["Matter"]), original)

    def test_rainmaker_library_name_maps_without_framework(self):
        config = SimpleNamespace(env=FakeEnvironment(["ESP RainMaker"]),
                                 arduino_framework_dir=None)
        handler = LibraryIgnoreHandler(config, SimpleNamespace(log_change=lambda message: None))
        self.assertEqual(handler._map_library_to_include_path("ESP RainMaker", "other"),
                         "espressif__esp_rainmaker")
        self.assertIn("espressif__rmaker_common", handler._get_lib_ignore_entries())

    def test_insights_removes_its_paths_without_removing_shared_components(self):
        original = '''env.Append(CPPPATH=[
    join(SDK, "include", "espressif__esp_insights", "include"),
    join(SDK, "include", "esp_insights", "include"),
    join(SDK, "libraries", "Insights", "src"),
    join(SDK, "include", "espressif__esp_diagnostics", "include"),
    join(SDK, "include", "espressif__esp_diag_data_store", "include"),
    join(SDK, "include", "espressif__esp_rainmaker", "include"),
    join(SDK, "include", "esp_system", "include"),
], LIBS=["-lespressif__esp_insights"])
'''
        for name in ("ESP Insights", "Insights", "ESP_INSIGHTS"):
            with self.subTest(name=name):
                self.build_file.write_text(original, encoding="utf-8")
                result = self.process([name])
                for component in ("espressif__esp_insights", "esp_insights", "Insights"):
                    self.assertNotIn(f'"{component}"', result)
                for component in ("espressif__esp_diagnostics", "espressif__esp_diag_data_store",
                                  "espressif__esp_rainmaker", "esp_system"):
                    self.assertIn(f'"{component}"', result)
                self.assertIn('LIBS=["-lespressif__esp_insights"]', result)

        self.build_file.write_text(original, encoding="utf-8")
        self.assertEqual(self.process(["Matter"]), original)

    def test_insights_library_name_maps_without_framework(self):
        config = SimpleNamespace(env=FakeEnvironment(["ESP Insights"]),
                                 arduino_framework_dir=None)
        handler = LibraryIgnoreHandler(config, SimpleNamespace(log_change=lambda message: None))
        self.assertEqual(handler._map_library_to_include_path("ESP Insights", "other"),
                         "espressif__esp_insights")
        self.assertIn("espressif__esp_insights", handler._get_lib_ignore_entries())


if __name__ == "__main__":
    unittest.main()
