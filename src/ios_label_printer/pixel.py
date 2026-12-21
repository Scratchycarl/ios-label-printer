"""Google Pixel identity reads that work at the setup / FRP screen.

Read paths, in order:

1. Bootloader (fastboot) over USB. Hold Power + Volume Down to reach it; this
   works even when the phone is FRP-locked. Only ``getvar`` queries are sent.
2. ``adb`` if the phone already has USB debugging authorized (unlocked phones).
3. Windows Plug and Play: a Pixel sitting at the setup screen still enumerates
   on USB, and its instance ID carries the serial number.

Identification only. Do not add flash, erase, oem, unlock, reboot, or format commands.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import time
from typing import Any

from ios_label_printer.device import DeviceReadError
from ios_label_printer.models import DeviceInfo, marketing_storage_gb

GOOGLE_VID = 0x18D1
_FASTBOOT_CLASS = (0xFF, 0x42, 0x03)

# getvar queries sent one by one after "getvar:all" (some bootloaders do not list everything).
_GETVARS = (
    "product",
    "serialno",
    "hw-revision",
    "variant",
    "version-bootloader",
    "version-baseband",
    "secure",
    "unlocked",
    "partition-size:userdata",
    # Only fastbootd (Recovery -> Enter fastboot) answers these; the bootloader does not know the OS.
    "version-os",
    "is-userspace",
)

PIXEL_CODENAMES = {
    "sailfish": "Pixel",
    "marlin": "Pixel XL",
    "walleye": "Pixel 2",
    "taimen": "Pixel 2 XL",
    "blueline": "Pixel 3",
    "crosshatch": "Pixel 3 XL",
    "sargo": "Pixel 3a",
    "bonito": "Pixel 3a XL",
    "flame": "Pixel 4",
    "coral": "Pixel 4 XL",
    "sunfish": "Pixel 4a",
    "bramble": "Pixel 4a (5G)",
    "redfin": "Pixel 5",
    "barbet": "Pixel 5a",
    "oriole": "Pixel 6",
    "raven": "Pixel 6 Pro",
    "bluejay": "Pixel 6a",
    "panther": "Pixel 7",
    "cheetah": "Pixel 7 Pro",
    "lynx": "Pixel 7a",
    "tangorpro": "Pixel Tablet",
    "felix": "Pixel Fold",
    "shiba": "Pixel 8",
    "husky": "Pixel 8 Pro",
    "akita": "Pixel 8a",
    "tokay": "Pixel 9",
    "caiman": "Pixel 9 Pro",
    "komodo": "Pixel 9 Pro XL",
    "comet": "Pixel 9 Pro Fold",
    "tegu": "Pixel 9a",
    "frankel": "Pixel 10",
    "blazer": "Pixel 10 Pro",
    "mustang": "Pixel 10 Pro XL",
    "rango": "Pixel 10 Pro Fold",
}


def model_from_codename(codename: str) -> str:
    key = (codename or "").strip().lower()
    return PIXEL_CODENAMES.get(key, "")


# ---------------------------------------------------------------- parsing


_GETVAR_LINE = re.compile(r"^\(bootloader\)\s*(?P<key>[^:]+(?::[^:]+)?)\s*:\s*(?P<value>.*)$")


def parse_getvar_all(text: str) -> dict[str, str]:
    """Parse ``fastboot getvar all`` output (CLI form or raw INFO lines)."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if line.upper().startswith("INFO"):
            line = "(bootloader) " + line[4:]
        match = _GETVAR_LINE.match(line)
        if match:
            values.setdefault(match.group("key").strip().lower(), match.group("value").strip())
            continue
        # "fastboot getvar product" prints "product: panther" on stderr.
        if ":" in line and not line.lower().startswith(("finished", "total time", "okay", "fail")):
            key, _, value = line.rpartition(":")
            key = key.strip().lower()
            if key and " " not in key and value.strip():
                values.setdefault(key, value.strip())
    return values


def _parse_size(value: str) -> int | None:
    text = (value or "").strip().lower()
    if not text:
        return None
    try:
        return int(text, 16) if text.startswith("0x") else int(text)
    except ValueError:
        return None


def storage_gb_from_getvars(values: dict[str, str]) -> int | None:
    for key, value in values.items():
        if any(token in key for token in ("ufs", "emmc", "storage")):
            match = re.search(r"(\d+)\s*GB", value, re.I)
            if match:
                return marketing_storage_gb(int(match.group(1)) * 1000**3)
    size = _parse_size(values.get("partition-size:userdata", ""))
    if size:
        return marketing_storage_gb(size)
    return None


