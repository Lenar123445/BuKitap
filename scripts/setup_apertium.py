#!/usr/bin/env python3
"""Install the pinned local Apertium runtime without root or system changes.

Supported runtime: Ubuntu 24.04, Linux x86_64 (glibc >= 2.38, ICU 74).
Source and compatibility details: docs/apertium.md.
"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".runtime" / "apertium"
COMPAT_MARKER = "error while loading shared libraries"
PACKAGES = (
    (
        "lttoolbox_3.7.6-1build1_amd64.deb",
        "https://archive.ubuntu.com/ubuntu/pool/universe/l/lttoolbox/lttoolbox_3.7.6-1build1_amd64.deb",
        "70ab1dff0bcf8cd67bc99198a2fe650fba44185e1caeea93196da435c9230d1f",
    ),
    (
        "liblttoolbox3_3.7.6-1build1_amd64.deb",
        "https://archive.ubuntu.com/ubuntu/pool/universe/l/lttoolbox/liblttoolbox3_3.7.6-1build1_amd64.deb",
        "591c7a19116fa34c61624339ca73378a508827ce4dcb751747a001deeee0fe5d",
    ),
    (
        "apertium-tat.deb",
        "https://apertium.projectjj.com/apt/nightly/pool/main/a/apertium-tat/apertium-tat_0.1.0+g1451~18fe9e45-2~sid1_all.deb",
        "7ba8ac0dd43d60e3d0f1a2d4c2a0e3af43b130e66b01e3220d5d84ebc1fb2fab",
    ),
)
# Releases after Noble ship ICU 76 and libxml2.so.16, which the pinned build cannot load.
# Fetched into .runtime only when the system copies are too new; nothing system-wide changes.
COMPAT_PACKAGES = (
    (
        "libicu74_74.2-1ubuntu3.1_amd64.deb",
        "https://archive.ubuntu.com/ubuntu/pool/main/i/icu/libicu74_74.2-1ubuntu3.1_amd64.deb",
        "c9a70989678660eed9a1e904c74fa043da8bec8e2036856fc16e31ced79b04f8",
    ),
    (
        "libxml2_2.9.14+dfsg-1.3ubuntu3.8_amd64.deb",
        "https://archive.ubuntu.com/ubuntu/pool/main/libx/libxml2/libxml2_2.9.14+dfsg-1.3ubuntu3.8_amd64.deb",
        "bfd07c01d6e5ab3e327f3ca5819409b1914bbfb3f1a016d53e4dabd5f96143bb",
    ),
)


def digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def download(name: str, url: str, expected: str) -> Path:
    directory = RUNTIME / "packages"
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / name
    if destination.is_file() and digest(destination) == expected:
        print(f"Проверен кэш: {name}", flush=True)
        return destination
    print(f"Загрузка: {url}", flush=True)
    with tempfile.NamedTemporaryFile(dir=directory, suffix=".download", delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            with urllib.request.urlopen(url, timeout=45) as response:
                shutil.copyfileobj(response, temporary)
            temporary.flush()
            if digest(temporary_path) != expected:
                raise RuntimeError(f"SHA-256 не совпал для {name}; пакет не распакован.")
            temporary_path.replace(destination)
        finally:
            temporary_path.unlink(missing_ok=True)
    return destination


def unpack(packages: tuple, extractor: str) -> None:
    for name, url, checksum in packages:
        archive = download(name, url, checksum)
        subprocess.run([extractor, "-x", str(archive), str(RUNTIME)], check=True, timeout=45)


def check() -> None:
    executable = RUNTIME / "usr/bin/lt-proc"
    binary = RUNTIME / "usr/share/apertium/apertium-tat/tat.automorf.bin"
    if not executable.is_file() or not binary.is_file():
        raise RuntimeError("Локальный Apertium не установлен. Запустите скрипт без --check.")
    environment = os.environ.copy()
    library = str(RUNTIME / "usr/lib/x86_64-linux-gnu")
    environment["LD_LIBRARY_PATH"] = library + (":" + environment["LD_LIBRARY_PATH"] if environment.get("LD_LIBRARY_PATH") else "")
    result = subprocess.run(
        [str(executable), "-w", str(binary)], input="китапларыбызда матур\n",
        capture_output=True, text=True, encoding="utf-8", env=environment, timeout=15,
    )
    if result.returncode:
        raise RuntimeError(
            "Apertium не запустился. Сборка требует Linux x86_64 и glibc >= 2.38; ICU 74 и libxml2.so.2 "
            "скрипт доставляет сам в .runtime. Системные библиотеки не меняются.\n" + result.stderr.strip()
        )
    if "китап<n><pl><px1pl><loc>" not in result.stdout:
        raise RuntimeError("Проверка татарского анализатора не прошла: нет ожидаемого разбора.")
    print("Проверено: китапларыбызда → китап<n><pl><px1pl><loc>")
    print(f"Готово: {RUNTIME}")
    print("Приложение обнаруживает этот каталог автоматически; sudo и переменные окружения не нужны.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="проверить готовую установку без загрузки")
    args = parser.parse_args()
    try:
        if platform.system() != "Linux" or platform.machine() not in {"x86_64", "amd64"}:
            raise RuntimeError("Эта закреплённая сборка предназначена для Linux x86_64; см. docs/apertium.md.")
        if args.check:
            check()
            return 0
        extractor = shutil.which("dpkg-deb")
        if not extractor:
            raise RuntimeError("Для распаковки нужен dpkg-deb (входит в Ubuntu/Debian).")
        unpack(PACKAGES, extractor)
        try:
            check()
        except RuntimeError as exc:
            if COMPAT_MARKER not in str(exc):
                raise
            print("Системные библиотеки новее закреплённой сборки; ставим совместимые в .runtime.", flush=True)
            unpack(COMPAT_PACKAGES, extractor)
            check()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
