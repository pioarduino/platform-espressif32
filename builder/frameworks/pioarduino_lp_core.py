# Copyright 2014-present PlatformIO <contact@platformio.org>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Build the LP-core image from arduino_ulp_lp_code.h for PlatformIO."""

import re
import subprocess
import sys
from os.path import join
from pathlib import Path

MARCH = "-march=rv32imac_zicsr_zifencei_zaamo_zalrsc"
CFLAGS = [
    "-Os",
    "-ggdb",
    MARCH,
    "-mdiv",
    "-fdata-sections",
    "-ffunction-sections",
    "-DIS_ULP_COCPU",
]
P4_ALIAS = 0x40000000
P4_LP_BASE = 0x50000000
RTC_SLOW_BASE = 0x50000000
ULP_CHIPS = {"esp32s2", "esp32s3"}
FSM_CHIPS = {"esp32", "esp32s2", "esp32s3"}
ULP_MARCH = "-march=rv32imc_zicsr_zifencei"
ULP_CFLAGS = [
    "-Os",
    "-ggdb",
    ULP_MARCH,
    "-mdiv",
    "-fdata-sections",
    "-ffunction-sections",
    "-DIS_ULP_COCPU",
    "-DULP_RISCV_REGISTER_OPS",
]
SYM_RE = re.compile(
    r"^.*(?P<address>[a-fA-F0-9]{8})\s+(?P<size>\d+) "
    r"(OBJECT|NOTYPE)\s+GLOBAL\s+DEFAULT\s+(?P<section>\S+) (?P<name>\S+)\s*$"
)


def _require_riscv(path: Path) -> Path:
    if "xtensa" in path.name.lower():
        raise RuntimeError(
            "LP-core RISC-V must be compiled with riscv32-esp-elf-gcc. "
            f"{path.name} is not the RISC-V toolchain"
        )
    return path


def _base_chip(chip: str) -> str:
    return chip.split("_", 1)[0]


def _find_lp_source(env, header_name: str = "arduino_ulp_lp_code.h") -> Path | None:
    """Locate an ULP/LP header in the PlatformIO project."""
    for var in ("$PROJECT_SRC_DIR", "$PROJECT_INCLUDE_DIR", "$PROJECT_DIR"):
        candidate_dir = env.subst(var)
        if not candidate_dir or candidate_dir.startswith("$"):
            continue
        candidate = Path(candidate_dir) / header_name
        if candidate.is_file():
            return candidate.resolve()
    return None


def _toolchain_dir(platform, name: str) -> Path | None:
    """Return an optional toolchain package directory.

    get_package_dir() can return None for IDF-style tool packages whose
    installed spec (file://...) does not match the platform.json download
    URL, so fall back to the on-disk packages directory.
    """
    pkg_dir = platform.get_package_dir(name)
    if pkg_dir:
        return Path(pkg_dir)
    packages_dir = getattr(platform, "packages_dir", None)
    if packages_dir:
        candidate = Path(packages_dir) / name
        if candidate.is_dir():
            return candidate
    return None


def _install_toolchain(platform, name: str) -> bool:
    """Install an optional toolchain package declared in platform.json."""
    try:
        platform.install_tool(name)
    except Exception as exc:
        sys.stderr.write(f"Error: failed to install {name}: {exc}\n")
        return False
    # get_installed() caches the package listing; drop it so the freshly
    # installed toolchain is visible to get_package_dir().
    pm = getattr(platform, "pm", None)
    if pm is not None:
        pm.memcache_reset()
    return _toolchain_dir(platform, name) is not None


def _find_riscv_tool(env, platform, name: str) -> Path | None:
    """Resolve a RISC-V toolchain executable, installing toolchain-riscv32-esp on demand."""

    def _lookup() -> Path | None:
        toolchain_dir = _toolchain_dir(platform, "toolchain-riscv32-esp")
        if toolchain_dir:
            found = env.WhereIs(name, str(toolchain_dir / "bin"))
            if found:
                return _require_riscv(Path(found))
        found = env.WhereIs(name)
        return _require_riscv(Path(found)) if found else None

    found = _lookup()
    if found is None and name == "riscv32-esp-elf-gcc":
        if _install_toolchain(platform, "toolchain-riscv32-esp"):
            found = _lookup()
    return found


def _find_ulp_tool(env, platform, name: str) -> Path | None:
    """Resolve an esp32ulp-elf tool, installing toolchain-esp32ulp on demand."""

    def _lookup() -> Path | None:
        toolchain_dir = _toolchain_dir(platform, "toolchain-esp32ulp")
        if toolchain_dir:
            found = env.WhereIs(name, str(toolchain_dir / "bin"))
            if found:
                return Path(found)
        found = env.WhereIs(name)
        return Path(found) if found else None

    found = _lookup()
    if found is None and _install_toolchain(platform, "toolchain-esp32ulp"):
        found = _lookup()
    return found