def _clean(value: Any) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in {"", "unknown", "n/a", "null"} else text


def device_info_from_fastboot(values: dict[str, str], source: str = "pixel-fastboot") -> DeviceInfo:
    codename = _clean(values.get("product"))
    model = model_from_codename(codename) or codename or "Google Pixel"
    return DeviceInfo(
        platform="pixel",
        model=model,
        product_type=codename,
        storage_gb=storage_gb_from_getvars(values),
        ios_version=_clean(values.get("version-os")),
        serial=_clean(values.get("serialno")),
        model_number=_clean(values.get("hw-revision")),
        regulatory=_clean(values.get("variant")),
        source=source,
    )


def _fastboot_source(values: dict[str, str], via: str) -> str:
    if values.get("is-userspace", "").lower() == "yes":
        return f"Pixel fastbootd ({via})"
    return f"Pixel bootloader ({via})"


# ---------------------------------------------------------------- fastboot over libusb


def _find_fastboot_endpoints(dev):
    import usb.util

    for config in dev:
        for interface in config:
            klass = (interface.bInterfaceClass, interface.bInterfaceSubClass, interface.bInterfaceProtocol)
            if klass != _FASTBOOT_CLASS:
                continue
            ep_out = usb.util.find_descriptor(
                interface,
                custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT,
            )
            ep_in = usb.util.find_descriptor(
                interface,
                custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN,
            )
            if ep_out is not None and ep_in is not None:
                return config, interface, ep_out, ep_in
    return None


def _fastboot_command(ep_out, ep_in, command: str, timeout_ms: int = 3000) -> tuple[str, str, list[str]]:
    """Send one command, return (status, payload, info_lines)."""
    ep_out.write(command.encode("ascii"), timeout=timeout_ms)
    info: list[str] = []
    deadline = time.monotonic() + max(timeout_ms / 1000.0, 1.0) * 3
    while time.monotonic() < deadline:
        data = bytes(ep_in.read(512, timeout=timeout_ms))
        text = data.decode("latin-1", errors="replace")
        status, payload = text[:4], text[4:].rstrip("\x00")
        if status == "INFO":
            info.append(payload)
            continue
        return status, payload, info
    return "FAIL", "timeout", info


def _drain_fastboot(ep_in, budget_s: float = 10.0) -> None:
    """Read out a reply left over from an earlier, interrupted command.

    A fastboot device will not accept a new command while it is still sending
    INFO lines for the previous one, so every later write would time out.
    """
    import usb.core

    deadline = time.monotonic() + budget_s
    while time.monotonic() < deadline:
        try:
            data = bytes(ep_in.read(512, timeout=250))
        except usb.core.USBTimeoutError:
            return
        if not data.startswith(b"INFO"):
            return


def _query_fastboot_usb(dev) -> dict[str, str]:
    import usb.util

    found = _find_fastboot_endpoints(dev)
    if found is None:
        raise DeviceReadError("Google USB device has no fastboot interface")
    _config, interface, ep_out, ep_in = found
    try:
        usb.util.claim_interface(dev, interface.bInterfaceNumber)
        _drain_fastboot(ep_in)
        values: dict[str, str] = {}
        # Individual getvars only: "getvar:all" in fastbootd is a long stream and,
        # if cut short, leaves the phone ignoring commands until it is drained.
        for name in _GETVARS:
            try:
                status, payload, _info = _fastboot_command(ep_out, ep_in, f"getvar:{name}", timeout_ms=2000)
            except Exception:
                if name == "product":
                    raise DeviceReadError("Pixel fastboot did not answer getvar:product")
                _drain_fastboot(ep_in, budget_s=2.0)
                continue
            if status == "OKAY" and payload.strip():
                values[name] = payload.strip()
        return values
    finally:
        try:
            usb.util.release_interface(dev, interface.bInterfaceNumber)
        except Exception:
            pass
        try:
            usb.util.dispose_resources(dev)
        except Exception:
            pass


