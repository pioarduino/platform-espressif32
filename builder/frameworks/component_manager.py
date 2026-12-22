"""
Component manager for ESP32 Arduino framework builds in PlatformIO.

This module provides the ComponentManager class for handling IDF component
addition/removal, library ignore processing, and build script modifications.
It supports managing ESP-IDF components within Arduino framework projects,
allowing developers to add or remove specific components and handle library
dependencies efficiently. It also provides the board memory fingerprint used
by the Arduino HybridCompile checksum.
"""

import ast
import json
import os
import shutil
import re
import tempfile
import time
import yaml
from pathlib import Path
from typing import Set, Optional, Dict, Any, List, Tuple
from yaml import SafeLoader
from platformio.exception import PlatformioException


def _backup_build_script(build_py_path: str, backup_path: str) -> None:
    """Back up the build script unless a backup already exists.

    Parallel builds share both files. The backup only appears under its final
    name once it is complete, and does not overwrite one that another build
    created in the meantime: this copy may already contain that build's patches.
    Only on macOS and Linux filesystems without hard links (e.g. exFAT) does a
    tiny window remain between the check and the rename.
    """
    if not os.path.exists(build_py_path) or os.path.exists(backup_path):
        return

    fd, temp_path = tempfile.mkstemp(
        prefix=os.path.basename(backup_path) + ".", suffix=".tmp",
        dir=os.path.dirname(backup_path),
    )
    os.close(fd)
    try:
        shutil.copy2(build_py_path, temp_path)
        try:
            os.link(temp_path, backup_path)  # fails if the backup exists
        except FileExistsError:
            pass
        except OSError:
            # Filesystem without hard links. Unlike os.replace(), os.rename()
            # refuses to overwrite an existing file on Windows.
            if not os.path.exists(backup_path):
                try:
                    os.rename(temp_path, backup_path)
                except FileExistsError:
                    pass
    finally:
        try:
            os.remove(temp_path)
        except (FileNotFoundError, PermissionError):
            # Already renamed, or (Windows) another build has the file open.
            # A leftover temporary file is harmless.
            pass


def _restore_build_script(build_py_path: str, backup_path: str) -> None:
    """Move the backup back over the build script in one atomic step.

    A missing backup means there is nothing to restore, or that a parallel
    build has already restored it.
    """
    attempts = 10
    for attempt in range(attempts):
        try:
            os.replace(backup_path, build_py_path)
            return
        except FileNotFoundError:
            return
        except PermissionError as exc:
            # Windows refuses the rename while another process has a file open
            if attempt == attempts - 1:
                print(f"Warning: could not restore {build_py_path}: {exc}")
                return
            time.sleep(0.1)


def _project_option(env, name):
    """Value of an optional project option, empty string when it is not set.

    A failed lookup is reported rather than silently dropped, because omitting
    an active override would make two different configurations share libs.
    """
    try:
        return env.GetProjectOption(name, "") or ""
    except PlatformioException as exc:
        print(f"Warning: cannot read {name} for the Arduino libs checksum: {exc}")
        return ""


def board_memory_fingerprint(env, board):
    """PSRAM/memory settings of the board, as a string for the checksum.

    These settings end up in the generated sdkconfig but are not part of
    "custom_sdkconfig", so they have to be folded into the checksum, otherwise
    a board with PSRAM and a board without it that share the same
    "custom_sdkconfig" reuse each other's precompiled Arduino libs. Used by
    both the comparison path (arduino.py) and the generation path (espidf.py)
    so that the two always agree.
    """
    extra_flags = board.get("build.extra_flags", [])
    if not isinstance(extra_flags, str):
        extra_flags = " ".join(str(flag) for flag in extra_flags)

    build_section = board.get("build", {})
    memory_type = (_project_option(env, "board_build.memory_type")
                   or build_section.get("arduino", {}).get("memory_type", "")
                   or build_section.get("memory_type", ""))
    psram_type = (_project_option(env, "board_build.psram_type")
                  or build_section.get("psram_type", ""))

    return f"|{'PSRAM' in extra_flags}|{memory_type}|{psram_type}"


def custom_component_add_fingerprint(env) -> str:
    """Normalized custom_component_add value as a string for the HybridCompile checksum."""
    raw = _project_option(env, "custom_component_add").strip()
    if not raw:
        return ""
    normalized = "\n".join(line.strip() for line in raw.splitlines() if line.strip())
    return f"|custom_component_add={normalized}"


class ComponentManagerConfig:
    """
    Handles configuration and environment setup for component management.

    This class centralizes all configuration-related operations and provides
    a unified interface for accessing PlatformIO environment settings,
    board configurations, and framework paths with optimized caching.
    """

    def __init__(self, env):
        """
        Initialize the configuration manager with PlatformIO environment.

        Extracts and stores essential configuration parameters from the PlatformIO
        environment including platform details, board configuration, MCU type,
        and framework paths. This initialization ensures all dependent classes
        have consistent access to configuration data.

        Args:
            env: PlatformIO environment object containing project configuration,
                 board settings, and platform information
        """
        self.env = env
        self.platform = env.PioPlatform()
        self.config = env.GetProjectConfig()
        self.board = env.BoardConfig()
        # Extract MCU type from board configuration, defaulting to esp32
        self.mcu = self.board.get("build.mcu", "esp32").lower()
        chip_variant = self.board.get("build.chip_variant", "").lower()
        self.chip_variant = chip_variant if chip_variant else self.mcu
        # Get project source directory path
        self.project_src_dir = env.subst("$PROJECT_SRC_DIR")
        self.project_dir = env.subst("$PROJECT_DIR")

        # Cache expensive operations using lazy loading
        self._arduino_framework_dir = None
        self._arduino_libs_mcu = None

    @property
    def arduino_framework_dir(self):
        """
        Lazy-loaded property for Arduino framework directory.

        Returns:
            Path to Arduino ESP32 framework installation directory
        """
        if self._arduino_framework_dir is None:
            self._arduino_framework_dir = self.platform.get_package_dir("framework-arduinoespressif32")
        return self._arduino_framework_dir

    @property
    def arduino_libs_mcu(self):
        """
        Lazy-loaded property for MCU-specific Arduino libraries directory.

        Returns:
            Path to MCU-specific Arduino libraries directory
        """
        if self._arduino_libs_mcu is None:
            ald = self.platform.get_package_dir("framework-arduinoespressif32-libs")
            self._arduino_libs_mcu = str(Path(ald) / self.chip_variant) if ald else ""
        return self._arduino_libs_mcu


class ComponentLogger:
    """
    Simple logging functionality for component operations.

    Provides centralized logging for all component management operations,
    tracking changes made during the build process and offering summary
    reporting capabilities.
    """

    def __init__(self):
        """
        Initialize the logger with empty change tracking.

        Sets up internal data structures for tracking component changes
        and modifications made during the build process.
        """
        # List to store all change messages for summary reporting
        self.component_changes: List[str] = []

    def log_change(self, message: str) -> None:
        """
        Log a change message with immediate console output.

        Records the change message internally for summary reporting and
        immediately prints it to the console with a component manager prefix
        for real-time feedback during build operations.

        Args:
            message: Descriptive message about the change or operation performed
        """
        self.component_changes.append(message)
        print(f"[ComponentManager] {message}")

    def get_changes_summary(self) -> List[str]:
        """
        Get a copy of all changes made during the session.

        Returns a defensive copy of the change log to prevent external
        modification while allowing access to the complete change history.

        Returns:
            List of change messages in chronological order
        """
        return self.component_changes.copy()

    def print_changes_summary(self) -> None:
        """
        Print a formatted summary of all changes made.

        Outputs a nicely formatted summary of all component changes if any
        were made, or a simple message indicating no changes occurred.
        Useful for end-of-build reporting and debugging.
        """
        if self.component_changes:
            print("\n=== Component Manager Changes ===")
            for change in self.component_changes:
                print(f"  {change}")
            print("=" * 35)
        else:
            print("[ComponentManager] No changes made")