def _find_cc(env, platform) -> Path | None:
    """Resolve the chip's C compiler for the FSM preprocessing step."""
    cc_name = env.subst("$CC")
    if not cc_name or cc_name.startswith("$"):
        return None
    found = env.WhereIs(cc_name)
    if found:
        return Path(found)
    for pkg in ("toolchain-xtensa-esp-elf", "toolchain-riscv32-esp"):
        toolchain_dir = _toolchain_dir(platform, pkg)
        if toolchain_dir:
            found = env.WhereIs(cc_name, str(toolchain_dir / "bin"))
            if found:
                return Path(found)
    return None


def _sdkconfig_dir(libs_dir: Path, chip: str, memory_type: str = "") -> Path | None:
    chip_root = libs_dir / chip
    if not chip_root.is_dir():
        return None
    candidates = []
    if memory_type:
        candidates.append(chip_root / memory_type / "include" / "sdkconfig.h")
    candidates.append(chip_root / "qio_qspi" / "include" / "sdkconfig.h")
    for preferred in candidates:
        if preferred.is_file():
            return preferred.parent
    found = sorted(chip_root.glob("*/include/sdkconfig.h"))
    return found[0].parent if found else None


def _config_value(text: str, name: str) -> str | None:
    match = re.search(rf"^\s*#define\s+{name}\s+(\S+)", text, re.M)
    return match.group(1) if match else None


def _config_enabled(text: str, name: str) -> bool:
    value = _config_value(text, name)
    return value not in (None, "0")


def _include_dirs(libs_dir: Path, chip: str, sdk_dir: Path, source_dir: Path) -> list[Path]:
    inc = libs_dir / chip / "include"
    flags_inc = libs_dir / chip / "flags" / "includes"
    # LP-only headers stay off the HP include list. This compile is the one place they are visible.
    dirs = [
        sdk_dir,
        source_dir,
        inc / "ulp" / "lp_core" / "lp_core" / "include",
        inc / "ulp" / "lp_core" / "include",
        inc / "ulp" / "lp_core" / "shared" / "include",
    ]
    if flags_inc.is_file():
        tokens = flags_inc.read_text(encoding="utf-8", errors="replace").split()
        for idx, token in enumerate(tokens):
            if token == "-iwithprefixbefore" and idx + 1 < len(tokens):
                dirs.append(inc / tokens[idx + 1])
    elif inc.is_dir():
        for path in inc.rglob("*"):
            if path.is_dir() and path.name in ("include", "register", chip):
                dirs.append(path)
    unique = []
    seen = set()
    for path in dirs:
        key = str(path.resolve()) if path.exists() else str(path)
        if key not in seen and path.is_dir():
            seen.add(key)
            unique.append(path)
    return unique


def newest(paths: list[Path]) -> float:
    return max(path.stat().st_mtime for path in paths)


def _local_header_inputs(source_dir: Path) -> list[Path]:
    header_suffixes = {".h", ".hh", ".hpp", ".hxx", ".inc"}
    return [
        path
        for path in source_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in header_suffixes
    ]


def _run_tool(cmd: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    # Windows rejects a command line past 32767 characters. The chip include
    # list is that long, so the compiler reads it from a response file.
    if sum(len(part) + 1 for part in cmd) > 8000:
        rsp = cwd / "compiler_args.rsp"
        lines = [part.replace("\\", "/") for part in cmd[1:]]
        rsp.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        cmd = [cmd[0], f"@{rsp}"]
    result = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)
    if check and result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise RuntimeError(f"LP-core build command failed: {cmd[0]}")
    return result


def _linked_image_size(log: str, script: Path) -> int | None:
    if not any(phrase in log for phrase in ("not within region", "overflowed", "overlaps section")):
        return None
    text = script.read_text(encoding="utf-8", errors="replace")
    origin = re.search(r"ORIGIN = \((0x[0-9A-Fa-f]+|[0-9]+)\)", text)
    if origin is None:
        origin = re.search(r"ORIGIN = (0x[0-9A-Fa-f]+|[0-9]+)", text)
    if origin is None:
        return None
    base = int(origin.group(1), 0)
    ends = [int(addr, 16) for addr in re.findall(r"address (0x[0-9A-Fa-f]+)", log)]
    ends.extend(int(end, 16) + 1 for end in re.findall(r"LMA \[[0-9A-Fa-f]+,([0-9A-Fa-f]+)\]", log))
    if not ends:
        return None
    size = max(ends) - base
    return size if size > 0 else None


def _hp_address(addr: int, chip: str) -> int:
    if _base_chip(chip) == "esp32p4" and addr < P4_LP_BASE:
        return addr + P4_ALIAS
    return addr