def _read_fastboot_libusb(errors: list[str]) -> DeviceInfo | None:
    try:
        import usb.core
    except ImportError:
        errors.append("pyusb is not installed")
        return None
    from ios_label_printer.samsung_usb import _usb_backend

    kwargs: dict[str, Any] = {"find_all": True, "idVendor": GOOGLE_VID}
    backend = _usb_backend()
    if backend is not None:
        kwargs["backend"] = backend
    try:
        devices = list(usb.core.find(**kwargs) or [])
    except Exception as exc:
        errors.append(f"libusb: {exc}")
        return None
    for dev in devices:
        try:
            if _find_fastboot_endpoints(dev) is None:
                continue
            values = _query_fastboot_usb(dev)
        except DeviceReadError as exc:
            errors.append(str(exc))
            continue
        except Exception as exc:
            errors.append(f"fastboot USB: {exc}")
            continue
        if values.get("product") or values.get("serialno"):
            return device_info_from_fastboot(values, _fastboot_source(values, "fastboot"))
    return None


# ---------------------------------------------------------------- CLI tools


def _no_window() -> int:
    return subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0


def _run(command: list[str], timeout: float = 10) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        creationflags=_no_window(),
    )


def _read_fastboot_cli(errors: list[str]) -> DeviceInfo | None:
    fastboot = shutil.which("fastboot")
    if not fastboot:
        return None
    try:
        listed = _run([fastboot, "devices"], timeout=6).stdout
    except Exception as exc:
        errors.append(f"fastboot devices: {exc}")
        return None
    if "fastboot" not in listed:
        return None
    values: dict[str, str] = {}
    for name in _GETVARS:
        try:
            single = _run([fastboot, "getvar", name], timeout=5)
        except Exception as exc:
            if name == "product":
                errors.append(f"fastboot getvar product: {exc}")
                return None
            continue
        # fastboot writes getvar output to stderr.
        parsed = parse_getvar_all(single.stderr or "")
        if name == "product" and not parsed.get("product"):
            errors.append("fastboot.exe: " + (single.stderr or "no answer").strip().splitlines()[0])
            return None
        values.update({k: v for k, v in parsed.items() if k not in values})
    if values.get("product") or values.get("serialno"):
        return device_info_from_fastboot(values, _fastboot_source(values, "fastboot.exe"))
    return None


# IPhoneSubInfo transactions that return the IMEI, varying by Android release. Read-only.
_IMEI_SERVICE_CALLS = (
    ["service", "call", "iphonesubinfo", "1", "s16", "com.android.shell"],
    ["service", "call", "iphonesubinfo", "4", "i32", "0", "s16", "com.android.shell"],
    ["service", "call", "iphonesubinfo", "5", "i32", "1", "s16", "com.android.shell"],
    ["service", "call", "iphonesubinfo", "3", "i32", "1", "s16", "com.android.shell"],
)


def luhn_ok(number: str) -> bool:
    if not number.isdigit() or len(number) != 15:
        return False
    total = 0
    for index, char in enumerate(reversed(number)):
        digit = int(char)
        if index % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def parse_service_call_string(text: str) -> str:
    """Decode the UTF-16 string from ``service call`` Parcel hex dump output."""
    chars = "".join(re.findall(r"'([^']*)'", text))
    return re.sub(r"[^0-9A-Za-z]", "", chars)


def parse_adb_imei(text: str) -> str:
    digits = re.sub(r"\D", "", parse_service_call_string(text))
    return digits if luhn_ok(digits) else ""


def parse_has_google_account(dumpsys_account: str) -> bool | None:
    if "Accounts:" not in dumpsys_account and "account" not in dumpsys_account.lower():
        return None
    return bool(re.search(r"type=com\.google[},\s]", dumpsys_account))


def parse_df_data_kb(text: str) -> int | None:
    for line in text.splitlines()[1:]:
        cols = line.split()
        if len(cols) > 1 and cols[1].isdigit():
            return int(cols[1])
    return None


def device_info_from_adb_props(props: dict[str, str], extra: dict[str, Any]) -> DeviceInfo:
    codename = props.get("ro.product.device", "")
    return DeviceInfo(
        platform="pixel",
        model=props.get("ro.product.model") or model_from_codename(codename) or codename or "Google Pixel",
        product_type=codename,
        storage_gb=extra.get("storage_gb"),
        ios_version=props.get("ro.build.version.release", ""),
        serial=props.get("ro.serialno") or str(extra.get("serial", "")),
        imei=str(extra.get("imei", "")),
        frp_status=str(extra.get("frp_status", "")),
        model_number=props.get("ro.revision", ""),
        source="Pixel adb (USB debugging)",
    )


def _adb_shell(adb: str, serial: str, args: list[str], timeout: float = 8) -> str:
    return _run([adb, "-s", serial, "shell", *args], timeout=timeout).stdout or ""


