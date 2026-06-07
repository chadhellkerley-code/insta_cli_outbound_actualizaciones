from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[1]
BUILD_ROOT = ROOT_DIR / "build" / "standalone"
DIST_DIR = BUILD_ROOT / "dist"
WORK_DIR = BUILD_ROOT / "work"
SPEC_DIR = BUILD_ROOT / "spec"
STAGE_DIR = BUILD_ROOT / "stage"
CACHE_DIR = BUILD_ROOT / "cache"
OUTPUT_NAME = "InstaCliOutboundAgent"
MKCERT_URL = "https://github.com/FiloSottile/mkcert/releases/download/v1.4.4/mkcert-v1.4.4-windows-amd64.exe"
RELEASES_API = "https://api.github.com/repos/chadhellkerley-code/insta_cli_outbound_actualizaciones/releases/latest"
ROOT_REQUIREMENTS = ROOT_DIR / "requirements.txt"
BUILD_IMPORT_CHECK = (
    "import fastapi, uvicorn, playwright, aiosqlite, pydantic, dotenv, psutil, tzdata, PyInstaller"
)


def _print(message: str) -> None:
    print(f"[build] {message}")


def run_command(command: list[str], *, cwd: Path | None = None, description: str) -> None:
    _print(description)
    subprocess.run(command, cwd=cwd or ROOT_DIR, check=True)