def _write_header(readelf: Path, elf: Path, binary: Path, header: Path, chip: str) -> None:
    sym = subprocess.run([str(readelf), "-sW", str(elf)], text=True, capture_output=True, check=False)
    if sym.returncode != 0:
        sys.stderr.write(sym.stderr)
        raise RuntimeError("riscv32-esp-elf-readelf failed")
    macros = []
    for line in sym.stdout.splitlines():
        match = SYM_RE.match(line)
        if not match:
            continue
        addr = _hp_address(int(match.group("address"), 16), chip)
        size = int(match.group("size"))
        name = "ulp_" + match.group("name")
        if size > 4:
            macros.append(f"#define {name} ((volatile uint32_t *)0x{addr:08x})")
        else:
            macros.append(f"#define {name} (*(volatile uint32_t *)0x{addr:08x})")
    data = binary.read_bytes()
    body = ", ".join(f"0x{byte:02x}" for byte in data)
    text = f"""#pragma once
#include <stddef.h>
#include <stdint.h>

/* Chip variant: {chip} */
/* Addresses the HP core uses for LP-core globals. */
{chr(10).join(macros)}

#define LP_CORE_IMAGE_DECLARE() static const uint8_t lp_core_image[] __attribute__((used, retain)) = {{ {body} }}; static const size_t lp_core_image_len __attribute__((used, retain)) = sizeof(lp_core_image)
"""
    header.write_text(text, encoding="utf-8", newline="\n")


def _write_stub(header: Path, reason: str | None = None) -> None:
    header.parent.mkdir(parents=True, exist_ok=True)
    for name in ("ulp.elf", "ulp.bin"):
        image = header.parent / name
        if image.is_file():
            image.unlink()
    if reason is None:
        reason = "Add arduino_ulp_lp_code.h to the sketch folder before using LP_CORE_IMAGE_DECLARE()."
    header.write_text(
        f"""#pragma once
/* This sketch has no LP-core image. */
#define LP_CORE_IMAGE_DECLARE() _Static_assert(0, "{reason}")
""",
        encoding="utf-8",
        newline="\n",
    )
    print(f"no LP-core image for this build ({header})")


def _build_lp_image(env, platform, libs_dir: Path, chip: str, memory_type: str, source: Path, out_dir: Path) -> None:
    gcc = _find_riscv_tool(env, platform, "riscv32-esp-elf-gcc")
    if not gcc:
        raise RuntimeError("riscv32-esp-elf-gcc was not found (toolchain-riscv32-esp)")
    suffix = ".exe" if gcc.suffix == ".exe" else ""
    objcopy = gcc.with_name(f"riscv32-esp-elf-objcopy{suffix}")
    readelf = gcc.with_name(f"riscv32-esp-elf-readelf{suffix}")

    sdk_dir = _sdkconfig_dir(libs_dir, chip, memory_type)
    if sdk_dir is None:
        raise RuntimeError(f"sdkconfig.h was not found under {libs_dir / chip}")

    sdk_text = (sdk_dir / "sdkconfig.h").read_text(encoding="utf-8", errors="replace")
    reserve_text = _config_value(sdk_text, "CONFIG_ULP_COPROC_RESERVE_MEM")
    if reserve_text is None:
        raise RuntimeError("CONFIG_ULP_COPROC_RESERVE_MEM is not set in sdkconfig.h")
    reserve = int(reserve_text, 0)

    script = libs_dir / chip / "ld" / "lp_core_riscv.ld"
    archive = libs_dir / chip / "lib" / "libulp_lp_core.a"
    lp_headers = libs_dir / chip / "include" / "ulp"
    if not script.is_file():
        raise RuntimeError(f"LP linker script is missing: {script}")
    if not archive.is_file():
        raise RuntimeError(f"LP runtime archive is missing: {archive}")
    if not (lp_headers / "lp_core" / "include").is_dir() and not (
        lp_headers / "lp_core" / "lp_core" / "include"
    ).is_dir():
        raise RuntimeError(f"LP headers are missing: {lp_headers}")

    mcu = _base_chip(chip)
    rom_dir = libs_dir / chip / "ld"
    rom_scripts = [
        rom_dir / name
        for name in (
            f"{mcu}lp.rom.ld",
            f"{mcu}lp.rom.newlib.ld",
            f"{mcu}lp.rom.version.ld",
            f"{mcu}lp.rom.api.ld",
        )
    ]
    peripherals = rom_dir / f"{mcu}.peripherals.ld"
    if not peripherals.is_file():
        raise RuntimeError(f"peripherals linker script is missing: {peripherals}")

    elf = out_dir / "ulp.elf"
    binary = out_dir / "ulp.bin"
    header = out_dir / "lp_core_image.h"

    inputs = [
        source,
        Path(__file__).resolve(),
        script,
        archive,
        sdk_dir / "sdkconfig.h",
        peripherals,
    ]
    inputs.extend(p for p in rom_scripts if _config_enabled(sdk_text, "CONFIG_ESP_ROM_HAS_LP_ROM"))
    inputs.extend(_local_header_inputs(source.parent))
    header_text = header.read_text(encoding="utf-8", errors="replace") if header.is_file() else ""
    header_ready = (
        "static const uint8_t lp_core_image[] __attribute__((used, retain))" in header_text
        and f"/* Chip variant: {chip} */" in header_text
    )
    if elf.is_file() and binary.is_file() and header_ready and newest(inputs) <= elf.stat().st_mtime:
        print(f"lp core image {binary.stat().st_size} bytes (unchanged)")
        return

    out_dir.mkdir(parents=True, exist_ok=True)
    includes = _include_dirs(libs_dir, chip, sdk_dir, source.parent)

    obj = out_dir / "obj" / (source.name + ".obj")
    obj.parent.mkdir(parents=True, exist_ok=True)
    lang = ["-x", "assembler-with-cpp"] if source.suffix.lower() == ".s" else ["-x", "c"]
    compile_cmd = [str(gcc), *lang, "-c", *CFLAGS]
    compile_cmd.extend(f"-I{inc}" for inc in includes)
    compile_cmd.extend([str(source), "-o", str(obj)])
    _run_tool(compile_cmd, out_dir)

    # Whole-archive keeps the runtime startup and lets a strong sketch ISR replace a weak one.
    link_cmd = [
        str(gcc),
        MARCH,
        "-nostartfiles",
        "--specs=nano.specs",
        "--specs=nosys.specs",
        "-Wl,--gc-sections",
        "-Wl,--no-warn-rwx-segments",
        f"-Wl,-T,{script}",
        f"-Wl,-T,{peripherals}",
        "-o",
        str(elf),
        str(obj),
        "-Wl,--whole-archive",
        str(archive),
        "-Wl,--no-whole-archive",
    ]
    if _config_enabled(sdk_text, "CONFIG_ESP_ROM_HAS_LP_ROM"):
        for rom_script in rom_scripts:
            if not rom_script.is_file():
                raise RuntimeError(f"LP ROM linker script is missing: {rom_script}")
            link_cmd.append(f"-Wl,-T,{rom_script}")

    result = _run_tool(link_cmd, out_dir, check=False)
    if result.returncode != 0:
        log = result.stdout + result.stderr
        sys.stderr.write(log)
        if elf.is_file():
            elf.unlink()
        size = _linked_image_size(log, script)
        if size is not None and size > reserve:
            raise RuntimeError(f"LP-core image is {size} bytes, larger than the {reserve} byte reserve")
        raise RuntimeError(f"LP-core link failed: {link_cmd[0]}")

    _run_tool([str(objcopy), "-O", "binary", str(elf), str(binary)], out_dir)
    size = binary.stat().st_size
    print(f"lp core image {size} bytes")
    if size > reserve:
        raise RuntimeError(f"LP-core image is {size} bytes, larger than the {reserve} byte reserve")
    _write_header(readelf, elf, binary, header, chip)


