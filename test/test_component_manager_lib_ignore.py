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


if __name__ == "__main__":
    unittest.main()