class ComponentHandler:
    """
    Handles IDF component addition and removal operations.

    Manages the core functionality for adding and removing ESP-IDF components
    from Arduino framework projects, including YAML file manipulation,
    component validation, and cleanup operations.
    """

    def __init__(self, config: ComponentManagerConfig, logger: ComponentLogger):
        """
        Initialize the component handler with configuration and logging.

        Sets up the component handler with necessary dependencies for
        configuration access and change logging. Initializes tracking
        for removed components to enable proper cleanup operations.

        Args:
            config: Configuration manager instance providing access to paths and settings
            logger: Logger instance for recording component operations
        """
        self.config = config
        self.logger = logger
        # Track removed components for cleanup operations
        self.removed_components: Set[str] = set()

    def handle_component_settings(self, add_components: bool = False, remove_components: bool = False) -> None:
        """
        Handle adding and removing IDF components based on project configuration.

        Main entry point for component management operations. Processes both
        component additions and removals based on project configuration options,
        manages backup creation, and handles cleanup of removed components.

        Args:
            add_components: Whether to process component additions from custom_component_add
            remove_components: Whether to process component removals from custom_component_remove
        """
        # Create backup before first component removal and on every add of a component
        if remove_components and not self.removed_components or add_components:
            self._backup_pioarduino_build_py()
            self.logger.log_change("Created backup of build file")

        # Check if env and GetProjectOption are available
        if hasattr(self.config, 'env') and hasattr(self.config.env, 'GetProjectOption'):
            component_yml_path = self._get_or_create_component_yml()
            component_data = self._load_component_yml(component_yml_path)

            if remove_components:
                self._process_component_removals(component_data)

            if add_components:
                self._process_component_additions(component_data)

            self._save_component_yml(component_yml_path, component_data)

            # Clean up removed components
            if self.removed_components:
                self._cleanup_removed_components()

    def _process_component_removals(self, component_data: Dict[str, Any]) -> None:
        """
        Process component removal requests from project configuration.

        Reads the custom_component_remove option from platformio.ini and
        processes each component for removal from the dependency list.
        Handles errors gracefully and logs all operations.

        Args:
            component_data: Component configuration data dictionary containing dependencies
        """
        try:
            remove_option = self.config.env.GetProjectOption("custom_component_remove", None)
            if remove_option:
                # Split multiline option into individual components
                components_to_remove = remove_option.splitlines()
                self._remove_components(component_data, components_to_remove)
        except Exception as e:
            self.logger.log_change(f"Error removing components: {str(e)}")

    def _process_component_additions(self, component_data: Dict[str, Any]) -> None:
        """
        Process component addition requests from project configuration.

        Reads the custom_component_add option from platformio.ini and
        processes each component for addition to the dependency list.
        Handles errors gracefully and logs all operations.

        Args:
            component_data: Component configuration data dictionary containing dependencies
        """
        try:
            add_option = self.config.env.GetProjectOption("custom_component_add", None)
            if add_option:
                # Split multiline option into individual components
                components_to_add = add_option.splitlines()
                self._add_components(component_data, components_to_add)
        except Exception as e:
            self.logger.log_change(f"Error adding components: {str(e)}")

    def _get_or_create_component_yml(self) -> str:
        """
        Get path to idf_component.yml, creating it if necessary.

        Searches for existing idf_component.yml files in the Arduino framework
        directory first, then in the project source directory. If no file
        exists, creates a new one in the project source directory with
        default content.

        Returns:
            Absolute path to the component YAML file
        """
        # Check Arduino framework directory first
        afd = self.config.arduino_framework_dir
        framework_yml = str(Path(afd) / "idf_component.yml") if afd else ""
        if framework_yml and os.path.exists(framework_yml):
            self._create_backup(framework_yml)
            return framework_yml

        # Try project source directory
        project_yml = str(Path(self.config.project_src_dir) / "idf_component.yml")
        if os.path.exists(project_yml):
            self._create_backup(project_yml)
            return project_yml

        # Create new file in project source
        self._create_default_component_yml(project_yml)
        return project_yml

    def _create_backup(self, file_path: str) -> None:
        """
        Create backup of a file with .orig extension.

        Creates a backup copy of the specified file by appending .orig
        to the filename. Only creates the backup if it doesn't already
        exist to preserve the original state.

        Args:
            file_path: Absolute path to the file to backup
        """
        backup_path = f"{file_path}.orig"
        if not os.path.exists(backup_path):
            shutil.copy(file_path, backup_path)

    def _create_default_component_yml(self, file_path: str) -> None:
        """
        Create a default idf_component.yml file with basic ESP-IDF dependency.

        Creates a new component YAML file with minimal default content
        specifying ESP-IDF version 5.1 or higher as the base dependency.
        This ensures compatibility with modern ESP-IDF features.

        Args:
            file_path: Absolute path where to create the new YAML file
        """
        default_content = {
            "dependencies": {
                "idf": ">=5.1"
            }
        }

        with open(file_path, 'w', encoding='utf-8') as f:
            yaml.dump(default_content, f)

    def _load_component_yml(self, file_path: str) -> Dict[str, Any]:
        """
        Load and parse idf_component.yml file safely.

        Attempts to load and parse the YAML file using SafeLoader for
        security. Returns a default structure with empty dependencies
        if the file cannot be read or parsed.

        Args:
            file_path: Absolute path to the YAML file to load

        Returns:
            Parsed YAML data as dictionary, or default structure on failure
        """
        try:
            with open(file_path, "r", encoding='utf-8') as f:
                return yaml.load(f, Loader=SafeLoader) or {"dependencies": {}}
        except Exception:
            return {"dependencies": {}}

    def _save_component_yml(self, file_path: str, data: Dict[str, Any]) -> None:
        """
        Save component data to YAML file safely.

        Attempts to write the component data dictionary to the specified
        YAML file. Handles errors gracefully by silently failing to
        prevent build interruption.

        Args:
            file_path: Absolute path to the YAML file to write
            data: Component data dictionary to serialize
        """
        try:
            with open(file_path, "w", encoding='utf-8') as f:
                yaml.dump(data, f)
        except Exception:
            pass

    def _remove_components(self, component_data: Dict[str, Any], components_to_remove: list) -> None:
        """
        Remove specified components from the configuration.

        Iterates through the list of components to remove, checking if each
        exists in the dependencies and removing it if found. Tracks removed
        components for later cleanup operations and logs all actions.

        Args:
            component_data: Component configuration data dictionary
            components_to_remove: List of component names to remove
        """
        dependencies = component_data.setdefault("dependencies", {})

        for component in components_to_remove:
            component = component.strip()
            if not component:
                continue

            if component in dependencies:
                self.logger.log_change(f"Removed component: {component}")
                del dependencies[component]

                # Track for cleanup - convert to filesystem-safe name
                filesystem_name = self._convert_component_name_to_filesystem(component)
                self.removed_components.add(filesystem_name)
            else:
                self.logger.log_change(f"Component not found: {component}")

    def _add_components(self, component_data: Dict[str, Any], components_to_add: list) -> None:
        """
        Add specified components to the configuration.

        Processes each component entry, parsing name and version information,
        and adds new components to the dependencies. Skips components that
        already exist and filters out entries that are too short to be valid.

        Args:
            component_data: Component configuration data dictionary
            components_to_add: List of component entries to add (format: name@version or name)
        """
        dependencies = component_data.setdefault("dependencies", {})

        for component in components_to_add:
            component = component.strip()
            if not component:  # Skip empty entries
                continue

            component_name, version = self._parse_component_entry(component)

            if component_name not in dependencies:
                dependencies[component_name] = {"version": version}
                self.logger.log_change(f"Added component: {component_name} ({version})")
            else:
                self.logger.log_change(f"Component already exists: {component_name}")

    def _parse_component_entry(self, entry: str) -> Tuple[str, str]:
        """
        Parse component entry into name and version components.

        Splits component entries that contain version information (format: name@version)
        and returns both parts. If no version is specified, defaults to "*" for
        latest version.

        Args:
            entry: Component entry string (e.g., "espressif/esp_timer@1.0.0" or "espressif/esp_timer")

        Returns:
            Tuple containing (component_name, version)
        """
        if "@" in entry:
            name, version = entry.split("@", 1)
            return (name.strip(), version.strip())
        return (entry.strip(), "*")

    def _convert_component_name_to_filesystem(self, component_name: str) -> str:
        """
        Convert component name from registry format to filesystem format.

        Converts component names from ESP Component Registry format (using forward slashes)
        to filesystem-safe format (using double underscores) for directory operations.

        Args:
            component_name: Component name in registry format (e.g., "espressif/esp_timer")

        Returns:
            Filesystem-safe component name (e.g., "espressif__esp_timer")
        """
        return component_name.replace("/", "__")

    def _backup_pioarduino_build_py(self) -> None:
        """
        Create backup of the original pioarduino-build.py file.

        Creates a backup of the Arduino framework's build script before
        making modifications. Only operates when Arduino framework is active
        and creates MCU-specific backup names to avoid conflicts.
        """
        if "arduino" not in self.config.env.subst("$PIOFRAMEWORK"):
            return

        if not self.config.arduino_libs_mcu:
            return

        build_py_path = str(Path(self.config.arduino_libs_mcu) / "pioarduino-build.py")
        backup_path = str(Path(self.config.arduino_libs_mcu) / f"pioarduino-build.py.{self.config.mcu}")

        _backup_build_script(build_py_path, backup_path)

    def _cleanup_removed_components(self) -> None:
        """
        Clean up removed components and restore original build file.

        Performs optimized batch cleanup operations for all components that were removed,
        including removing include directories and cleaning up CPPPATH
        entries from the build script in a single pass.
        """
        if not self.removed_components:
            return

        # Batch remove include directories
        self._batch_remove_include_directories()

        # Single pass through build file for all components
        self._batch_remove_cpppath_entries()

    def _batch_remove_include_directories(self) -> None:
        """
        Remove multiple include directories in one optimized operation.

        Removes all component include directories efficiently without
        individual file system calls for each component.
        """
        include_base_path = Path(self.config.arduino_libs_mcu) / "include"

        for component in self.removed_components:
            include_path = include_base_path / component
            if include_path.exists():
                try:
                    shutil.rmtree(include_path)
                except OSError:
                    pass  # Continue with other components

    def _batch_remove_cpppath_entries(self) -> None:
        """
        Remove CPPPATH entries for all components in single optimized file pass.

        Uses compiled regex patterns and processes all removed components
        in a single pass through the build file for maximum efficiency.
        """
        build_py_path = str(Path(self.config.arduino_libs_mcu) / "pioarduino-build.py")

        if not os.path.exists(build_py_path):
            return

        try:
            with open(build_py_path, 'r', encoding='utf-8') as f:
                content = f.read()

            original_content = content

            # Create combined pattern for all components for maximum efficiency
            escaped_components = [re.escape(comp) for comp in self.removed_components]
            component_pattern = '|'.join(escaped_components)

            # Compile patterns once for all components
            combined_patterns = [
                re.compile(rf'.*join\([^,]*,\s*"include",\s*"({component_pattern})"[^)]*\),?\n'),
                re.compile(rf'.*"include/({component_pattern})"[^,\n]*,?\n'),
                re.compile(rf'.*"[^"]*include[^"]*({component_pattern})[^"]*"[^,\n]*,?\n')
            ]

            # Apply all patterns in single pass
            for pattern in combined_patterns:
                content = pattern.sub('', content)

            # Write changes if any were made
            if content != original_content:
                with open(build_py_path, 'w', encoding='utf-8') as f:
                    f.write(content)

        except Exception as e:
            print(f"[ComponentManager] Error updating build file during CPPPATH cleanup: {e!s}")