def _write_ulp_header(readelf: Path, elf: Path, binary: Path, header: Path, chip: str) -> None:
    sym = subprocess.run(
        [str(readelf), "-sW", str(elf)], text=True, capture_output=True, check=False
    )
    if sym.returncode != 0:
        sys.stderr.write(sym.stderr)
        raise RuntimeError("riscv32-esp-elf-readelf failed")
    macros = []
    for line in sym.stdout.splitlines():
        match = SYM_RE.match(line)
        if not match:
            continue
        # ulp_riscv.ld links at address 0. The HP core sees that RAM at 0x50000000.
        addr = int(match.group("address"), 16) + RTC_SLOW_BASE
        size = int(match.group("size"))
        name = "ulp_" + match.group("name")
        if size > 4:
            macros.append(f"#define {name} ((volatile uint32_t *)0x{addr:08x})")
        else:
            macros.append(f"#define {name} (*(volatile uint32_t *)0x{addr:08x})")
    data = binary.read_bytes()
    body = ", ".join(f"0x{byte:02x}" for byte in data)
    text = f"""#pragma once
#include <stddef.h>
#include <stdint.h>

/* Chip variant: {chip} */
/* Addresses the HP core uses for ULP RISC-V globals. */
{chr(10).join(macros)}

#define ULP_RISCV_IMAGE_DECLARE() static const uint8_t ulp_riscv_image[] __attribute__((used)) = {{ {body} }}; static const size_t ulp_riscv_image_len __attribute__((used)) = sizeof(ulp_riscv_image)
"""
    header.write_text(text, encoding="utf-8", newline="\n")


def _write_ulp_stub(header: Path, present_on_other_chip: bool) -> None:
    header.parent.mkdir(parents=True, exist_ok=True)
    for name in ("ulp_riscv.elf", "ulp_riscv.bin"):
        image = header.parent / name
        if image.is_file():
            image.unlink()
    if present_on_other_chip:
        reason = "ULP RISC-V images are built only for ESP32-S2 and ESP32-S3."
    else:
        reason = "Add arduino_ulp_lp_code.h to the sketch folder before using ULP_RISCV_IMAGE_DECLARE()."
    header.write_text(
        f"""#pragma once
/* This sketch has no ULP RISC-V image. */
#define ULP_RISCV_IMAGE_DECLARE() _Static_assert(0, "{reason}")
""",
        encoding="utf-8",
        newline="\n",
    )
    print(f"no ULP RISC-V program for this build ({header})")


