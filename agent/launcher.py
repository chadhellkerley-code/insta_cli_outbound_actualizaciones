from __future__ import annotations

import argparse
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import uvicorn
try:
    from agent.version import VERSION
except ModuleNotFoundError:
    VERSION = "0.0.0-dev"


GITHUB_REPO = "chadhellkerley-code/insta_cli_outbound_actualizaciones"
GITHUB_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
DEFAULT_PANEL_URL = "https://insta-cli-outbound.vercel.app"
DEFAULT_BASE_DIR = Path(os.getenv("USERPROFILE") or Path.home()) / "InstaCliOutbound"
DEFAULT_PORT = 43125
DEFAULT_HOST = "127.0.0.1"
UPDATE_CHECK_TIMEOUT_SECONDS = 2.0
UPDATE_CHECK_CACHE_TTL_SECONDS = 6 * 60 * 60
CHROME_FOR_TESTING_API = (
    "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json"
)
CHROME_FOR_TESTING_PLATFORM = "win64"
CHROME_DOWNLOAD_TIMEOUT_SECONDS = 90.0
BROWSER_VERSION_TIMEOUT_SECONDS = 15.0
BROWSER_REQUIRED_FILES = ("chrome.exe", "chrome.dll", "resources.pak")
BROWSER_REQUIRED_DIRS = ("locales",)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def repo_root() -> Path:
    return ROOT_DIR


def resource_root() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return repo_root()


def resource_path(*parts: str) -> Path:
    return resource_root().joinpath(*parts)


def ensure_directories(base_dir: Path) -> None:
    for name in ("runtime", "browsers", "profiles", "cookies", "data", "logs", "cache", "shared", "dms", "agent"):
        (base_dir / name).mkdir(parents=True, exist_ok=True)


def parse_env_contents(contents: str) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    for line in contents.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed[key.strip()] = value.strip()
    return parsed


def dump_env_contents(values: Dict[str, str]) -> str:
    lines = [f"{key}={value}" for key, value in sorted(values.items()) if str(key).strip()]
    return "\n".join(lines).rstrip() + "\n"


def materialize_agent_env(base_dir: Path) -> Path:
    bundled_env_path = resource_path("agent", ".env")
    target_path = base_dir / "agent" / ".env"
    bundled_map = {}
    if bundled_env_path.exists():
        bundled_map = parse_env_contents(bundled_env_path.read_text(encoding="utf-8"))

    existing_map = {}
    if target_path.exists():
        existing_map = parse_env_contents(target_path.read_text(encoding="utf-8"))

    if not bundled_map and not existing_map:
        raise RuntimeError(
            "No se encontro agent/.env ni embebido ni en la instalacion local."
        )

    merged = dict(existing_map)
    merged.update(bundled_map)
    for key in ("WORKSPACE_OWNER_ID", "AGENT_INSTALL_KEY"):
        if existing_map.get(key):
            merged[key] = existing_map[key]

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(dump_env_contents(merged), encoding="utf-8")
    os.environ["INSTA_CLI_AGENT_ENV_FILE"] = str(target_path)
    for key, value in merged.items():
        os.environ[key] = value
    return target_path


def ensure_mkcert(base_dir: Path) -> Path:
    target_path = base_dir / "mkcert.exe"
    if target_path.exists() and target_path.stat().st_size > 0:
        return target_path

    bundled_mkcert = resource_path("vendor", "mkcert.exe")
    if not bundled_mkcert.exists():
        raise RuntimeError(
            "No se encontro mkcert.exe ni embebido ni en la instalacion local."
        )

    if not target_path.exists() or target_path.stat().st_size != bundled_mkcert.stat().st_size:
        shutil.copy2(bundled_mkcert, target_path)
    return target_path