class LibraryIgnoreHandler:
    """
    Handles lib_ignore processing and include removal.

    Manages the processing of lib_ignore entries from platformio.ini,
    converting library names to include paths and removing corresponding
    entries from the build script while protecting critical components.
    Matches component names within CPPPATH entries without changing other options.
    """

    _rainmaker_components = (
        'espressif__esp_rainmaker', 'esp_rainmaker', 'rainmaker',
        'espressif__rmaker_cmd_resp', 'espressif__rmaker_common',
        'espressif__rmaker_common_events', 'espressif__rmaker_console',
        'espressif__rmaker_system_ctrl', 'espressif__rmaker_time_sync',
        'espressif__rmaker_work_queue',
    )
    _insights_components = ('espressif__esp_insights', 'esp_insights', 'insights')
    _library_components = {
        'zigbee': ('espressif__esp-zigbee-lib', 'espressif__esp-zboss-lib', 'zigbee'),
        'matter': ('espressif__esp_matter', 'esp_matter',
                   'esp_matter_console', 'esp_matter_bridge', 'matter'),
        'esp_video': ('espressif__esp_video', 'esp_video'),
        'esp_sr': ('espressif__esp-sr', 'esp_sr'),
        'esp rainmaker': _rainmaker_components,
        'rainmaker': _rainmaker_components,
        'esp_rainmaker': _rainmaker_components,
        'esp insights': _insights_components,
        'insights': _insights_components,
        'esp_insights': _insights_components,
    }

    def __init__(self, config: ComponentManagerConfig, logger: ComponentLogger):
        """
        Initialize the library ignore handler with performance optimizations.

        Sets up the handler with configuration and logging dependencies,
        initializes tracking for ignored libraries, and prepares the library cache.

        Args:
            config: Configuration manager instance for accessing paths and settings
            logger: Logger instance for recording library operations
        """
        self.config = config
        self.logger = logger
        # Track ignored libraries for processing
        self.ignored_libs: Set[str] = set()

        # Performance optimization: Pre-compute critical components as set for O(1) lookup
        self._critical_components = {
            'lwip',           # Network stack
            'freertos',       # Real-time OS
            'esp_system',     # System functions
            'esp_common',     # Common ESP functions
            'driver',         # Hardware drivers
            'nvs_flash',      # Non-volatile storage
            'spi_flash',      # Flash memory access
            'esp_timer',      # Timer functions
            'esp_event',      # Event system
            'log',            # Logging system
            'arduino_tinyusb', # Arduino TinyUSB library
            'tinyusb'         # TinyUSB library
        }

        # Pre-compute BT-related keywords as set for O(1) lookup
        self._bt_keywords = {
            'BLE', 'BT', 'NIMBLE', 'BLUETOOTH', 'ESP32_BLE', 'ESP32BLE',
            'BLUETOOTHSERIAL', 'BLE_ARDUINO', 'ESP_BLE', 'ESP_BT'
        }

        # Cache for expensive operations (lazy loaded)
        self._arduino_libraries_cache = None

    def handle_lib_ignore(self) -> None:
        """
        Handle lib_ignore entries from platformio.ini and remove corresponding includes.

        Main entry point for library ignore processing. Creates backup if needed,
        processes lib_ignore entries from the current environment, and removes
        corresponding include paths from the build script.
        """
        # Create backup before processing lib_ignore
        if not self.ignored_libs:
            self._backup_pioarduino_build_py()

        # Get lib_ignore entries from current environment only
        lib_ignore_entries = self._get_lib_ignore_entries()

        if lib_ignore_entries:
            self.ignored_libs.update(lib_ignore_entries)
            self._remove_ignored_lib_includes()
            self.logger.log_change(f"Processed {len(lib_ignore_entries)} ignored libraries")

    def _get_lib_ignore_entries(self) -> List[str]:
        """
        Get lib_ignore entries from current environment configuration with optimized filtering.

        Extracts and processes lib_ignore entries from the platformio.ini
        configuration, converting library names to include directory names
        and filtering out critical ESP32 components using O(1) set lookups.

        Returns:
            List of processed library names ready for include path removal
        """
        try:
            # Get lib_ignore from current environment only
            lib_ignore = self.config.env.GetProjectOption("lib_ignore", [])

            if isinstance(lib_ignore, str):
                lib_ignore = [lib_ignore]
            elif lib_ignore is None:
                lib_ignore = []

            # Clean and normalize entries
            cleaned_entries = []
            for entry in lib_ignore:
                entry = str(entry).strip()
                if entry:
                    include_names = self._library_components.get(entry.lower())
                    if include_names is None:
                        include_name = self._convert_lib_name_to_include(entry)
                        include_names = next(
                            (components for components in self._library_components.values()
                             if include_name == components[0]),
                            (include_name,),
                        )
                    cleaned_entries.extend(
                        name for name in include_names
                        if name not in self._critical_components
                    )

            return sorted(set(cleaned_entries))

        except Exception:
            return []

    def _has_bt_ble_dependencies(self) -> bool:
        """
        Check if lib_deps contains any BT/BLE related dependencies using optimized search.

        Scans the lib_deps configuration option for Bluetooth or BLE
        related keywords to determine if BT components should be protected
        from removal even if they appear in lib_ignore.

        Returns:
            True if BT/BLE dependencies are found in lib_deps
        """
        try:
            # Get lib_deps from current environment
            lib_deps = self.config.env.GetProjectOption("lib_deps", [])

            if isinstance(lib_deps, str):
                lib_deps = [lib_deps]
            elif lib_deps is None:
                lib_deps = []

            # Convert to string and check for BT/BLE keywords using set intersection
            lib_deps_str = ' '.join(str(dep) for dep in lib_deps).upper()
            return any(keyword in lib_deps_str for keyword in self._bt_keywords)

        except Exception:
            return False

    def _is_bt_related_library(self, lib_name: str) -> bool:
        """
        Check if a library name is related to Bluetooth/BLE functionality using optimized lookup.

        Examines library names for Bluetooth and BLE related keywords
        to determine if the library should be protected when BT dependencies
        are present in the project. Uses pre-computed set for fast lookup.

        Args:
            lib_name: Library name to check for BT/BLE relation

        Returns:
            True if library name contains BT/BLE related keywords
        """
        lib_name_upper = lib_name.upper()
        return any(bt_keyword in lib_name_upper for bt_keyword in self._bt_keywords)

    def _get_arduino_core_libraries(self) -> Dict[str, str]:
        """
        Get all Arduino core libraries and their corresponding include paths.

        Scans the Arduino framework libraries directory to build a mapping
        of library names to their corresponding include paths. Reads
        library.properties files to get official library names.

        Returns:
            Dictionary mapping library names to include directory names
        """
        libraries_mapping = {}

        # Path to Arduino Core Libraries
        afd = self.config.arduino_framework_dir
        if not afd:
            return libraries_mapping
        arduino_libs_dir = str(Path(afd).resolve() / "libraries")

        if not os.path.exists(arduino_libs_dir):
            return libraries_mapping

        try:
            for entry in os.listdir(arduino_libs_dir):
                lib_path = str(Path(arduino_libs_dir) / entry)
                if os.path.isdir(lib_path):
                    lib_name = self._get_library_name_from_properties(lib_path)
                    if lib_name:
                        include_path = self._map_library_to_include_path(lib_name, entry)
                        libraries_mapping[lib_name.lower()] = include_path
                        libraries_mapping[entry.lower()] = include_path  # Also use directory name as key
        except Exception:
            pass

        return libraries_mapping

    def _get_library_name_from_properties(self, lib_dir: str) -> Optional[str]:
        """
        Extract library name from library.properties file.

        Reads the library.properties file in the given directory and
        extracts the official library name from the 'name=' field.

        Args:
            lib_dir: Path to library directory containing library.properties

        Returns:
            Official library name or None if not found or readable
        """
        prop_path = str(Path(lib_dir) / "library.properties")
        if not os.path.isfile(prop_path):
            return None

        try:
            with open(prop_path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line.startswith('name='):
                        return line.split('=', 1)[1].strip()
        except Exception:
            pass

        return None

    def _map_library_to_include_path(self, lib_name: str, dir_name: str) -> str:
        """
        Map library name to corresponding include path.

        Converts Arduino library names to their corresponding ESP-IDF
        component include paths using an extensive mapping table.
        Handles common Arduino libraries and their ESP-IDF equivalents.

        Args:
            lib_name: Official library name from library.properties
            dir_name: Directory name of the library

        Returns:
            Corresponding ESP-IDF component include path name
        """
        lib_name_lower = lib_name.lower().replace(' ', '').replace('-', '_')
        dir_name_lower = dir_name.lower()

        for name in (lib_name.lower().strip(), lib_name_lower, dir_name_lower):
            if name in self._library_components:
                return self._library_components[name][0]

        # Extended mapping list with Arduino Core Libraries
        extended_mapping = {
            # Core ESP32 mappings
            'wifi': 'esp_wifi',
            'bluetooth': 'bt',
            'bluetoothserial': 'bt',
            'ble': 'bt',
            'bt': 'bt',
            'ethernet': 'esp_eth',
            'websocket': 'esp_websocket_client',
            'http': 'esp_http_client',
            'https': 'esp_https_ota',
            'ota': 'esp_https_ota',
            'spiffs': 'spiffs',
            'fatfs': 'fatfs',
            'mesh': 'esp_wifi_mesh',
            'smartconfig': 'esp_smartconfig',
            'mdns': 'mdns',
            'coap': 'coap',
            'mqtt': 'mqtt',
            'json': 'cjson',
            'mbedtls': 'mbedtls',
            'openssl': 'openssl',

            # Arduino Core specific mappings (safe mappings that don't conflict with critical components)
            'esp32blearduino': 'bt',
            'esp32_ble_arduino': 'bt',
            'simpleble': 'bt',
            'esp_nimble_cpp': 'bt',
            'nimble_arduino': 'bt',
            'esp32': 'esp32',
            'wire': 'driver',
            'spi': 'driver',
            'i2c': 'driver',
            'uart': 'driver',
            'serial': 'driver',
            'analogwrite': 'driver',
            'ledc': 'driver',
            'pwm': 'driver',
            'dac': 'driver',
            'adc': 'driver',
            'touch': 'driver',
            'hall': 'driver',
            'rtc': 'driver',
            'timer': 'esp_timer',
            'preferences': 'arduino_preferences',
            'eeprom': 'arduino_eeprom',
            'update': 'esp_https_ota',
            'httpupdate': 'esp_https_ota',
            'httpclient': 'esp_http_client',
            'httpsclient': 'esp_https_ota',
            'wifimanager': 'esp_wifi',
            'wificlientsecure': 'esp_wifi',
            'wifiserver': 'esp_wifi',
            'wifiudp': 'esp_wifi',
            'wificlient': 'esp_wifi',
            'wifiap': 'esp_wifi',
            'wifimulti': 'esp_wifi',
            'esp32webserver': 'esp_http_server',
            'webserver': 'esp_http_server',
            'asyncwebserver': 'esp_http_server',
            'dnsserver': 'lwip',
            'netbios': 'netbios',
            'simpletime': 'lwip',
            'fs': 'vfs',
            'sd': 'fatfs',
            'sd_mmc': 'fatfs',
            'littlefs': 'esp_littlefs',
            'ffat': 'fatfs',
            'camera': 'esp32_camera',
            'esp_camera': 'esp32_camera',
            'arducam': 'esp32_camera',
            'rainmaker': 'esp_rainmaker',
            'esp_rainmaker': 'esp_rainmaker',
            'provisioning': 'wifi_provisioning',
            'wifiprovisioning': 'wifi_provisioning',
            'espnow': 'esp_now',
            'esp_now': 'esp_now',
            'esptouch': 'esp_smartconfig',
            'ping': 'lwip',
            'netif': 'lwip',
            'tcpip': 'lwip',
            'usb': 'arduino_tinyusb',
            'tinyusb': 'arduino_tinyusb',
            'dsp': 'espressif__esp-dsp',
            'esp_dsp': 'espressif__esp-dsp',
            'dsps': 'espressif__esp-dsp',
            'fft2r': 'espressif__esp-dsp',
            'dsps_fft2r': 'espressif__esp-dsp',
            'esp-dsp': 'espressif__esp-dsp',
            'espressif/esp-dsp': 'espressif__esp-dsp',
            'espressif__esp-dsp': 'espressif__esp-dsp'
        }

        # Check extended mapping first
        if lib_name_lower in extended_mapping:
            return extended_mapping[lib_name_lower]

        # Check directory name
        if dir_name_lower in extended_mapping:
            return extended_mapping[dir_name_lower]

        # Fallback: Use directory name as include path
        return dir_name_lower

    def _convert_lib_name_to_include(self, lib_name: str) -> str:
        """
        Convert library name to potential include directory name with optimized fast paths.

        Converts library names from platformio.ini lib_ignore entries
        to their corresponding include directory names. Uses Arduino
        core library mappings and common naming conventions with
        performance optimizations for common cases like DSP.

        Args:
            lib_name: Library name from lib_ignore configuration

        Returns:
            Converted include directory name for path removal
        """
        lib_name_lower = lib_name.lower()

        if lib_name_lower in self._library_components:
            return self._library_components[lib_name_lower][0]

        # Fast path optimization for DSP components (most performance-critical case)
        dsp_patterns = {
            'dsp', 'esp_dsp', 'dsps', 'fft2r', 'dsps_fft2r', 'esp-dsp',
            'espressif/esp-dsp', 'espressif__esp-dsp'
        }
        if lib_name_lower in dsp_patterns:
            return 'espressif__esp-dsp'

        # Fast path for BT components
        bt_patterns = {
            'ble', 'bluetooth', 'bluetoothserial', 'simpleble', 'esp-nimble-cpp'
        }
        if lib_name_lower in bt_patterns:
            return 'bt'

        # Load Arduino Core Libraries on first call (lazy loading)
        if self._arduino_libraries_cache is None:
            self._arduino_libraries_cache = self._get_arduino_core_libraries()

        # Check Arduino Core Libraries cache
        if lib_name_lower in self._arduino_libraries_cache:
            return self._arduino_libraries_cache[lib_name_lower]

        # Continue with full conversion logic for less common cases
        return self._full_conversion_logic(lib_name_lower)

    def _full_conversion_logic(self, lib_name_lower: str) -> str:
        """
        Full conversion logic for library names not handled by fast paths.

        Args:
            lib_name_lower: Lowercase library name to convert

        Returns:
            Converted include directory name
        """
        # Remove common prefixes and suffixes
        cleaned_name = lib_name_lower

        # Remove common prefixes
        prefixes_to_remove = ['lib', 'arduino-', 'esp32-', 'esp-']
        for prefix in prefixes_to_remove:
            if cleaned_name.startswith(prefix):
                cleaned_name = cleaned_name[len(prefix):]

        # Remove common suffixes
        suffixes_to_remove = ['-lib', '-library', '.h']
        for suffix in suffixes_to_remove:
            if cleaned_name.endswith(suffix):
                cleaned_name = cleaned_name[:-len(suffix)]

        # Check again with cleaned name
        if cleaned_name in self._arduino_libraries_cache:
            return self._arduino_libraries_cache[cleaned_name]

        return cleaned_name

    def _remove_ignored_lib_includes(self) -> None:
        """
        Remove include entries for ignored libraries.

        Processes the Arduino build script to remove CPPPATH entries for
        all ignored libraries using component-aware path matching.
        Implements protection for BT/BLE components when dependencies are detected.
        """
        build_py_path = str(Path(self.config.arduino_libs_mcu) / "pioarduino-build.py")

        if not os.path.exists(build_py_path):
            self.logger.log_change("Build file not found")
            return

        # Check if BT/BLE dependencies exist in lib_deps (single check)
        bt_ble_protected = self._has_bt_ble_dependencies()
        if bt_ble_protected:
            self.logger.log_change("BT/BLE protection enabled")

        try:
            # Read file once
            with open(build_py_path, 'r', encoding='utf-8') as f:
                content = f.read()

            original_content = content
            total_removed = 0

            # Pre-filter libraries to process (avoid processing protected libraries)
            libs_to_process = []
            for lib_name in self.ignored_libs:
                if bt_ble_protected and self._is_bt_related_library(lib_name):
                    self.logger.log_change(f"Protected BT library: {lib_name}")
                    continue
                libs_to_process.append(lib_name)

            # Batch process all libraries in CPPPATH entries
            if libs_to_process:
                content, total_removed = self._remove_cpppath_entries(content, libs_to_process)

            if total_removed > 0:
                # Validate and write changes
                if self._validate_changes(original_content, content):
                    with open(build_py_path, 'w', encoding='utf-8') as f:
                        f.write(content)
                    self.logger.log_change(f"Updated build file ({total_removed} total removals)")

        except Exception as e:
            self.logger.log_change(f"Error processing libraries: {e!s} ({e.__class__.__name__})")

    def _remove_cpppath_entries(self, content: str, libs_to_process: List[str]) -> Tuple[str, int]:
        """Remove matching path expressions from literal CPPPATH lists only."""
        tree = ast.parse(content)
        source = content.encode('utf-8')
        lines = source.splitlines(keepends=True)
        offsets = [0]
        for line in lines:
            offsets.append(offsets[-1] + len(line))

        def normalize(name):
            return name.lower().replace('-', '_')

        ignored = {normalize(name) for name in libs_to_process}
        critical = {normalize(name) for name in self._critical_components}
        ignore_rainmaker = normalize(self._rainmaker_components[0]) in ignored
        removals = []
        for node in ast.walk(tree):
            value = None
            if isinstance(node, ast.keyword) and node.arg == 'CPPPATH':
                value = node.value
            elif isinstance(node, (ast.Assign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any((isinstance(target, ast.Name) and target.id == 'CPPPATH') or
                       (isinstance(target, ast.Subscript) and
                        isinstance(target.slice, ast.Constant) and
                        target.slice.value == 'CPPPATH') for target in targets):
                    value = node.value
            if not isinstance(value, (ast.List, ast.Tuple)):
                continue
            for entry in value.elts:
                parts = set()
                for part in ast.walk(entry):
                    if isinstance(part, ast.Constant) and isinstance(part.value, str):
                        parts.update(normalize(value) for value in re.split(r'[\\/]', part.value))
                if any(part in critical or part.split('__', 1)[-1] in critical
                       for part in parts):
                    continue
                if not any(part in ignored or part.split('__', 1)[-1] in ignored or
                           (ignore_rainmaker and
                            (part == 'espressif__rmaker' or part.startswith('espressif__rmaker_')))
                           for part in parts):
                    continue
                start = offsets[entry.lineno - 1] + entry.col_offset
                end = offsets[entry.end_lineno - 1] + entry.end_col_offset
                while end < len(source) and source[end:end + 1] in (b' ', b'\t'):
                    end += 1
                if source[end:end + 1] == b',':
                    end += 1
                removals.append((start, end))

        for start, end in sorted(removals, reverse=True):
            source = source[:start] + source[end:]
        return source.decode('utf-8'), len(removals)

    def _validate_changes(self, original_content: str, new_content: str) -> bool:
        """
        Validate that changes are safe and don't break the build file structure.

        Args:
            original_content: Original file content
            new_content: Modified file content

        Returns:
            True if changes are safe to apply
        """
        # Basic validation - ensure we haven't broken basic Python syntax
        if new_content != original_content:
            # Check that we still have essential structure elements
            essential_elements = ['CPPPATH', 'env.Append', '[', ']']
            if not all(element in new_content for element in essential_elements):
                return False
            try:
                ast.parse(new_content)
            except SyntaxError:
                return False
            return True
        return True

    def _backup_pioarduino_build_py(self) -> None:
        """
        Create backup of the original pioarduino-build.py file.

        Creates a backup of the Arduino framework's build script before
        making modifications. Only operates when Arduino framework is active
        and creates MCU-specific backup names to avoid conflicts.
        """
        if "arduino" not in self.config.env.subst("$PIOFRAMEWORK"):
            return

        if not self.config.arduino_libs_mcu:
            return

        build_py_path = str(Path(self.config.arduino_libs_mcu) / "pioarduino-build.py")
        backup_path = str(Path(self.config.arduino_libs_mcu) / f"pioarduino-build.py.{self.config.mcu}")

        _backup_build_script(build_py_path, backup_path)


class BackupManager:
    """
    Handles backup and restore operations for build files.
    
    Manages the creation and restoration of backup files for the Arduino
    framework build scripts, ensuring that original files can be restored
    when needed or when builds are cleaned.
    """

    def __init__(self, config: ComponentManagerConfig):
        """
        Initialize the backup manager with configuration access.

        Sets up the backup manager with access to configuration paths
        and settings needed for backup and restore operations.

        Args:
            config: Configuration manager instance providing access to paths
        """
        self.config = config

    def backup_pioarduino_build_py(self) -> None:
        """
        Create backup of the original pioarduino-build.py file.

        Creates a backup copy of the Arduino framework's build script
        with MCU-specific naming to prevent conflicts between different
        ESP32 variants. Only creates backup if it doesn't already exist.
        """
        if "arduino" not in self.config.env.subst("$PIOFRAMEWORK"):
            return

        build_py_path = str(Path(self.config.arduino_libs_mcu) / "pioarduino-build.py")
        backup_path = str(Path(self.config.arduino_libs_mcu) / f"pioarduino-build.py.{self.config.mcu}")

        _backup_build_script(build_py_path, backup_path)

    def restore_pioarduino_build_py(self, target=None, source=None, env=None) -> None:
        """
        Restore the original pioarduino-build.py from backup.

        Restores the original Arduino build script from the backup copy
        and removes the backup file. This is typically called during
        clean operations or when resetting the build environment.

        Args:
            target: Build target (unused, for PlatformIO compatibility)
            source: Build source (unused, for PlatformIO compatibility)
            env: Environment (unused, for PlatformIO compatibility)
        """
        build_py_path = str(Path(self.config.arduino_libs_mcu) / "pioarduino-build.py")
        backup_path = str(Path(self.config.arduino_libs_mcu) / f"pioarduino-build.py.{self.config.mcu}")

        _restore_build_script(build_py_path, backup_path)


class ComponentManager:
    """
    Main component manager that orchestrates all operations.

    Primary interface for component management operations, coordinating
    between specialized handlers for components, libraries, and backups.
    Uses composition pattern to organize functionality into focused classes.
    """

    def __init__(self, env):
        """
        Initialize the ComponentManager with composition pattern.

        Creates and configures all specialized handler instances using
        the composition pattern for better separation of concerns and
        maintainability. Each handler focuses on a specific aspect
        of component management.

        Args:
            env: PlatformIO environment object containing project configuration
        """
        self.config = ComponentManagerConfig(env)
        self.logger = ComponentLogger()
        self.component_handler = ComponentHandler(self.config, self.logger)
        self.library_handler = LibraryIgnoreHandler(self.config, self.logger)
        self.backup_manager = BackupManager(self.config)

    def handle_component_settings(self, add_components: bool = False, remove_components: bool = False) -> None:
        """
        Handle component operations by delegating to specialized handlers.

        Main entry point for component management operations. Coordinates
        component addition/removal and library ignore processing, then
        provides a summary of all changes made during the session.

        Args:
            add_components: Whether to process component additions from configuration
            remove_components: Whether to process component removals from configuration
        """
        self.component_handler.handle_component_settings(add_components, remove_components)
        self.library_handler.handle_lib_ignore()

        # Print summary
        changes = self.logger.get_changes_summary()
        if changes:
            self.logger.log_change(f"Session completed with {len(changes)} changes")

    def handle_lib_ignore(self) -> None:
        """
        Delegate lib_ignore handling to specialized handler.

        Provides direct access to library ignore processing for cases
        where only library handling is needed without component operations.
        """
        self.library_handler.handle_lib_ignore()

    def restore_pioarduino_build_py(self, target=None, source=None, env=None) -> None:
        """
        Delegate backup restoration to backup manager.

        Provides access to backup restoration functionality, typically
        used during clean operations or build environment resets.

        Args:
            target: Build target (unused, for PlatformIO compatibility)
            source: Build source (unused, for PlatformIO compatibility)
            env: Environment (unused, for PlatformIO compatibility)
        """
        self.backup_manager.restore_pioarduino_build_py(target, source, env)

    def get_changes_summary(self) -> List[str]:
        """
        Get summary of changes from logger.

        Provides access to the complete list of changes made during
        the current session for reporting or debugging purposes.

        Returns:
            List of change messages in chronological order
        """
        return self.logger.get_changes_summary()

    def print_changes_summary(self) -> None:
        """
        Print changes summary via logger.

        Outputs a formatted summary of all changes made during the
        session, useful for build reporting and debugging.
        """
        self.logger.print_changes_summary()

    def remove_no_lto_flags(self) -> bool:
        """
        Remove all -fno-lto flags from pioarduino-build.py.

        Removes all occurrences of -fno-lto from CCFLAGS, CFLAGS, CXXFLAGS,
        and LINKFLAGS in the Arduino build script.

        Returns:
            bool: True if successful, False otherwise
        """
        build_py_path = str(Path(self.config.arduino_libs_mcu) / "pioarduino-build.py")

        if not os.path.exists(build_py_path):
            print(f"Warning: pioarduino-build.py not found at {build_py_path}")
            return False

        try:
            with open(build_py_path, 'r', encoding='utf-8') as f:
                content = f.read()

            # Remove all -fno-lto flags
            modified_content = re.sub(r'["\']?-fno-lto["\']?,?\s*', '', content)

            # Clean up any resulting empty strings or double commas
            modified_content = re.sub(r',\s*,', ',', modified_content)
            modified_content = re.sub(r'\[\s*,', '[', modified_content)
            modified_content = re.sub(r',\s*\]', ']', modified_content)

            with open(build_py_path, 'w', encoding='utf-8') as f:
                f.write(modified_content)

            return True

        except (IOError, OSError) as e:
            print(f"Error removing -fno-lto flags: {e}")
            return False

    def apply_picolibc_flags(self) -> bool:
        """
        Apply picolibc-specific flags to pioarduino-build.py.

        When CONFIG_LIBC_PICOLIBC is enabled in custom_sdkconfig:
        - Removes all entries containing "newlib" from LINKFLAGS
        - Removes all "-specs=..." entries from all flag sections
        - Adds "-specs=picolibc.specs" to CFLAGS, CXXFLAGS, and LINKFLAGS

        Returns:
            bool: True if successful, False otherwise
        """
        build_py_path = str(Path(self.config.arduino_libs_mcu) / "pioarduino-build.py")

        if not os.path.exists(build_py_path):
            print(f"Warning: pioarduino-build.py not found at {build_py_path}")
            return False

        try:
            with open(build_py_path, 'r', encoding='utf-8') as f:
                content = f.read()

            # Idempotency guard: exit early if picolibc.specs is already present
            if '-specs=picolibc.specs' in content:
                return True

            modified = False

            # Step 1: Remove all entries containing "newlib" from LINKFLAGS
            linkflags_pattern = r'(LINKFLAGS=\[)(.*?)(\])'
            linkflags_match = re.search(linkflags_pattern, content, re.DOTALL)
            if linkflags_match:
                linkflags_content = linkflags_match.group(2)
                # Remove lines containing "newlib"
                linkflags_lines = linkflags_content.split('\n')
                filtered_lines = [line for line in linkflags_lines if 'newlib' not in line]
                # Only mark as modified if lines were actually removed
                if len(filtered_lines) != len(linkflags_lines):
                    new_linkflags_content = '\n'.join(filtered_lines)
                    content = content[:linkflags_match.start(2)] + new_linkflags_content + content[linkflags_match.end(2):]
                    modified = True

            # Step 2: Remove all "-specs=..." entries from all sections
            # Pattern matches "-specs=..." with optional quotes and comma
            specs_pattern = r'["\']?-specs=[^"\']*["\']?,?\s*\n?\s*'
            content, n_subs = re.subn(specs_pattern, '', content)
            if n_subs > 0:
                modified = True

            # Step 3: Add "-specs=picolibc.specs" to CFLAGS, CXXFLAGS, and LINKFLAGS
            # Add to CFLAGS
            if 'CFLAGS=[' in content:
                cflags_start = content.find('CFLAGS=[')
                cflags_section_start = cflags_start + len('CFLAGS=[')
                content = (content[:cflags_section_start] + 
                          '\n        "-specs=picolibc.specs",' + 
                          content[cflags_section_start:])
                modified = True

            # Add to CXXFLAGS
            if 'CXXFLAGS=[' in content:
                cxxflags_start = content.find('CXXFLAGS=[')
                cxxflags_section_start = cxxflags_start + len('CXXFLAGS=[')
                content = (content[:cxxflags_section_start] + 
                          '\n        "-specs=picolibc.specs",' + 
                          content[cxxflags_section_start:])
                modified = True

            # Add to LINKFLAGS
            if 'LINKFLAGS=[' in content:
                linkflags_start = content.find('LINKFLAGS=[')
                linkflags_section_start = linkflags_start + len('LINKFLAGS=[')
                content = (content[:linkflags_section_start] + 
                          '\n        "-specs=picolibc.specs",' + 
                          content[linkflags_section_start:])
                modified = True

            # Clean up any resulting formatting issues
            content = re.sub(r',\s*,', ',', content)
            content = re.sub(r'\[\s*,', '[', content)
            content = re.sub(r',\s*\]', ']', content)

            if modified:
                with open(build_py_path, 'w', encoding='utf-8') as f:
                    f.write(content)

                print("*** Applied picolibc flags for Arduino compile ***")
            return True

        except (IOError, OSError) as e:
            print(f"Error applying picolibc flags: {e}")
            return False

    def add_lto_flags(self) -> bool:
        """
        Add LTO flags to pioarduino-build.py.

        Adds -flto=auto to CCFLAGS, CFLAGS, CXXFLAGS and -flto to LINKFLAGS
        in the Arduino build script. Flags are inserted right after the opening bracket.

        Returns:
            bool: True if successful, False otherwise
        """
        build_py_path = str(Path(self.config.arduino_libs_mcu) / "pioarduino-build.py")

        if not os.path.exists(build_py_path):
            print(f"Warning: pioarduino-build.py not found at {build_py_path}")
            return False

        try:
            with open(build_py_path, 'r', encoding='utf-8') as f:
                content = f.read()

            if '"-flto=auto",' in content:
                return True

            modified = False

            # Add -flto=auto to CCFLAGS right after the opening bracket
            if 'CCFLAGS=[' in content:
                ccflags_start = content.find('CCFLAGS=[')
                ccflags_section_start = ccflags_start + len('CCFLAGS=[')
                content = (content[:ccflags_section_start] + 
                          '\n        "-flto=auto",' + 
                          content[ccflags_section_start:])
                modified = True

            # Add -flto=auto to CFLAGS right after the opening bracket
            if 'CFLAGS=[' in content:
                cflags_start = content.find('CFLAGS=[')
                cflags_section_start = cflags_start + len('CFLAGS=[')
                content = (content[:cflags_section_start] + 
                          '\n        "-flto=auto",' + 
                          content[cflags_section_start:])
                modified = True

            # Add -flto=auto to CXXFLAGS right after the opening bracket
            if 'CXXFLAGS=[' in content:
                cxxflags_start = content.find('CXXFLAGS=[')
                cxxflags_section_start = cxxflags_start + len('CXXFLAGS=[')
                content = (content[:cxxflags_section_start] + 
                          '\n        "-flto=auto",' + 
                          content[cxxflags_section_start:])
                modified = True

            # Add -flto to LINKFLAGS right after the opening bracket
            if 'LINKFLAGS=[' in content:
                linkflags_start = content.find('LINKFLAGS=[')
                linkflags_section_start = linkflags_start + len('LINKFLAGS=[')
                content = (content[:linkflags_section_start] + 
                          '\n        "-flto",' + 
                          content[linkflags_section_start:])
                modified = True

            if modified:
                with open(build_py_path, 'w', encoding='utf-8') as f:
                    f.write(content)

                print("*** Added LTO flags for Arduino compile ***")
                return True

        except (IOError, OSError) as e:
            print(f"Error adding LTO flags: {e}")
            return False

    _IGNORED_COMPONENT_SUBDIRS = frozenset({
        "test", "tests", "examples", "demos", "docs", ".git",
        ".devcontainer", "scripts", "zephyr", "sbom", "configs", "env_support"
    })

    def _get_custom_component_fs_names(self) -> List[str]:
        """Return filesystem-safe component names from custom_component_add."""
        add_option = self.config.env.GetProjectOption("custom_component_add", None)
        if not add_option:
            return []
        entries = add_option if isinstance(add_option, (list, tuple)) else str(add_option).splitlines()
        names: List[str] = []
        for entry in entries:
            entry = str(entry).strip()
            if not entry:
                continue
            comp_name, _ = self.component_handler._parse_component_entry(entry)
            fs_name = self.component_handler._convert_component_name_to_filesystem(comp_name)
            if fs_name and fs_name not in names:
                names.append(fs_name)
        return names

    _CMAKE_REGISTER_KEYWORDS = (
        "SRCS", "SRC_DIRS", "EXCLUDE_SRCS", "INCLUDE_DIRS", "PRIV_INCLUDE_DIRS",
        "REQUIRES", "PRIV_REQUIRES", "LDFRAGMENTS", "EMBED_FILES",
        "EMBED_TXTFILES", "KCONFIG", "WHOLE_ARCHIVE",
    )

    def _collect_added_components(self, content: str) -> List[str]:
        """Collect configured custom_component_add components and added transitive deps."""
        configured = self._get_custom_component_fs_names()
        if not configured:
            return []

        project_dir = getattr(self.config, "project_dir", None) or self.config.env.subst("$PROJECT_DIR")
        managed_dir = Path(project_dir) / "managed_components"

        existing_libs = set(re.findall(r'["\']-l([A-Za-z0-9_.+-]+)["\']', content))
        components = list(configured)

        if managed_dir.is_dir():
            for entry in sorted(managed_dir.iterdir()):
                if not entry.is_dir():
                    continue
                name = entry.name
                if name in components:
                    continue
                stripped = name[len("espressif__"):] if name.startswith("espressif__") else name
                if name in existing_libs or stripped in existing_libs:
                    continue
                if any(f"{q}{cand}{q}" in content for q in ('"', "'") for cand in (name, stripped)):
                    continue
                components.append(name)

        return components

    @classmethod
    def _has_header_files(cls, directory: Path) -> bool:
        return any(
            p.is_file() and p.suffix in (".h", ".hpp")
            for p in directory.iterdir()
        )

    @classmethod
    def _parse_cmake_include_dirs(cls, comp_dir: Path) -> List[str]:
        """Extract literal INCLUDE_DIRS from a component's CMakeLists.txt."""
        cmake_file = comp_dir / "CMakeLists.txt"
        if not cmake_file.is_file():
            return []
        try:
            text = cmake_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return []

        match = re.search(r'\bidf_component_register\s*\((.*?)\)', text, re.DOTALL)
        if not match:
            return []

        cmake_vars: Dict[str, List[str]] = {}
        for var_match in re.finditer(r'\bset\s*\(\s*([A-Za-z0-9_]+)\s+(.*?)\)', text, re.DOTALL):
            var_name = var_match.group(1)
            var_body = re.sub(r'#[^\n]*', '', var_match.group(2))
            var_tokens = re.findall(r'"([^"]*)"|\'([^\']*)\'|([^\s()]+)', var_body)
            cmake_vars[var_name] = [a or b or c for a, b, c in var_tokens]

        body = re.sub(r'#[^\n]*', '', match.group(1))
        tokens = re.findall(r'"([^"]*)"|\'([^\']*)\'|([^\s()]+)', body)
        flat_tokens = [a or b or c for a, b, c in tokens]

        include_dirs: List[str] = []
        collecting = False
        for tok in flat_tokens:
            if tok in cls._CMAKE_REGISTER_KEYWORDS:
                collecting = (tok == "INCLUDE_DIRS")
                continue
            if not collecting:
                continue
            expanded_tokens = [tok]
            if "${" in tok:
                var_ref = re.fullmatch(r'\$\{([A-Za-z0-9_]+)\}', tok)
                if var_ref and var_ref.group(1) in cmake_vars:
                    expanded_tokens = cmake_vars[var_ref.group(1)]
                else:
                    continue
            for item in expanded_tokens:
                if "$" in item:
                    continue
                resolved = (comp_dir / item).resolve()
                if resolved.is_dir():
                    resolved_str = str(resolved)
                    if resolved_str not in include_dirs:
                        include_dirs.append(resolved_str)
        return include_dirs

    @classmethod
    def _collect_component_include_dirs(cls, comp_dir: Path) -> List[str]:
        """Collect include directories for a managed IDF component."""
        if not comp_dir.is_dir():
            return []

        cmake_includes = cls._parse_cmake_include_dirs(comp_dir)
        if cmake_includes:
            return cmake_includes

        include_dirs: List[str] = []
        inc_sub = comp_dir / "include"
        if inc_sub.is_dir():
            include_dirs.append(str(inc_sub))

        if cls._has_header_files(comp_dir) or not inc_sub.is_dir():
            root_str = str(comp_dir)
            if root_str not in include_dirs:
                include_dirs.append(root_str)

        if not inc_sub.is_dir() and not cls._has_header_files(comp_dir):
            for child in sorted(comp_dir.iterdir()):
                if (child.is_dir()
                        and child.name not in cls._IGNORED_COMPONENT_SUBDIRS
                        and cls._has_header_files(child)):
                    include_dirs.append(str(child))

        return include_dirs

    @classmethod
    def _is_ignored_component_include(cls, inc: str, comp_dir: Path) -> bool:
        try:
            rel = Path(inc).resolve().relative_to(comp_dir.resolve())
        except (OSError, ValueError):
            return False
        return bool(rel.parts) and rel.parts[0] in cls._IGNORED_COMPONENT_SUBDIRS

    def apply_custom_component_add(self) -> bool:
        """
        Add include paths and linker flags for custom_component_add components
        to pioarduino-build.py.

        Returns:
            bool: True if successful, False otherwise
        """
        build_py_path = str(Path(self.config.arduino_libs_mcu) / "pioarduino-build.py")

        if not os.path.exists(build_py_path):
            print(f"Warning: pioarduino-build.py not found at {build_py_path}")
            return False

        try:
            with open(build_py_path, 'r', encoding='utf-8') as f:
                content = f.read()

            components = self._collect_added_components(content)
            if not components:
                return True

            project_dir = getattr(self.config, "project_dir", None) or self.config.env.subst("$PROJECT_DIR")
            managed_dir = Path(project_dir) / "managed_components"
            lib_dir = Path(self.config.arduino_libs_mcu) / "lib"

            component_libs_map: Dict[str, List[str]] = {}
            libs_manifest = Path(self.config.arduino_libs_mcu) / "custom_component_libs.json"
            if libs_manifest.is_file():
                try:
                    loaded = json.loads(libs_manifest.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        component_libs_map = loaded
                except (OSError, ValueError):
                    pass

            component_includes_map: Dict[str, List[str]] = {}
            includes_manifest = Path(self.config.arduino_libs_mcu) / "custom_component_includes.json"
            if includes_manifest.is_file():
                try:
                    loaded = json.loads(includes_manifest.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        component_includes_map = loaded
                except (OSError, ValueError):
                    pass

            existing_libs = set(re.findall(r'["\']-l([A-Za-z0-9_.+-]+)["\']', content))
            include_paths: List[str] = []
            lib_flags: List[str] = []

            for comp in components:
                comp_dir = managed_dir / comp
                if comp in component_includes_map:
                    comp_includes = [
                        inc for inc in component_includes_map[comp]
                        if not self._is_ignored_component_include(inc, comp_dir)
                    ]
                    inc_sub = comp_dir / "include"
                    if inc_sub.is_dir():
                        inc_sub_str = str(inc_sub)
                        if inc_sub_str not in comp_includes and str(inc_sub.resolve()) not in comp_includes:
                            comp_includes.append(inc_sub_str)
                else:
                    comp_includes = self._collect_component_include_dirs(comp_dir)
                for inc in comp_includes:
                    if inc not in include_paths:
                        include_paths.append(inc)
                archive_names = component_libs_map.get(comp) or [comp]
                for archive_name in archive_names:
                    if archive_name in existing_libs:
                        continue
                    if (lib_dir / f"lib{archive_name}.a").is_file():
                        flag = f"-l{archive_name}"
                        if flag not in lib_flags:
                            lib_flags.append(flag)

            modified = False

            if include_paths:
                cpppath_match = re.search(r'(?m)^    CPPPATH=\[', content) or re.search(r'CPPPATH=\[', content)
                if cpppath_match:
                    insert_pos = cpppath_match.end()
                    new_entries = "".join(
                        f"\n        {repr(inc)},"
                        for inc in include_paths
                        if repr(inc) not in content
                    )
                    if new_entries:
                        content = content[:insert_pos] + new_entries + content[insert_pos:]
                        modified = True

            if lib_flags:
                libs_match = re.search(r'(?m)^    LIBS=\[', content)
                if not libs_match:
                    matches = list(re.finditer(r'LIBS=\[', content))
                    libs_match = matches[-1] if matches else None
                if libs_match:
                    insert_pos = libs_match.end()
                    new_entries = "".join(
                        f"\n        {repr(flag)},"
                        for flag in lib_flags
                        if repr(flag) not in content[insert_pos:]
                    )
                    if new_entries:
                        content = content[:insert_pos] + new_entries + content[insert_pos:]
                        modified = True

            if modified:
                with open(build_py_path, 'w', encoding='utf-8') as f:
                    f.write(content)
                self.logger.log_change(
                    f"Added custom component paths/libs to pioarduino-build.py: {', '.join(components)}"
                )
                print(f"*** Added custom_component_add paths and libs: {', '.join(components)} ***")

            return True

        except (IOError, OSError) as e:
            print(f"Error applying custom_component_add: {e}")
            return False