def fetch_latest_release_version() -> str:
    request = urllib.request.Request(
        RELEASES_API,
        headers={"User-Agent": "InstaCliOutbound-Build"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return str(payload.get("tag_name") or "").strip().lstrip("v")


def bump_patch(version: str) -> str:
    raw = version.strip().lstrip("v")
    parts = [part for part in raw.split(".") if part]
    digits: list[int] = []
    for part in parts:
        if not part.isdigit():
            return "1.0.0"
        digits.append(int(part))
    while len(digits) < 3:
        digits.append(0)
    digits = digits[:3]
    digits[2] += 1
    return ".".join(str(value) for value in digits)


def resolve_build_version(explicit_version: str | None) -> str:
    if explicit_version:
        return explicit_version.strip().lstrip("v")

    try:
        latest = fetch_latest_release_version()
    except Exception as error:  # pragma: no cover - network dependent
        _print(f"No se pudo leer latest release. Uso version por defecto 1.0.0. Detalle: {error}")
        return "1.0.0"

    if not latest:
        return "1.0.0"
    return bump_patch(latest)


def ensure_build_dependencies(python_executable: str) -> None:
    if not ROOT_REQUIREMENTS.exists():
        raise RuntimeError(f"Falta {ROOT_REQUIREMENTS}.")

    run_command(
        [python_executable, "-m", "ensurepip", "--upgrade"],
        description="Asegurando pip en el Python del build...",
    )
    run_command(
        [python_executable, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "pip"],
        description="Actualizando pip...",
    )
    run_command(
        [python_executable, "-m", "pip", "install", "--disable-pip-version-check", "-r", str(ROOT_REQUIREMENTS)],
        description=f"Instalando dependencias desde {ROOT_REQUIREMENTS.name}...",
    )
    run_command(
        [python_executable, "-c", BUILD_IMPORT_CHECK],
        description="Validando imports necesarios para el build...",
    )


def ensure_mkcert() -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    mkcert_path = CACHE_DIR / "mkcert.exe"
    if mkcert_path.exists() and mkcert_path.stat().st_size > 0:
        return mkcert_path

    _print("Descargando mkcert para incluirlo en el ejecutable...")
    urllib.request.urlretrieve(MKCERT_URL, mkcert_path)
    return mkcert_path


def resolve_browser_bundle_dir() -> Path:
    if importlib.util.find_spec("playwright") is None:
        raise RuntimeError("Playwright no esta instalado en el Python del build.")

    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        executable_path = Path(playwright.chromium.executable_path)

    if not executable_path.exists():
        raise RuntimeError(
            "No se encontro Chromium de Playwright. Ejecuta `python -m playwright install chromium`."
        )

    browser_bundle_dir = executable_path.parents[1]
    if not browser_bundle_dir.exists():
        raise RuntimeError(f"No se encontro la carpeta del browser en {browser_bundle_dir}.")
    return browser_bundle_dir


def ensure_browser_bundle(python_executable: str) -> Path:
    try:
        return resolve_browser_bundle_dir()
    except Exception as error:
        _print(
            "Chromium de Playwright no estaba listo para embebido. "
            f"Se intentara instalar automaticamente. Detalle: {error}"
        )

    run_command(
        [python_executable, "-m", "playwright", "install", "chromium"],
        description="Instalando Chromium de Playwright para el build...",
    )
    return resolve_browser_bundle_dir()


def ensure_agent_env() -> Path:
    env_path = ROOT_DIR / "agent" / ".env"
    if not env_path.exists():
        raise RuntimeError("Falta agent/.env. El build standalone necesita ese archivo para funcionar.")
    return env_path


def validate_shared_startup(python_executable: str) -> None:
    start_bat = ROOT_DIR / "start.bat"
    if not start_bat.exists():
        raise RuntimeError("Falta start.bat. El build necesita validar el arranque local y standalone.")

    start_contents = start_bat.read_text(encoding="utf-8", errors="ignore")
    if "-m agent.launcher" not in start_contents:
        raise RuntimeError(
            "start.bat no usa agent.launcher. Mantene start.bat y el .exe alineados antes de generar el build."
        )

    command = [
        python_executable,
        "-m",
        "py_compile",
        str(ROOT_DIR / "agent" / "main.py"),
        str(ROOT_DIR / "agent" / "launcher.py"),
    ]
    run_command(command, description="Validando compilacion de agent.main y agent.launcher...")


def prepare_stage(version: str) -> Path:
    if STAGE_DIR.exists():
        shutil.rmtree(STAGE_DIR)
    STAGE_DIR.mkdir(parents=True, exist_ok=True)
    version_file = STAGE_DIR / "version.txt"
    version_file.write_text(version.strip().lstrip("v") + "\n", encoding="utf-8")
    return version_file


def prepare_output_dirs() -> tuple[Path, Path, Path]:
    target_dirs = (DIST_DIR, WORK_DIR, SPEC_DIR)
    try:
        for path in target_dirs:
            if path.exists():
                shutil.rmtree(path)
            path.mkdir(parents=True, exist_ok=True)
        return target_dirs
    except PermissionError as error:
        suffix = time.strftime("%Y%m%d-%H%M%S")
        fallback_dirs = (
            BUILD_ROOT / f"dist-{suffix}",
            BUILD_ROOT / f"work-{suffix}",
            BUILD_ROOT / f"spec-{suffix}",
        )
        _print(
            "No se pudieron limpiar las carpetas de salida por archivos en uso. "
            f"Se usaran rutas alternativas para este build. Detalle: {error}"
        )
        for path in fallback_dirs:
            path.mkdir(parents=True, exist_ok=True)
        return fallback_dirs


def run_pyinstaller(
    *,
    python_executable: str,
    version_file: Path,
    agent_env: Path,
    mkcert_path: Path,
    browser_bundle_dir: Path,
) -> Path:
    dist_dir, work_dir, spec_dir = prepare_output_dirs()

    add_data_sep = os.pathsep
    browser_dest = f"vendor/ms-playwright/{browser_bundle_dir.name}"
    command = [
        python_executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--console",
        "--name",
        OUTPUT_NAME,
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(spec_dir),
        "--paths",
        str(ROOT_DIR),
        "--collect-submodules",
        "agent",
        "--collect-submodules",
        "worker",
        "--collect-all",
        "playwright",
        "--collect-all",
        "aiosqlite",
        "--collect-all",
        "fastapi",
        "--collect-all",
        "starlette",
        "--collect-all",
        "uvicorn",
        "--collect-all",
        "dotenv",
        "--collect-all",
        "pydantic",
        "--collect-all",
        "psutil",
        "--collect-all",
        "tzdata",
        "--hidden-import",
        "sqlite3",
        "--add-data",
        f"{agent_env}{add_data_sep}agent",
        "--add-data",
        f"{version_file}{add_data_sep}build_meta",
        "--add-data",
        f"{mkcert_path}{add_data_sep}vendor",
        "--add-data",
        f"{browser_bundle_dir}{add_data_sep}{browser_dest}",
        str(ROOT_DIR / "agent" / "launcher.py"),
    ]

    _print("Ejecutando PyInstaller...")
    subprocess.run(command, cwd=ROOT_DIR, check=True)
    exe_path = dist_dir / f"{OUTPUT_NAME}.exe"
    if not exe_path.exists():
        raise RuntimeError(f"PyInstaller termino sin generar {exe_path}.")
    return exe_path


def copy_to_desktop(exe_path: Path) -> Path:
    desktop_dir = Path.home() / "Desktop"
    desktop_dir.mkdir(parents=True, exist_ok=True)
    destination = desktop_dir / exe_path.name
    shutil.copy2(exe_path, destination)
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description="Genera el ejecutable standalone del agente.")
    parser.add_argument(
        "--version",
        default=None,
        help="Version del build/release. Si se omite, se toma latest release + 1 patch.",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python a usar para PyInstaller.",
    )
    args = parser.parse_args()

    version = resolve_build_version(args.version)
    _print(f"Version del build: {version}")

    ensure_build_dependencies(args.python)
    agent_env = ensure_agent_env()
    validate_shared_startup(args.python)
    mkcert_path = ensure_mkcert()
    browser_bundle_dir = ensure_browser_bundle(args.python)
    version_file = prepare_stage(version)

    _print(f"Incluyendo env: {agent_env}")
    _print("Arranque validado: start.bat y el .exe usan agent.launcher")
    _print(f"Incluyendo mkcert: {mkcert_path}")
    _print(f"Incluyendo browser: {browser_bundle_dir}")

    exe_path = run_pyinstaller(
        python_executable=args.python,
        version_file=version_file,
        agent_env=agent_env,
        mkcert_path=mkcert_path,
        browser_bundle_dir=browser_bundle_dir,
    )
    desktop_path = copy_to_desktop(exe_path)

    _print(f"Build terminado: {exe_path}")
    _print(f"Copiado al escritorio: {desktop_path}")
    _print("Subi ese .exe como asset del release nuevo para que la autoactualizacion lo detecte.")


if __name__ == "__main__":
    main()
