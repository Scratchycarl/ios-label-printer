"""Check GitHub Releases for a newer build and install it over the running app.

This module has no Qt dependency so it can be tested on its own. The flow is:

1. :func:`fetch_latest_release` asks the GitHub API for the latest release.
2. :func:`prepare_update` downloads ``ios-label-printer-windows.zip`` into a temp
   staging folder and extracts it.
3. :func:`launch_installer` writes a small PowerShell helper next to the staged
   files and starts it detached. The helper waits for this process to exit,
   swaps the new folder in place of the install folder (rolling back on any
   failure), deletes the staging folder and starts the new exe.

Only the frozen (PyInstaller) build can replace itself; from source the caller
should tell the user to ``git pull`` instead.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ios_label_printer import __version__

REPO = "Scratchycarl/ios-label-printer"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{REPO}/releases"
ASSET_NAME = "ios-label-printer-windows.zip"
EXE_NAME = "ios-label-printer.exe"
HELPER_NAME = "apply-update.ps1"
STAGING_PREFIX = "ios-label-printer-update-"
LOG_PATH = Path(tempfile.gettempdir()) / "ios-label-printer-update.log"
USER_AGENT = f"ios-label-printer/{__version__} (update check)"


class UpdateError(Exception):
    """A user-presentable problem while checking for or installing an update."""


# --------------------------------------------------------------------------- versions

_VERSION_RE = re.compile(r"^\s*[vV]?(\d+(?:\.\d+)*)(?:[-+.]?(.*))?$")


def parse_version(text: str) -> tuple[tuple[int, ...], bool]:
    """Parse ``v1.2.3`` / ``1.2`` / ``1.3.0-beta.1`` into ``((1, 2, 3), is_final)``.

    Missing parts are padded with zeros so ``1.2`` equals ``1.2.0``. Anything after
    the numbers (``-beta.1``, ``rc2``) marks a pre-release, which sorts before the
    final release with the same numbers.
    """
    match = _VERSION_RE.match(text or "")
    if not match:
        raise ValueError(f"Not a version: {text!r}")
    numbers = [int(part) for part in match.group(1).split(".")]
    while len(numbers) < 3:
        numbers.append(0)
    while len(numbers) > 3 and numbers[-1] == 0:
        numbers.pop()
    suffix = (match.group(2) or "").strip()
    return tuple(numbers), not suffix


def is_newer(candidate: str, current: str = __version__) -> bool:
    """True if ``candidate`` is a strictly newer version than ``current``.

    Unparseable versions are never considered newer.
    """
    try:
        cand_nums, cand_final = parse_version(candidate)
        cur_nums, cur_final = parse_version(current)
    except ValueError:
        return False
    return (cand_nums, cand_final) > (cur_nums, cur_final)


# --------------------------------------------------------------------------- release lookup


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    version: str
    name: str
    notes: str
    page_url: str
    asset_url: str | None
    asset_size: int | None

    @property
    def is_newer(self) -> bool:
        return is_newer(self.version)


def _request(url: str, accept: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"Accept": accept, "User-Agent": USER_AGENT})


def release_from_json(data: dict) -> ReleaseInfo:
    tag = str(data.get("tag_name") or "").strip()
    if not tag:
        raise UpdateError("The latest GitHub release has no tag.")
    asset_url = None
    asset_size = None
    for asset in data.get("assets") or []:
        if asset.get("name") == ASSET_NAME:
            asset_url = asset.get("browser_download_url")
            asset_size = asset.get("size")
            break
    return ReleaseInfo(
        tag=tag,
        version=tag.lstrip("vV"),
        name=str(data.get("name") or tag),
        notes=str(data.get("body") or "").strip(),
        page_url=str(data.get("html_url") or RELEASES_PAGE_URL),
        asset_url=asset_url,
        asset_size=int(asset_size) if asset_size else None,
    )


def fetch_latest_release(timeout: float = 10.0) -> ReleaseInfo | None:
    """Return the latest published release, or ``None`` if the repo has none."""
    try:
        with urllib.request.urlopen(
            _request(LATEST_RELEASE_URL, "application/vnd.github+json"), timeout=timeout
        ) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code in (403, 429):
            raise UpdateError("GitHub rate limit reached. Try again in a few minutes.") from exc
        raise UpdateError(f"GitHub returned HTTP {exc.code} while checking for updates.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise UpdateError(f"Could not reach GitHub: {reason}") from exc
    except ValueError as exc:
        raise UpdateError("GitHub sent an unreadable response.") from exc
    return release_from_json(data)


# --------------------------------------------------------------------------- install location


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def install_dir() -> Path:
    """Folder that holds the running ``ios-label-printer.exe`` (frozen build only)."""
    return Path(sys.executable).resolve().parent


def _can_write(folder: Path) -> bool:
    # One attempt with a unique name. tempfile.mkstemp is avoided on purpose: on
    # Windows it treats "access denied" as a name clash and retries ~10,000 times,
    # which stalls for minutes on a protected folder such as Program Files.
    probe = folder / f".update-probe-{os.getpid()}-{uuid.uuid4().hex}"
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except OSError:
        return False
    os.close(fd)
    try:
        os.unlink(probe)
    except OSError:
        pass
    return True


def check_install_writable(folder: Path) -> None:
    """Raise :class:`UpdateError` if the install folder cannot be replaced."""
    if not folder.is_dir():
        raise UpdateError(f"Install folder not found: {folder}")
    if not _can_write(folder):
        raise UpdateError(
            f"Permission denied writing to {folder}.\n\n"
            "Move the app folder somewhere you own (for example Documents or Desktop), "
            "or download the new zip from GitHub and replace the folder by hand."
        )


# --------------------------------------------------------------------------- download + extract


@dataclass(frozen=True)
class PreparedUpdate:
    release: ReleaseInfo
    staging_dir: Path
    new_app_dir: Path


ProgressCallback = Callable[[int, int], None]


class DownloadCancelled(UpdateError):
    pass


def download_file(
    url: str,
    dest: Path,
    expected_size: int | None = None,
    progress: ProgressCallback | None = None,
    cancelled: Callable[[], bool] | None = None,
    timeout: float = 30.0,
) -> None:
    try:
        with urllib.request.urlopen(_request(url, "application/octet-stream"), timeout=timeout) as response:
            total = int(response.headers.get("Content-Length") or expected_size or 0)
            received = 0
            with open(dest, "wb") as fh:
                while True:
                    if cancelled and cancelled():
                        raise DownloadCancelled("Download cancelled.")
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
                    received += len(chunk)
                    if progress:
                        progress(received, total)
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"Download failed: HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UpdateError(f"Download failed: {getattr(exc, 'reason', exc)}") from exc
    except OSError as exc:
        raise UpdateError(f"Download failed: {exc}") from exc
    if expected_size and received != expected_size:
        raise UpdateError(
            f"Download was incomplete ({received:,} of {expected_size:,} bytes). Try again."
        )


def extract_app(zip_path: Path, dest: Path, exe_name: str = EXE_NAME) -> Path:
    """Extract the release zip and return the folder that contains ``exe_name``."""
    if not zipfile.is_zipfile(zip_path):
        raise UpdateError("The downloaded file is not a valid zip.")
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for member in zf.infolist():
                target = (root / member.filename).resolve()
                if target != root and root not in target.parents:
                    raise UpdateError(f"Refusing unsafe path in update zip: {member.filename}")
            zf.extractall(root)
    except zipfile.BadZipFile as exc:
        raise UpdateError(f"The downloaded zip is damaged: {exc}") from exc
    # build.ps1 zips the folder contents, but accept a single wrapping folder too.
    if (root / exe_name).is_file():
        return root
    children = [p for p in root.iterdir() if p.is_dir()]
    if len(children) == 1 and (children[0] / exe_name).is_file():
        return children[0]
    raise UpdateError(f"The update zip does not contain {exe_name}.")


def prepare_update(
    release: ReleaseInfo,
    progress: ProgressCallback | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> PreparedUpdate:
    """Download and extract ``release`` into a fresh temp folder."""
    if not release.asset_url:
        raise UpdateError(
            f"Release {release.tag} has no {ASSET_NAME} attached. "
            f"Download it manually from {release.page_url}"
        )
    staging = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX))
    try:
        zip_path = staging / ASSET_NAME
        download_file(release.asset_url, zip_path, release.asset_size, progress, cancelled)
        app_dir = extract_app(zip_path, staging / "new")
        zip_path.unlink(missing_ok=True)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return PreparedUpdate(release=release, staging_dir=staging, new_app_dir=app_dir)


def discard(prepared: PreparedUpdate) -> None:
    shutil.rmtree(prepared.staging_dir, ignore_errors=True)


# --------------------------------------------------------------------------- helper script


def _ps_quote(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


_HELPER_TEMPLATE = r"""# Generated by iOS Label Printer to finish installing an update.
$ErrorActionPreference = 'Stop'
$AppPid   = __PID__
$Source   = __SOURCE__
$Target   = __TARGET__
$ExeName  = __EXE__
$Staging  = __STAGING__
$Log      = __LOG__
$Backup   = $Target.TrimEnd('\') + '.old-update'
$WaitSecs = __WAIT__

function Write-Log([string]$Message) {
    try { Add-Content -LiteralPath $Log -Value ('{0:yyyy-MM-dd HH:mm:ss} {1}' -f (Get-Date), $Message) } catch {}
}

function Start-App([string]$Dir) {
    $exe = Join-Path $Dir $ExeName
    if (Test-Path -LiteralPath $exe) {
        Write-Log "Starting $exe"
        Start-Process -FilePath $exe -WorkingDirectory $Dir
    }
}

function Invoke-Robocopy([string]$From, [string]$To, [string[]]$Extra) {
    $rcArgs = @($From, $To, '/E', '/R:3', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS', '/NP') + $Extra
    & robocopy.exe @rcArgs | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy $From -> $To failed with exit code $LASTEXITCODE" }
}

Write-Log "---- Updating $Target from $Source"
Write-Log "Waiting for process $AppPid to exit"
$deadline = (Get-Date).AddSeconds($WaitSecs)
while (Get-Process -Id $AppPid -ErrorAction SilentlyContinue) {
    if ((Get-Date) -gt $deadline) {
        Write-Log 'The app did not exit in time; update cancelled. Nothing was changed.'
        Remove-Item -LiteralPath $Staging -Recurse -Force -ErrorAction SilentlyContinue
        exit 1
    }
    Start-Sleep -Milliseconds 300
}
Start-Sleep -Milliseconds 700

# Preferred: rename the old folder aside, put the new one in its place, and
# rename back if anything goes wrong. Needs the parent folder to be writable and
# nothing holding the folder open, so retry a few times.
$swapped = $false
for ($i = 1; $i -le 10 -and -not $swapped; $i++) {
    try {
        if (Test-Path -LiteralPath $Backup) { Remove-Item -LiteralPath $Backup -Recurse -Force }
        Rename-Item -LiteralPath $Target -NewName (Split-Path -Leaf $Backup)
        $swapped = $true
    } catch {
        Write-Log "Rename attempt $i failed: $($_.Exception.Message)"
        Start-Sleep -Seconds 1
    }
}

if ($swapped) {
    try {
        Copy-Item -LiteralPath $Source -Destination $Target -Recurse
        if (-not (Test-Path -LiteralPath (Join-Path $Target $ExeName))) { throw "$ExeName missing after copy" }
        # Keep anything the user added to the folder, but not stale program files.
        Invoke-Robocopy $Backup $Target @('/XC', '/XN', '/XO', '/XD', (Join-Path $Backup '_internal'))
    } catch {
        Write-Log "Install failed, restoring the previous version: $($_.Exception.Message)"
        if (Test-Path -LiteralPath $Target) { Remove-Item -LiteralPath $Target -Recurse -Force -ErrorAction SilentlyContinue }
        Rename-Item -LiteralPath $Backup -NewName (Split-Path -Leaf $Target)
        Start-App $Target
        exit 1
    }
    try { Remove-Item -LiteralPath $Backup -Recurse -Force } catch { Write-Log "Could not delete ${Backup}: $($_.Exception.Message)" }
} else {
    # Fallback: copy over the existing folder, keeping a backup copy to restore.
    Write-Log 'Could not rename the install folder; copying files in place instead'
    $BackupCopy = Join-Path $Staging 'backup'
    try {
        Invoke-Robocopy $Target $BackupCopy @()
    } catch {
        Write-Log "Could not back up the current version; update cancelled: $($_.Exception.Message)"
        Start-App $Target
        exit 1
    }
    try {
        Invoke-Robocopy $Source $Target @()
    } catch {
        Write-Log "Install failed, restoring the previous version: $($_.Exception.Message)"
        try { Invoke-Robocopy $BackupCopy $Target @() } catch { Write-Log "Restore failed: $($_.Exception.Message)" }
        Start-App $Target
        exit 1
    }
}

Write-Log 'Update installed'
Start-App $Target
Remove-Item -LiteralPath $Staging -Recurse -Force -ErrorAction SilentlyContinue
exit 0
"""


def build_helper_script(
    pid: int,
    source_dir: Path,
    target_dir: Path,
    staging_dir: Path,
    exe_name: str = EXE_NAME,
    log_path: Path = LOG_PATH,
    wait_seconds: int = 120,
) -> str:
    """Return the PowerShell script that swaps ``source_dir`` into ``target_dir``."""
    replacements = {
        "__PID__": str(int(pid)),
        "__SOURCE__": _ps_quote(source_dir),
        "__TARGET__": _ps_quote(target_dir),
        "__EXE__": _ps_quote(exe_name),
        "__STAGING__": _ps_quote(staging_dir),
        "__LOG__": _ps_quote(log_path),
        "__WAIT__": str(int(wait_seconds)),
    }
    script = _HELPER_TEMPLATE
    for key, value in replacements.items():
        script = script.replace(key, value)
    return script


def write_helper_script(path: Path, script: str) -> None:
    # A BOM makes Windows PowerShell 5.1 read non-ASCII paths correctly.
    path.write_text(script, encoding="utf-8-sig", newline="\r\n")


def _powershell_exe() -> str:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(candidate) if candidate.is_file() else "powershell.exe"


def _child_environment() -> dict[str, str]:
    """Environment for the helper (and the relaunched exe) without PyInstaller state."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI") and k != "_MEIPASS2"}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def start_helper(
    script_path: Path, env: dict[str, str] | None = None, wait: bool = False
) -> subprocess.Popen:
    """Start the helper script hidden and detached from this process."""
    if sys.platform == "win32":
        try:  # undo PyInstaller's SetDllDirectory so it is not inherited
            import ctypes

            ctypes.windll.kernel32.SetDllDirectoryW(None)
        except Exception:
            pass
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        [
            _powershell_exe(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(script_path),
        ],
        cwd=tempfile.gettempdir(),
        env=env if env is not None else _child_environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )
    if wait:
        proc.wait()
    return proc


def launch_installer(prepared: PreparedUpdate, target_dir: Path | None = None) -> Path:
    """Write and start the helper that installs ``prepared`` after this app exits.

    The caller must quit the app promptly afterwards. Returns the helper path.
    """
    if not is_frozen() and target_dir is None:
        raise UpdateError("Self-update only works in the packaged Windows build.")
    target = target_dir or install_dir()
    check_install_writable(target)
    script = build_helper_script(os.getpid(), prepared.new_app_dir, target, prepared.staging_dir)
    helper = prepared.staging_dir / HELPER_NAME
    write_helper_script(helper, script)
    try:
        start_helper(helper)
    except OSError as exc:
        raise UpdateError(f"Could not start the update helper: {exc}") from exc
    return helper