def _read_adb(errors: list[str]) -> DeviceInfo | None:
    adb = shutil.which("adb")
    if not adb:
        return None
    try:
        listed = _run([adb, "devices"], timeout=8).stdout
    except Exception as exc:
        errors.append(f"adb devices: {exc}")
        return None
    rows = [line.split("\t") for line in listed.splitlines()[1:] if "\t" in line]
    ready = [row[0] for row in rows if row[1].strip() == "device"]
    if not ready:
        if any(row[1].strip() == "unauthorized" for row in rows):
            errors.append("adb: unlock the phone and tap Allow on the USB debugging prompt")
        return None
    for serial in ready:
        try:
            props_text = _adb_shell(adb, serial, ["getprop"], timeout=10)
        except Exception as exc:
            errors.append(f"adb getprop: {exc}")
            continue
        props = dict(re.findall(r"^\[([^\]]+)\]: \[([^\]]*)\]", props_text, re.M))
        manufacturer = props.get("ro.product.manufacturer", "")
        if manufacturer and manufacturer.lower() != "google":
            errors.append(f"adb device {serial} is {manufacturer}, not a Pixel")
            continue
        extra: dict[str, Any] = {"serial": serial}
        try:
            kb = parse_df_data_kb(_adb_shell(adb, serial, ["df", "-k", "/data"]))
            if kb:
                extra["storage_gb"] = marketing_storage_gb(kb * 1024)
        except Exception:
            pass
        for call in _IMEI_SERVICE_CALLS:
            try:
                imei = parse_adb_imei(_adb_shell(adb, serial, call, timeout=5))
            except Exception:
                continue
            if imei:
                extra["imei"] = imei
                break
        try:
            has_google = parse_has_google_account(_adb_shell(adb, serial, ["dumpsys", "account"], timeout=8))
            if has_google is not None:
                # FRP arms once a Google account is on the phone.
                extra["frp_status"] = "LOCK" if has_google else "UNLOCK"
        except Exception:
            pass
        return device_info_from_adb_props(props, extra)
    return None


# ---------------------------------------------------------------- Windows PnP (setup screen, no tools)


_PNP_SCRIPT = (
    "Get-CimInstance Win32_PnPEntity -Filter \"DeviceID LIKE 'USB\\\\VID_18D1%'\" | "
    "Select-Object DeviceID,Name,Status | ConvertTo-Json -Compress"
)


def parse_pnp_entities(payload: str) -> list[dict[str, str]]:
    if not payload.strip():
        return []
    data = json.loads(payload)
    if isinstance(data, dict):
        data = [data]
    return [item for item in data if isinstance(item, dict)]


def device_info_from_pnp(entities: list[dict[str, str]]) -> DeviceInfo | None:
    serial = ""
    names: list[str] = []
    for entity in entities:
        device_id = str(entity.get("DeviceID") or "")
        name = str(entity.get("Name") or "").strip()
        parts = device_id.split("\\")
        # Parent device: USB\VID_18D1&PID_4EE1\<serial>. Interface children use MI_xx and generated IDs.
        if len(parts) == 3 and "&MI_" not in parts[1].upper() and "&" not in parts[2]:
            serial = serial or parts[2]
        if name:
            names.append(name)
    if not serial and not names:
        return None
    model = next((n for n in names if n.lower().startswith("pixel")), "")
    return DeviceInfo(
        platform="pixel",
        model=model or "Google Pixel",
        product_type=model,
        serial=serial,
        source="Pixel USB (Windows)",
    )


def _read_windows_pnp(errors: list[str]) -> DeviceInfo | None:
    if sys.platform != "win32":
        return None
    try:
        completed = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PNP_SCRIPT], timeout=15)
        entities = parse_pnp_entities(completed.stdout)
    except Exception as exc:
        errors.append(f"Windows device list: {exc}")
        return None
    present = [e for e in entities if str(e.get("Status") or "OK").upper() == "OK"]
    return device_info_from_pnp(present)


# ---------------------------------------------------------------- entry point


def read_pixel_device() -> DeviceInfo:
    errors: list[str] = []
    for reader in (_read_fastboot_libusb, _read_fastboot_cli, _read_adb, _read_windows_pnp):
        info = reader(errors)
        if info is not None:
            return info
    detail = (" Details: " + "; ".join(errors)) if errors else ""
    raise DeviceReadError(
        "No Pixel found. For an FRP-locked phone, hold Power + Volume Down to open the "
        "bootloader, plug in USB, then press Read device. Windows needs the Google USB "
        "driver (Android Bootloader Interface) for fastboot. IMEI is not readable over USB: "
        "dial *#06# from Emergency call and type it on the Manual values tab." + detail
    )