def _build_ulp_riscv_image(env, platform, libs_dir: Path, chip: str, memory_type: str, source: Path, out_dir: Path) -> None:
    """Build the ULP RISC-V image for ESP32-S2/S3 (ulp_riscv.ld / libulp_riscv.a)."""
    gcc = _find_riscv_tool(env, platform, "riscv32-esp-elf-gcc")
    if not gcc:
        raise RuntimeError("riscv32-esp-elf-gcc was not found (toolchain-riscv32-esp)")
    suffix = ".exe" if gcc.suffix == ".exe" else ""
    objcopy = gcc.with_name(f"riscv32-esp-elf-objcopy{suffix}")
    readelf = gcc.with_name(f"riscv32-esp-elf-readelf{suffix}")

    sdk_dir = _sdkconfig_dir(libs_dir, chip, memory_type)
    if sdk_dir is None:
        raise RuntimeError(f"sdkconfig.h was not found under {libs_dir / chip}")
    sdk_text = (sdk_dir / "sdkconfig.h").read_text(encoding="utf-8", errors="replace")
    reserve_text = _config_value(sdk_text, "CONFIG_ULP_COPROC_RESERVE_MEM")
    if reserve_text is None:
        raise RuntimeError("CONFIG_ULP_COPROC_RESERVE_MEM is not set in sdkconfig.h")
    reserve = int(reserve_text, 0)

    script = libs_dir / chip / "ld" / "ulp_riscv.ld"
    archive = libs_dir / chip / "lib" / "libulp_riscv.a"
    ulp_headers = libs_dir / chip / "include" / "ulp" / "ulp_riscv"
    if not script.is_file():
        raise RuntimeError(f"ULP linker script is missing: {script}")
    if not archive.is_file():
        raise RuntimeError(f"ULP runtime archive is missing: {archive}")
    if not (ulp_headers / "ulp_core" / "include").is_dir():
        raise RuntimeError(f"ULP headers are missing: {ulp_headers}")

    mcu = _base_chip(chip)
    peripherals = libs_dir / chip / "ld" / f"ulp_{mcu}.peripherals.ld"
    if not peripherals.is_file():
        raise RuntimeError(f"ULP peripherals linker script is missing: {peripherals}")

    elf = out_dir / "ulp_riscv.elf"
    binary = out_dir / "ulp_riscv.bin"
    header = out_dir / "ulp_riscv_image.h"

    inputs = [
        source,
        Path(__file__).resolve(),
        script,
        archive,
        sdk_dir / "sdkconfig.h",
        peripherals,
    ]
    inputs.extend(_local_header_inputs(source.parent))
    header_text = header.read_text(encoding="utf-8", errors="replace") if header.is_file() else ""
    header_ready = (
        "static const uint8_t ulp_riscv_image[] __attribute__((used))" in header_text
        and f"/* Chip variant: {chip} */" in header_text
    )
    if elf.is_file() and binary.is_file() and header_ready and newest(inputs) <= elf.stat().st_mtime:
        print(f"ulp riscv image {binary.stat().st_size} bytes (unchanged)")
        return

    out_dir.mkdir(parents=True, exist_ok=True)
    includes = _include_dirs(libs_dir, chip, sdk_dir, source.parent)

    obj = out_dir / "obj" / (source.name + ".obj")
    obj.parent.mkdir(parents=True, exist_ok=True)
    lang = ["-x", "assembler-with-cpp"] if source.suffix.lower() == ".s" else ["-x", "c"]
    compile_cmd = [str(gcc), *lang, "-c", *ULP_CFLAGS]
    compile_cmd.extend(f"-I{inc}" for inc in includes)
    compile_cmd.extend([str(source), "-o", str(obj)])
    _run_tool(compile_cmd, out_dir)

    # Whole-archive keeps the runtime startup and lets a strong sketch ISR replace a weak one.
    link_cmd = [
        str(gcc),
        ULP_MARCH,
        "-nostartfiles",
        "--specs=nano.specs",
        "--specs=nosys.specs",
        "-Wl,--gc-sections",
        "-Wl,--no-warn-rwx-segments",
        f"-Wl,-T,{script}",
        f"-Wl,-T,{peripherals}",
        "-o",
        str(elf),
        str(obj),
        "-Wl,--whole-archive",
        str(archive),
        "-Wl,--no-whole-archive",
    ]
    result = _run_tool(link_cmd, out_dir, check=False)
    if result.returncode != 0:
        log = result.stdout + result.stderr
        sys.stderr.write(log)
        if elf.is_file():
            elf.unlink()
        size = _linked_image_size(log, script)
        if size is not None and size > reserve:
            raise RuntimeError(f"ULP image is {size} bytes, larger than the {reserve} byte reserve")
        raise RuntimeError(f"ULP RISC-V link failed: {link_cmd[0]}")

    _run_tool([str(objcopy), "-O", "binary", str(elf), str(binary)], out_dir)
    size = binary.stat().st_size
    print(f"ulp riscv image {size} bytes")
    if size > reserve:
        raise RuntimeError(f"ULP image is {size} bytes, larger than the {reserve} byte reserve")
    _write_ulp_header(readelf, elf, binary, header, chip)