def ensure_certificates(base_dir: Path, mkcert_path: Path) -> tuple[Path, Path]:
    cert_path = base_dir / "cert.pem"
    key_path = base_dir / "key.pem"
    if cert_path.exists() and key_path.exists():
        return cert_path, key_path

    print("Preparando certificados HTTPS locales...")
    subprocess.run([str(mkcert_path), "-install"], check=True)
    subprocess.run(
        [
            str(mkcert_path),
            "-cert-file",
            str(cert_path),
            "-key-file",
            str(key_path),
            DEFAULT_HOST,
            "localhost",
        ],
        check=True,
    )
    if not cert_path.exists() or not key_path.exists():
        raise RuntimeError("mkcert termino sin generar cert.pem y key.pem.")
    return cert_path, key_path


def _existing_file_path(value: str) -> Path | None:
    raw_value = str(value or "").strip()
    if not raw_value:
        return None

    candidate = Path(raw_value).expanduser()
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate

    if resolved.exists() and resolved.is_file():
        return resolved
    return None


def _read_windows_chrome_app_path() -> Path | None:
    if os.name != "nt":
        return None

    try:
        import winreg
    except ImportError:
        return None

    key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
    access_modes = (
        winreg.KEY_READ,
        getattr(winreg, "KEY_WOW64_32KEY", 0) | winreg.KEY_READ,
        getattr(winreg, "KEY_WOW64_64KEY", 0) | winreg.KEY_READ,
    )
    roots = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)

    for root in roots:
        for access in access_modes:
            try:
                with winreg.OpenKey(root, key_path, 0, access) as key:
                    value, _ = winreg.QueryValueEx(key, None)
            except OSError:
                continue

            resolved = _existing_file_path(value)
            if resolved is not None:
                return resolved

    return None


def resolve_system_google_chrome_path() -> Path | None:
    registry_path = _read_windows_chrome_app_path()
    if registry_path is not None:
        return registry_path

    candidates = [
        Path(os.getenv("LOCALAPPDATA") or "") / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.getenv("PROGRAMFILES") or "") / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.getenv("PROGRAMFILES(X86)") or "") / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for candidate in candidates:
        resolved = _existing_file_path(str(candidate))
        if resolved is not None:
            return resolved

    return None


def resolve_bundled_browser_path() -> Path | None:
    browser_root = resource_path("vendor", "ms-playwright")
    if not browser_root.exists():
        return None

    candidates = sorted(browser_root.rglob("chrome.exe"))
    for candidate in candidates:
        if "chrome-win" in str(candidate.parent).lower():
            return candidate
    return candidates[0] if candidates else None


def managed_browser_root(base_dir: Path) -> Path:
    return base_dir / "browsers" / "managed-chrome"


def managed_browser_state_path(base_dir: Path) -> Path:
    return base_dir / "agent" / "managed-browser.json"


def read_managed_browser_state(base_dir: Path) -> Dict[str, object]:
    state_path = managed_browser_state_path(base_dir)
    if not state_path.exists():
        return {}

    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def write_managed_browser_state(base_dir: Path, payload: Dict[str, object]) -> None:
    state_path = managed_browser_state_path(base_dir)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def clear_managed_browser_state(base_dir: Path) -> None:
    state_path = managed_browser_state_path(base_dir)
    if state_path.exists():
        state_path.unlink()


def find_managed_browser_executable(base_dir: Path) -> Path | None:
    state = read_managed_browser_state(base_dir)
    configured_path = _existing_file_path(str(state.get("executable_path") or ""))
    if configured_path is not None:
        return configured_path

    browser_root = managed_browser_root(base_dir)
    if not browser_root.exists():
        return None

    candidates = sorted(browser_root.rglob("chrome.exe"))
    for candidate in candidates:
        if "chrome-win" in str(candidate.parent).lower():
            return candidate
    return candidates[0] if candidates else None


