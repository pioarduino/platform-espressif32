"""Backup and restore of the shared pioarduino-build.py with parallel builds."""

import multiprocessing
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "builder" / "frameworks"))
import component_manager
from component_manager import BackupManager

ORIGINAL = "# original\n" * 2000
PATCHED = "# patched by another build\n"
ROUNDS = 200


def make_manager(directory):
    env = SimpleNamespace(subst=lambda value: "arduino")
    return BackupManager(
        SimpleNamespace(env=env, arduino_libs_mcu=str(directory), mcu="esp32")
    )


def parallel_build(directory, barrier, errors):
    """Back up and restore in lockstep with the other process."""
    manager = make_manager(directory)
    for _ in range(ROUNDS):
        for step in (manager.backup_pioarduino_build_py, manager.restore_pioarduino_build_py):
            barrier.wait(30)
            try:
                step()
            except Exception as exc:
                errors.put(f"{step.__name__}: {exc!r}")
                barrier.abort()
                return


class TestBuildScriptBackup(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.build_file = self.directory / "pioarduino-build.py"
        self.backup_file = self.directory / "pioarduino-build.py.esp32"
        self.build_file.write_text(ORIGINAL, encoding="utf-8")
        self.manager = make_manager(self.directory)

    def assert_only_original_left(self):
        self.assertEqual(self.build_file.read_text(encoding="utf-8"), ORIGINAL)
        self.assertEqual(os.listdir(self.directory), ["pioarduino-build.py"])

    def test_restores_original(self):
        self.manager.backup_pioarduino_build_py()
        self.build_file.write_text(PATCHED, encoding="utf-8")
        self.manager.backup_pioarduino_build_py()
        self.manager.restore_pioarduino_build_py()
        self.assert_only_original_left()

    def test_restore_without_backup_does_nothing(self):
        self.manager.restore_pioarduino_build_py()
        self.assert_only_original_left()

    def test_backup_created_meanwhile_is_kept(self):
        """Another build backs up and patches after our check for a backup."""
        real_copy = component_manager.shutil.copy2

        def copy_after_other_build(src, dst):
            self.backup_file.write_text(ORIGINAL, encoding="utf-8")
            self.build_file.write_text(PATCHED, encoding="utf-8")
            return real_copy(src, dst)

        with mock.patch.object(component_manager.shutil, "copy2", copy_after_other_build):
            self.manager.backup_pioarduino_build_py()
        self.manager.restore_pioarduino_build_py()
        self.assert_only_original_left()

    def test_backup_without_hard_links(self):
        with mock.patch.object(component_manager.os, "link", side_effect=OSError("unsupported")):
            self.manager.backup_pioarduino_build_py()
        self.assertEqual(self.backup_file.read_text(encoding="utf-8"), ORIGINAL)
        self.manager.restore_pioarduino_build_py()
        self.assert_only_original_left()

    def test_fallback_keeps_backup_created_meanwhile(self):
        """On Windows, os.rename() fails if another build was faster."""
        real_replace = os.replace

        def other_build_publishes():
            self.backup_file.write_text(ORIGINAL, encoding="utf-8")
            self.build_file.write_text(PATCHED, encoding="utf-8")

        def rename(src, dst):
            other_build_publishes()
            raise FileExistsError(dst)

        def replace(src, dst):
            if Path(dst) == self.backup_file:  # would overwrite the backup
                other_build_publishes()
                Path(src).write_text(PATCHED, encoding="utf-8")
            real_replace(src, dst)

        with mock.patch.object(component_manager.os, "link", side_effect=OSError("unsupported")), \
                mock.patch.object(component_manager.os, "rename", rename), \
                mock.patch.object(component_manager.os, "replace", replace):
            self.manager.backup_pioarduino_build_py()
        self.manager.restore_pioarduino_build_py()
        self.assert_only_original_left()

    def test_backup_survives_failed_cleanup(self):
        """On Windows, the temporary file can't be removed while it is open."""
        with mock.patch.object(component_manager.os, "remove", side_effect=PermissionError("in use")):
            self.manager.backup_pioarduino_build_py()
        self.assertEqual(self.backup_file.read_text(encoding="utf-8"), ORIGINAL)
        self.build_file.write_text(PATCHED, encoding="utf-8")
        self.manager.restore_pioarduino_build_py()
        self.assertEqual(self.build_file.read_text(encoding="utf-8"), ORIGINAL)

    def test_restore_retries_while_file_is_open(self):
        self.manager.backup_pioarduino_build_py()
        self.build_file.write_text(PATCHED, encoding="utf-8")
        real_replace = os.replace
        results = [PermissionError("in use"), PermissionError("in use"), None]

        def replace(src, dst):
            error = results.pop(0)
            if error:
                raise error
            real_replace(src, dst)

        with mock.patch.object(component_manager.os, "replace", replace):
            self.manager.restore_pioarduino_build_py()
        self.assert_only_original_left()

    def test_parallel_builds(self):
        context = multiprocessing.get_context("spawn")
        barrier = context.Barrier(2)
        errors = context.Queue()
        processes = [
            context.Process(target=parallel_build, args=(self.directory, barrier, errors))
            for _ in range(2)
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(120)
        self.assertEqual([process.exitcode for process in processes], [0, 0],
                         "" if errors.empty() else errors.get())
        self.assertTrue(errors.empty(), "" if errors.empty() else errors.get())
        self.assert_only_original_left()


if __name__ == "__main__":
    unittest.main()