FSM_LD = """
#define ULP_BIN_MAGIC 0x00706c75
#define HEADER_SIZE 12
MEMORY
{
    ram(RW) : ORIGIN = 0, LENGTH = CONFIG_ULP_COPROC_RESERVE_MEM
}
SECTIONS
{
    .text : AT(HEADER_SIZE)
    {
        *(.text)
    } >ram
    .data :
    {
        . = ALIGN(4);
        *(.data)
    } >ram
    .bss :
    {
        . = ALIGN(4);
        *(.bss)
    } >ram
    .header : AT(0)
    {
        LONG(ULP_BIN_MAGIC)
        SHORT(LOADADDR(.text))
        SHORT(SIZEOF(.text))
        SHORT(SIZEOF(.data))
        SHORT(SIZEOF(.bss))
    }
}
"""


def _section_names(readelf: Path, elf: Path) -> dict:
    """Map a symbol-table section index to its name. The FSM assembler leaves sizes at 0."""
    listed = subprocess.run(
        [str(readelf), "-SW", str(elf)], text=True, capture_output=True, check=False
    )
    if listed.returncode != 0:
        sys.stderr.write(listed.stderr)
        raise RuntimeError("esp32ulp-elf-readelf failed")
    names = {}
    for line in listed.stdout.splitlines():
        match = re.match(r"\s*\[\s*(?P<index>\d+)\]\s+(?P<name>\S+)", line)
        if match:
            names[str(int(match.group("index")))] = match.group("name")
    return names


def _write_fsm_header(readelf: Path, elf: Path, binary: Path, header: Path, chip: str, mcu: str) -> None:
    sections = _section_names(readelf, elf)
    sym = subprocess.run(
        [str(readelf), "-sW", str(elf)], text=True, capture_output=True, check=False
    )
    if sym.returncode != 0:
        sys.stderr.write(sym.stderr)
        raise RuntimeError("esp32ulp-elf-readelf failed")
    macros = []
    for line in sym.stdout.splitlines():
        match = SYM_RE.match(line)
        if not match:
            continue
        addr = int(match.group("address"), 16) + RTC_SLOW_BASE
        size = int(match.group("size"))
        name = "ulp_" + match.group("name")
        section = sections.get(match.group("section"), "")
        # A .text label is an address. &ulp_entry - RTC_SLOW_MEM is the word offset ulp_run() takes.
        if section == ".text" or (size == 0 and section not in {".bss", ".data"}):
            macros.append(f"#define {name} (*(uint32_t *)0x{addr:08x})")
        elif size > 4:
            macros.append(f"#define {name} ((volatile uint32_t *)0x{addr:08x})")
        else:
            macros.append(f"#define {name} (*(volatile uint32_t *)0x{addr:08x})")
    data = binary.read_bytes()
    if len(data) < 12 or int.from_bytes(data[:4], "little") != 0x00706C75:
        raise RuntimeError("FSM image is missing the ULP binary header")
    if len(data) % 4 != 0:
        raise RuntimeError(f"FSM image length {len(data)} is not a multiple of 4")
    body = ", ".join(f"0x{byte:02x}" for byte in data)
    text = f"""#pragma once
#include <stddef.h>
#include <stdint.h>

/* Chip variant: {chip} */
/* FSM target: {mcu} */
/* Addresses the HP core uses for ULP FSM symbols. */
{chr(10).join(macros)}

#define ULP_FSM_IMAGE_DECLARE() static const uint8_t ulp_fsm_image[] __attribute__((used)) = {{ {body} }}; static const size_t ulp_fsm_image_len __attribute__((used)) = sizeof(ulp_fsm_image)
"""
    header.write_text(text, encoding="utf-8", newline="\n")