def _inspect_browser_install(chrome_path: Path, *, require_portable_layout: bool) -> tuple[bool, str]:
    resolved = _existing_file_path(str(chrome_path))
    if resolved is None:
        return False, "chrome.exe no existe"

    if require_portable_layout:
        browser_dir = resolved.parent
        for filename in BROWSER_REQUIRED_FILES:
            if not (browser_dir / filename).exists():
                return False, f"falta {filename}"
        for directory_name in BROWSER_REQUIRED_DIRS:
            if not (browser_dir / directory_name).is_dir():
                return False, f"falta la carpeta {directory_name}"

    product_version = _read_windows_file_product_version(resolved)
    if product_version:
        return True, f"version {product_version}"

    try:
        completed = subprocess.run(
            [str(resolved), "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=BROWSER_VERSION_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as error:
        return False, f"chrome.exe no pudo validar version: {error}"

    version_output = (completed.stdout or completed.stderr or "").strip()
    if completed.returncode != 0 or not version_output:
        return False, "chrome.exe no respondio correctamente a --version"

    return True, version_output


def _download_to_path(url: str, destination: Path, *, user_agent: str, timeout_seconds: float) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("wb") as output:
            shutil.copyfileobj(response, output)


def _read_windows_file_product_version(binary_path: Path) -> str:
    if os.name != "nt":
        return ""

    escaped_path = str(binary_path).replace("'", "''")
    command = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        (
            f"$path = '{escaped_path}'; "
            "try { "
            "$version = (Get-Item -LiteralPath $path -ErrorAction Stop).VersionInfo.ProductVersion; "
            "if ($version) { Write-Output $version } else { exit 1 } "
            "} catch { exit 1 }"
        ),
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=BROWSER_VERSION_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return ""

    if completed.returncode != 0:
        return ""
    return str(completed.stdout or "").strip()


def _fetch_chrome_download_info() -> tuple[str, str]:
    request = urllib.request.Request(
        CHROME_FOR_TESTING_API,
        headers={"User-Agent": "InstaCliOutbound-Agent"},
    )
    with urllib.request.urlopen(request, timeout=CHROME_DOWNLOAD_TIMEOUT_SECONDS) as response:
        payload = json.loads(response.read().decode("utf-8"))

    channels = payload.get("channels") if isinstance(payload, dict) else {}
    stable = channels.get("Stable") if isinstance(channels, dict) else {}
    version = str((stable or {}).get("version") or "").strip()
    downloads = (stable or {}).get("downloads") if isinstance(stable, dict) else {}
    chrome_downloads = downloads.get("chrome") if isinstance(downloads, dict) else []
    if not version or not isinstance(chrome_downloads, list):
        raise RuntimeError("Chrome for Testing no devolvio una descarga estable valida.")

    for item in chrome_downloads:
        if not isinstance(item, dict):
            continue
        if str(item.get("platform") or "").strip().lower() != CHROME_FOR_TESTING_PLATFORM:
            continue
        url = str(item.get("url") or "").strip()
        if url:
            return version, url

    raise RuntimeError("Chrome for Testing no publico una descarga win64 utilizable.")


def _install_managed_browser_from_zip(base_dir: Path, archive_path: Path, *, version: str, source: str) -> Path:
    temp_dir = Path(tempfile.mkdtemp(prefix="insta-cli-browser-extract-"))
    try:
        with zipfile.ZipFile(archive_path) as zip_file:
            zip_file.extractall(temp_dir)

        extracted_root = temp_dir / "chrome-win64"
        extracted_executable = extracted_root / "chrome.exe"
        healthy, detail = _inspect_browser_install(extracted_executable, require_portable_layout=True)
        if not healthy:
            raise RuntimeError(f"El browser descargado quedo incompleto: {detail}")

        target_root = managed_browser_root(base_dir) / version
        if target_root.exists():
            shutil.rmtree(target_root)
        target_root.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(extracted_root), str(target_root))

        executable_path = target_root / "chrome.exe"
        healthy, detail = _inspect_browser_install(executable_path, require_portable_layout=True)
        if not healthy:
            raise RuntimeError(f"El browser instalado localmente no paso la validacion final: {detail}")

        write_managed_browser_state(
            base_dir,
            {
                "version": version,
                "source": source,
                "executable_path": str(executable_path),
                "validated_version_output": detail,
                "validated_at": time.time(),
                "managed_by_agent_version": VERSION,
            },
        )
        return executable_path
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _install_managed_browser_from_download(base_dir: Path) -> Path:
    version, download_url = _fetch_chrome_download_info()
    print(f"Descargando Google Chrome administrado ({version})...")
    temp_dir = Path(tempfile.mkdtemp(prefix="insta-cli-browser-download-"))
    try:
        archive_path = temp_dir / "chrome-win64.zip"
        _download_to_path(
            download_url,
            archive_path,
            user_agent="InstaCliOutbound-Agent",
            timeout_seconds=CHROME_DOWNLOAD_TIMEOUT_SECONDS,
        )
        return _install_managed_browser_from_zip(
            base_dir,
            archive_path,
            version=version,
            source="chrome_for_testing_download",
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _install_managed_browser_from_bundled_runtime(base_dir: Path, bundled_browser_path: Path) -> Path:
    bundled_root = bundled_browser_path.parent
    version_marker = bundled_root.parent.name or "bundled-runtime"
    temp_dir = Path(tempfile.mkdtemp(prefix="insta-cli-browser-bundled-"))
    try:
        extracted_root = temp_dir / "chrome-win64"
        shutil.copytree(bundled_root, extracted_root)
        archive_path = temp_dir / "bundled-browser.zip"
        with zipfile.ZipFile(archive_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zip_file:
            for path in extracted_root.rglob("*"):
                if path.is_file():
                    zip_file.write(path, arcname=str(path.relative_to(temp_dir)))
        return _install_managed_browser_from_zip(
            base_dir,
            archive_path,
            version=f"bundled-{version_marker}",
            source="bundled_playwright_fallback",
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _discard_broken_managed_browser(base_dir: Path, browser_path: Path | None) -> None:
    candidate = browser_path or find_managed_browser_executable(base_dir)
    if candidate is None:
        clear_managed_browser_state(base_dir)
        return

    browser_root = managed_browser_root(base_dir)
    for parent in [candidate.parent, *candidate.parents]:
        if parent == browser_root:
            break
        if parent.parent == browser_root:
            shutil.rmtree(parent, ignore_errors=True)
            break

    clear_managed_browser_state(base_dir)


def ensure_browser_runtime(base_dir: Path) -> Path:
    bundled_browser = resolve_bundled_browser_path()
    if bundled_browser is not None:
        os.environ.setdefault("INSTA_CLI_BUNDLED_BROWSER_EXECUTABLE_PATH", str(bundled_browser))

    explicit_browser = _existing_file_path(os.getenv("INSTA_CLI_BROWSER_EXECUTABLE_PATH") or "")
    if explicit_browser is not None:
        healthy, detail = _inspect_browser_install(explicit_browser, require_portable_layout=False)
        if healthy:
            os.environ["INSTA_CLI_BROWSER_EXECUTABLE_PATH"] = str(explicit_browser)
            print(f"Browser configurado manualmente listo: {explicit_browser} ({detail})")
            return explicit_browser
        print(
            "La ruta de browser configurada manualmente no paso la validacion. "
            f"Se seguira con la deteccion automatica. Detalle: {detail}"
        )

    system_browser = resolve_system_google_chrome_path()
    if system_browser is not None:
        healthy, detail = _inspect_browser_install(system_browser, require_portable_layout=False)
        if healthy:
            os.environ["INSTA_CLI_BROWSER_EXECUTABLE_PATH"] = str(system_browser)
            print(f"Google Chrome listo: {system_browser} ({detail})")
            return system_browser
        print(
            "Se detecto un Google Chrome del sistema, pero no paso la validacion. "
            f"Se intentara usar un runtime local administrado. Detalle: {detail}"
        )

    managed_browser = find_managed_browser_executable(base_dir)
    if managed_browser is not None:
        healthy, detail = _inspect_browser_install(managed_browser, require_portable_layout=True)
        if healthy:
            os.environ["INSTA_CLI_BROWSER_EXECUTABLE_PATH"] = str(managed_browser)
            print(f"Google Chrome local listo: {managed_browser} ({detail})")
            return managed_browser
        print(
            "El Google Chrome local administrado esta incompleto o dañado. "
            f"Se reinstalara automaticamente. Detalle: {detail}"
        )
        _discard_broken_managed_browser(base_dir, managed_browser)

    try:
        managed_browser = _install_managed_browser_from_download(base_dir)
        healthy, detail = _inspect_browser_install(managed_browser, require_portable_layout=True)
        if not healthy:
            raise RuntimeError(detail)
        os.environ["INSTA_CLI_BROWSER_EXECUTABLE_PATH"] = str(managed_browser)
        print(f"Google Chrome administrado instalado en {managed_browser} ({detail})")
        return managed_browser
    except Exception as download_error:
        print(
            "No se pudo descargar Google Chrome administrado. "
            f"Se intentara recuperar el runtime embebido. Detalle: {download_error}"
        )

    if bundled_browser is not None:
        managed_browser = _install_managed_browser_from_bundled_runtime(base_dir, bundled_browser)
        healthy, detail = _inspect_browser_install(managed_browser, require_portable_layout=True)
        if healthy:
            os.environ["INSTA_CLI_BROWSER_EXECUTABLE_PATH"] = str(managed_browser)
            print(f"Runtime local recuperado desde el browser embebido en {managed_browser} ({detail})")
            return managed_browser

    raise RuntimeError(
        "No se encontro un Google Chrome utilizable y tampoco se pudo preparar un runtime local administrado."
    )


def configure_runtime_environment(base_dir: Path) -> None:
    os.environ["INSTA_CLI_BASE"] = str(base_dir)
    os.environ.setdefault("PANEL_URL", DEFAULT_PANEL_URL)
    os.environ.setdefault("PANEL_ORIGIN", DEFAULT_PANEL_URL)
    os.environ.setdefault("LOCAL_AGENT_ALLOWED_ORIGINS", os.environ["PANEL_ORIGIN"])

    bundled_browser = resolve_bundled_browser_path()
    if bundled_browser is not None:
        os.environ.setdefault("INSTA_CLI_BUNDLED_BROWSER_EXECUTABLE_PATH", str(bundled_browser))


def parse_version(value: str) -> tuple[int, ...]:
    digits: list[int] = []
    for part in value.strip().lstrip("v").split("."):
        if part.isdigit():
            digits.append(int(part))
        else:
            break
    return tuple(digits)


def is_newer_version(latest: str, current: str) -> bool:
    latest_tuple = parse_version(latest)
    current_tuple = parse_version(current)
    if latest_tuple and current_tuple:
        return latest_tuple > current_tuple
    return latest.strip().lstrip("v") != current.strip().lstrip("v")


def pick_release_asset(payload: Dict[str, object], preferred_name: str) -> str:
    assets = payload.get("assets") or []
    if not isinstance(assets, list):
        return ""

    exact_match = ""
    fallback = ""
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        download_url = str(asset.get("browser_download_url") or "")
        if not download_url or not name.lower().endswith(".exe"):
            continue
        if name.lower() == preferred_name.lower():
            exact_match = download_url
            break
        if not fallback:
            fallback = download_url
    return exact_match or fallback


def update_cache_path(base_dir: Path) -> Path:
    return base_dir / "agent" / "update-check.json"


def read_update_cache(base_dir: Path) -> Dict[str, object]:
    cache_path = update_cache_path(base_dir)
    if not cache_path.exists():
        return {}

    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def write_update_cache(base_dir: Path, *, latest_version: str) -> None:
    cache_path = update_cache_path(base_dir)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {
                "latest_version": str(latest_version or "").strip().lstrip("v"),
                "last_checked_at": time.time(),
            }
        ),
        encoding="utf-8",
    )


def is_local_agent_already_running(port: int) -> bool:
    context = ssl._create_unverified_context()
    request = urllib.request.Request(
        f"https://{DEFAULT_HOST}:{port}/status",
        headers={"User-Agent": "InstaCliOutbound-Agent"},
    )
    try:
        with urllib.request.urlopen(request, timeout=1.5, context=context) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return False

    return response.status == 200 and str(payload.get("status") or "").lower() == "ok"


def check_and_update(current_exe: Path, base_dir: Path) -> bool:
    print(f"Version actual: v{VERSION}")
    print("Chequeando actualizaciones...")

    now = time.time()
    cached_state = read_update_cache(base_dir)
    last_checked_at = float(cached_state.get("last_checked_at") or 0)
    cached_latest = str(cached_state.get("latest_version") or "").strip().lstrip("v")
    if last_checked_at and now - last_checked_at < UPDATE_CHECK_CACHE_TTL_SECONDS:
        print("Chequeo reciente detectado. Se omite la verificacion remota para arrancar mas rapido.")
        return False

    try:
        request = urllib.request.Request(
            GITHUB_API,
            headers={"User-Agent": "InstaCliOutbound-Agent"},
        )
        with urllib.request.urlopen(request, timeout=UPDATE_CHECK_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as error:
        if cached_latest:
            print(
                "No se pudo verificar actualizaciones ahora. "
                f"Ultima version vista en cache: v{cached_latest}. Detalle: {error}"
            )
        else:
            print(f"No se pudo verificar actualizaciones. Continuando con esta version. Detalle: {error}")
        return False

    latest_tag = str(payload.get("tag_name") or "").strip().lstrip("v")
    if latest_tag:
        write_update_cache(base_dir, latest_version=latest_tag)
    if not latest_tag:
        print("GitHub no devolvio una version valida. Continuando con esta version.")
        return False

    if not is_newer_version(latest_tag, VERSION):
        print(f"Ya tenes la ultima version (v{VERSION}).")
        return False

    asset_url = pick_release_asset(payload, current_exe.name)
    if not asset_url:
        print("Hay una version nueva, pero el release no tiene un asset .exe descargable.")
        return False

    print(f"Nueva version disponible: v{latest_tag}. Descargando actualizacion...")
    temp_dir = Path(tempfile.mkdtemp(prefix="insta-cli-update-"))
    downloaded_exe = temp_dir / current_exe.name
    urllib.request.urlretrieve(asset_url, downloaded_exe)

    updater_script = temp_dir / "apply_update.bat"
    updater_script.write_text(
        "\n".join(
            [
                "@echo off",
                "timeout /t 2 /nobreak >nul",
                f'copy /y "{downloaded_exe}" "{current_exe}" >nul',
                f'start "" "{current_exe}"',
                'del "%~f0"',
                "",
            ]
        ),
        encoding="utf-8",
    )

    print("Aplicando actualizacion y reiniciando...")
    subprocess.Popen(
        ["cmd.exe", "/c", str(updater_script)],
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )
    return True


def start_agent(port: int, base_dir: Path, cert_path: Path, key_path: Path) -> int:
    os.chdir(base_dir)
    print()
    print(f"Agente activo en https://{DEFAULT_HOST}:{port}")
    print("Podes cerrar esta ventana para detener el agente.")
    try:
        uvicorn.run(
            "agent.main:app",
            host=DEFAULT_HOST,
            port=port,
            log_level="info",
            ssl_certfile=str(cert_path),
            ssl_keyfile=str(key_path),
        )
        return 0
    except KeyboardInterrupt:
        print("Agente detenido por el usuario.")
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Launch the standalone Insta CLI Outbound agent")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--base-dir", type=str, default=None)
    args = parser.parse_args()

    base_dir = (
        Path(args.base_dir).expanduser().resolve()
        if args.base_dir
        else DEFAULT_BASE_DIR.resolve()
    )

    current_exe = Path(sys.executable).resolve()
    if is_local_agent_already_running(args.port):
        print(f"El agente ya esta activo en https://{DEFAULT_HOST}:{args.port}.")
        print("Usa la instancia abierta o cerrala antes de iniciar otra.")
        sys.exit(0)

    if getattr(sys, "frozen", False) and current_exe.suffix.lower() == ".exe":
        if check_and_update(current_exe, base_dir):
            sys.exit(0)

    print("===============================")
    print("  Insta CLI Outbound - Agente")
    print("===============================")
    print(f"Directorio base: {base_dir}")

    ensure_directories(base_dir)
    materialize_agent_env(base_dir)
    configure_runtime_environment(base_dir)
    ensure_browser_runtime(base_dir)
    mkcert_path = ensure_mkcert(base_dir)
    cert_path, key_path = ensure_certificates(base_dir, mkcert_path)

    exit_code = start_agent(args.port, base_dir, cert_path, key_path)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