def _build_fsm_image(env, platform, libs_dir: Path, chip: str, memory_type: str, source: Path, out_dir: Path) -> None:
    mcu = _base_chip(chip)
    sdk_dir = _sdkconfig_dir(libs_dir, chip, memory_type)
    if sdk_dir is None:
        raise RuntimeError(f"sdkconfig.h was not found under {libs_dir / chip}")
    sdk_text = (sdk_dir / "sdkconfig.h").read_text(encoding="utf-8", errors="replace")
    reserve_text = _config_value(sdk_text, "CONFIG_ULP_COPROC_RESERVE_MEM")
    if reserve_text is None:
        raise RuntimeError("CONFIG_ULP_COPROC_RESERVE_MEM is not set in sdkconfig.h")
    reserve = int(reserve_text, 0)

    tools = {}
    for tool in ("esp32ulp-elf-as", "esp32ulp-elf-ld", "esp32ulp-elf-objcopy", "esp32ulp-elf-readelf"):
        found = _find_ulp_tool(env, platform, tool)
        if not found:
            raise RuntimeError(f"{tool} was not found (toolchain-esp32ulp)")
        tools[tool] = found

    cc = _find_cc(env, platform)
    if not cc:
        raise RuntimeError("chip C compiler ($CC) was not found for ULP FSM preprocessing")

    elf = out_dir / "ulp_fsm.elf"
    binary = out_dir / "ulp_fsm.bin"
    header = out_dir / "ulp_fsm_image.h"

    out_dir.mkdir(parents=True, exist_ok=True)
    includes = _include_dirs(libs_dir, chip, sdk_dir, source.parent)

    preprocessed = out_dir / "ulp_fsm_main.ulp.S"
    preprocess_cmd = [str(cc), "-D__ASSEMBLER__", "-E", "-P", "-xc", "-o", str(preprocessed)]
    preprocess_cmd.extend(f"-I{inc}" for inc in includes)
    preprocess_cmd.append(str(source))
    print(f"preprocess {source}", flush=True)
    _run_tool(preprocess_cmd, out_dir)

    obj = out_dir / "ulp_fsm_main.o"
    print(f"{tools['esp32ulp-elf-as'].name} --mcpu={mcu} {preprocessed.name}", flush=True)
    _run_tool([str(tools["esp32ulp-elf-as"]), f"--mcpu={mcu}", "-o", str(obj), str(preprocessed)], out_dir)

    script_in = out_dir / "ulp_fsm.ld.in"
    script = out_dir / "ulp_fsm.ld"
    script_in.write_text(FSM_LD, encoding="utf-8", newline="\n")
    _run_tool(
        [
            str(cc),
            "-E",
            "-P",
            "-xc",
            f"-DCONFIG_ULP_COPROC_RESERVE_MEM={reserve}",
            "-o",
            str(script),
            str(script_in),
        ],
        out_dir,
    )
    _run_tool(
        [
            str(tools["esp32ulp-elf-ld"]),
            "-A",
            f"elf32-{mcu}ulp",
            "-nostdlib",
            f"-Map={out_dir / 'ulp_fsm.map'}",
            "-T",
            str(script),
            "-o",
            str(elf),
            str(obj),
        ],
        out_dir,
    )
    _run_tool([str(tools["esp32ulp-elf-objcopy"]), "-O", "binary", str(elf), str(binary)], out_dir)
    size = binary.stat().st_size
    print(f"ulp fsm image {size} bytes")
    if size > reserve:
        raise RuntimeError(f"FSM image is {size} bytes, larger than the {reserve} byte reserve")
    _write_fsm_header(tools["esp32ulp-elf-readelf"], elf, binary, header, chip, mcu)


def _register_stub(env, header: str, inputs: list, reason: str | None = None) -> None:
    def _stub_action(target, source, env):
        _write_stub(Path(str(target[0])), reason)
        return 0

    env.Command(
        header,
        inputs,
        env.Action(_stub_action, "Generating LP-core stub $TARGET"),
    )


def configure_lp_core(env, chip_variant: str, framework_libs_dir: str | None) -> None:
    """Register SCons targets to build lp_core_image.h / ulp_fsm_image.h."""
    platform = env.PioPlatform()
    board_config = env.BoardConfig()
    memory_type = board_config.get("build.arduino.memory_type", "")
    this_file = str(Path(__file__).resolve())

    lp_out_dir = Path(env.subst("$BUILD_DIR")) / "lp_core"
    lp_header = str(lp_out_dir / "lp_core_image.h")
    env.AppendUnique(CPPPATH=[str(lp_out_dir)])

    libs_dir = Path(framework_libs_dir) if framework_libs_dir else None
    mcu = _base_chip(chip_variant)

    #
    # LP-core RISC-V image (arduino_ulp_lp_code.h)
    #

    lp_source = _find_lp_source(env)
    if lp_source is None:
        _register_stub(env, lp_header, [env.Value("no-lp-source")])
    elif libs_dir is None:
        raise RuntimeError("framework-arduinoespressif32-libs package directory was not found")
    else:
        lp_script = libs_dir / chip_variant / "ld" / "lp_core_riscv.ld"
        lp_archive = libs_dir / chip_variant / "lib" / "libulp_lp_core.a"
        if not lp_script.is_file() or not lp_archive.is_file():
            _register_stub(
                env,
                lp_header,
                [env.Value("no-lp-support")],
                "LP-core images are built only for chips with LP-core support "
                "(the framework libs provide no lp_core_riscv.ld / libulp_lp_core.a for this chip).",
            )
        else:
            inputs: list = [str(lp_source), this_file, env.Value(chip_variant)]
            for path in _local_header_inputs(lp_source.parent):
                if path.resolve() != lp_source:
                    inputs.append(str(path))

            sdk_dir = _sdkconfig_dir(libs_dir, chip_variant, memory_type)
            if sdk_dir is not None:
                inputs.append(str(sdk_dir / "sdkconfig.h"))
            for extra in (
                lp_script,
                lp_archive,
                libs_dir / chip_variant / "ld" / f"{mcu}.peripherals.ld",
            ):
                if extra.is_file():
                    inputs.append(str(extra))

            def _build_action(target, source, env):
                try:
                    _build_lp_image(env, platform, libs_dir, chip_variant, memory_type, lp_source, lp_out_dir)
                except RuntimeError as exc:
                    sys.stderr.write(f"Error: {exc}\n")
                    return 1
                return 0

            lp_cmd = env.Command(
                lp_header,
                inputs,
                env.Action(_build_action, "Building LP-core image $TARGET"),
            )
            env.Depends(join("$BUILD_DIR", "$PROGNAME$PROGSUFFIX"), lp_cmd)

    #
    # ULP RISC-V image for ESP32-S2/S3 (arduino_ulp_lp_code.h)
    #

    if mcu in ULP_CHIPS:
        ulp_header = str(lp_out_dir / "ulp_riscv_image.h")
        ulp_script = libs_dir / chip_variant / "ld" / "ulp_riscv.ld" if libs_dir else None
        ulp_archive = libs_dir / chip_variant / "lib" / "libulp_riscv.a" if libs_dir else None
        ulp_supported = bool(
            ulp_script and ulp_script.is_file() and ulp_archive and ulp_archive.is_file()
        )

        if lp_source is not None and ulp_supported:
            ulp_inputs: list = [str(lp_source), this_file, env.Value(chip_variant)]
            for path in _local_header_inputs(lp_source.parent):
                if path.resolve() != lp_source:
                    ulp_inputs.append(str(path))
            sdk_dir = _sdkconfig_dir(libs_dir, chip_variant, memory_type)
            if sdk_dir is not None:
                ulp_inputs.append(str(sdk_dir / "sdkconfig.h"))
            for extra in (
                ulp_script,
                ulp_archive,
                libs_dir / chip_variant / "ld" / f"ulp_{mcu}.peripherals.ld",
            ):
                if extra.is_file():
                    ulp_inputs.append(str(extra))

            def _ulp_action(target, source, env):
                try:
                    _build_ulp_riscv_image(env, platform, libs_dir, chip_variant, memory_type, lp_source, lp_out_dir)
                except RuntimeError as exc:
                    sys.stderr.write(f"Error: {exc}\n")
                    return 1
                return 0

            ulp_cmd = env.Command(
                ulp_header,
                ulp_inputs,
                env.Action(_ulp_action, "Building ULP RISC-V image $TARGET"),
            )
            env.Depends(join("$BUILD_DIR", "$PROGNAME$PROGSUFFIX"), ulp_cmd)
        else:
            def _ulp_stub_action(target, source, env):
                _write_ulp_stub(Path(str(target[0])), False)
                return 0

            env.Command(
                ulp_header,
                [env.Value("no-ulp-source")],
                env.Action(_ulp_stub_action, "Generating ULP RISC-V stub $TARGET"),
            )

    #
    # ULP FSM image (ulp_fsm_main.h) for Xtensa ULP chips
    #

    fsm_source = _find_lp_source(env, "ulp_fsm_main.h")
    if fsm_source is None or mcu not in FSM_CHIPS:
        return
    if libs_dir is None:
        raise RuntimeError("framework-arduinoespressif32-libs package directory was not found")

    fsm_header = str(lp_out_dir / "ulp_fsm_image.h")
    fsm_inputs: list = [str(fsm_source), this_file, env.Value(chip_variant)]
    for path in _local_header_inputs(fsm_source.parent):
        if path.resolve() != fsm_source:
            fsm_inputs.append(str(path))
    sdk_dir = _sdkconfig_dir(libs_dir, chip_variant, memory_type)
    if sdk_dir is not None:
        fsm_inputs.append(str(sdk_dir / "sdkconfig.h"))

    def _fsm_action(target, source, env):
        try:
            _build_fsm_image(env, platform, libs_dir, chip_variant, memory_type, fsm_source, lp_out_dir)
        except RuntimeError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
        return 0

    fsm_cmd = env.Command(
        fsm_header,
        fsm_inputs,
        env.Action(_fsm_action, "Building ULP FSM image $TARGET"),
    )
    env.Depends(join("$BUILD_DIR", "$PROGNAME$PROGSUFFIX"), fsm_cmd)
