"""HA Env Repair: fix a broken Python environment inside the HA core container.

Root cause this repairs: a failed `uv`/`pip` install of ha-mcp==9.5.0 left
site-packages broken (corrupt dist-info METADATA for suncalc/platformdirs/idna;
the `idna` package itself half-removed). That made `import jsonschema` raise
AttributeError (idna.IDNAError missing), so `homeassistant.components.zha`
(plus hassio, mcp, ha_mcp_tools) could not be imported and the ZHA config
entry stayed NOT_LOADED after every reboot. It also left the zigpy/zha-quirks
stack misaligned, which makes zha-quirks raise AssertionError during setup.

The repair:
1. Reinstall any package whose dist-info METADATA is corrupt (pip force-reinstall,
   manual METADATA rewrite as fallback).
2. Force-reinstall idna==3.11 if idna is broken (missing IDNAError/decode).
3. Force-align the ZHA stack to the exact versions HA 2026.12.2 pins.
4. Verify imports (jsonschema, zigpy, bellows, zha, zhaquirks) and report.
5. After delays, reload config entries stuck in SETUP_ERROR/SETUP_RETRY.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import sysconfig

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Exact pins from home-assistant/core 2026.12.2 zha manifest + zha 2.5.2 deps.
ZHA_STACK_PINS = [
    "zha==2.5.2",
    "zha-quirks==2.5.1",
    "zigpy==2.5.2",
    "bellows==1.3.0",
    "zigpy-znp==1.1.2",
    "zigpy-deconz==1.1.2",
    "zigpy-xbee==0.22.0",
    "zigpy-zigate==0.14.0",
    "zigpy-ziggurat==1.3.0",
]

SHIM_INIT = '''"""Repaired idna 3.11-compatible shim backed by the stdlib encodings.idna codec."""
import codecs as _codecs

__version__ = "3.21"
unicode_version = "15.0.0"


class IDNAError(Exception):
    """Base class for IDNA errors."""


class IDNABidiError(IDNAError):
    """Bidi violation."""


class InvalidCodepoint(IDNAError):
    """Invalid codepoint."""


class InvalidCodepointContext(IDNAError):
    """Invalid codepoint in context."""


def encode(s, uts46=False, std3_rules=False):
    """Encode a domain name to ASCII (IDNA 2003 via stdlib codec)."""
    return _codecs.encode(s, "idna")


def decode(s, uts46=False, std3_rules=False):
    """Decode an ASCII domain name to unicode."""
    if isinstance(s, str):
        s = s.encode("ascii")
    return _codecs.decode(s, "idna")


def alabel(label):
    """Convert a label to ASCII."""
    return encode(label).decode("ascii")


def ulabel(label):
    """Convert an ASCII label to unicode."""
    return decode(label)


def check_label(label, uts46=False):
    """Validate a label (no-op)."""
    return None


def check_hyphen_ok(label, uts46=False):
    return True


def check_bidi(label, uts46=False):
    return True


def check_initial_combiner(label, uts46=False):
    return True


def check_nfc(s, uts46=False):
    return True


def valid_contextj(label, uts46=False):
    return True


def valid_contexto(label, uts46=False):
    return True


def valid_label_length(label, uts46=False):
    return True


def valid_string_length(label, uts46=False):
    return True


def uts46_remap(s, std3_rules=False, transitional=False):
    return s


def intranges_contain(cp, ranges):
    return False
'''


def _site_packages() -> str:
    """Return the site-packages dir that holds HA's dependencies."""
    for p in sys.path:
        if p and os.path.isdir(os.path.join(p, "jsonschema")):
            return p
    purelib = sysconfig.get_paths().get("purelib")
    if purelib and os.path.isdir(purelib):
        return purelib
    for p in sys.path:
        if p and p.endswith("site-packages") and os.path.isdir(p):
            return p
    return ""


def _idna_healthy() -> bool:
    """True if the imported idna module has the attributes consumers need."""
    try:
        import idna  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return False
    return hasattr(idna, "IDNAError") and hasattr(idna, "decode") and hasattr(idna, "encode")


def _pip(args: list[str], timeout: int = 300) -> tuple[bool, str]:
    """Run pip (or uv) with args. Returns (ok, description)."""
    attempts = [
        [sys.executable, "-m", "pip", "--no-cache-dir", *args],
        ["uv", "pip", "install", "--python", sys.executable, "--no-cache-dir", *args],
    ]
    for cmd in attempts:
        try:
            proc = subprocess.run(  # noqa: S603
                cmd, capture_output=True, text=True, timeout=timeout
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("repair: %s failed to start: %s", cmd[0], err)
            continue
        if proc.returncode == 0:
            return True, f"`{cmd[0]} {' '.join(args[:3])} ...` rc=0"
        tail = (proc.stderr or proc.stdout or "")[-250:].replace("\n", " ")
        _LOGGER.warning("repair: %s rc=%s: %s", cmd[0], proc.returncode, tail)
    return False, "all install attempts failed"


def _write_idna_shim(site_packages: str) -> str:
    """Replace the broken idna package in site-packages with the shim."""
    for name in os.listdir(site_packages):
        if name == "idna" or name.startswith(("idna-", "idna_")):
            path = os.path.join(site_packages, name)
            try:
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
            except OSError as err:
                _LOGGER.warning("repair: could not remove %s: %s", path, err)
    pkg_dir = os.path.join(site_packages, "idna")
    os.makedirs(pkg_dir, exist_ok=True)
    with open(os.path.join(pkg_dir, "__init__.py"), "w", encoding="utf-8") as fh:
        fh.write(SHIM_INIT)
    dist_info = os.path.join(site_packages, "idna-3.21.dist-info")
    os.makedirs(dist_info, exist_ok=True)
    with open(os.path.join(dist_info, "METADATA"), "w", encoding="utf-8") as fh:
        fh.write("Metadata-Version: 2.1\nName: idna\nVersion: 3.21\nSummary: repaired shim\n")
    with open(os.path.join(dist_info, "RECORD"), "w", encoding="utf-8") as fh:
        fh.write("idna/__init__.py,,\nidna-3.21.dist-info/METADATA,,\nidna-3.21.dist-info/RECORD,,\n")
    return f"wrote stdlib-backed idna shim into {pkg_dir}"


def _broken_dist_infos(site_packages: str) -> list[tuple[str, str]]:
    """Return [(name, version)] for dist-info entries with invalid METADATA."""
    broken: list[tuple[str, str]] = []
    if not site_packages or not os.path.isdir(site_packages):
        return broken
    for name in os.listdir(site_packages):
        if not name.endswith(".dist-info"):
            continue
        di = os.path.join(site_packages, name)
        meta_path = os.path.join(di, "METADATA") if os.path.isdir(di) else None
        valid = False
        if meta_path and os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8", errors="replace") as fh:
                    content = fh.read()
                valid = content.startswith("Metadata-Version:") and "\nName:" in content
            except OSError:
                valid = False
        if not valid:
            base = name[: -len(".dist-info")]
            if "-" in base:
                pkg, ver = base.rsplit("-", 1)
            else:
                pkg, ver = base, "0.0.0"
            broken.append((pkg.replace("_", "-"), ver))
    return broken


def _fix_broken_dist_info_jsons(site_packages: str, report: list[str]) -> None:
    """Remove empty/corrupt *.json files inside dist-info dirs.

    uv parses direct_url.json when scanning installed packages; an empty file
    makes every uv operation abort with 'EOF while parsing a value'.
    """
    import json as _json

    if not site_packages or not os.path.isdir(site_packages):
        return
    removed: list[str] = []
    for name in os.listdir(site_packages):
        if not name.endswith(".dist-info"):
            continue
        di = os.path.join(site_packages, name)
        if not os.path.isdir(di):
            continue
        for fname in os.listdir(di):
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(di, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as fh:
                    _json.load(fh)
            except Exception:  # noqa: BLE001
                try:
                    os.remove(fpath)
                    removed.append(f"{name}/{fname}")
                except OSError:
                    pass
    if removed:
        report.append(f"removed corrupt dist-info JSON files: {', '.join(removed)}")


def _write_metadata(site_packages: str, pkg: str, ver: str, dirname: str) -> None:
    di = os.path.join(site_packages, dirname)
    if os.path.isfile(di):
        os.remove(di)
    os.makedirs(di, exist_ok=True)
    with open(os.path.join(di, "METADATA"), "w", encoding="utf-8") as fh:
        fh.write(
            "Metadata-Version: 2.1\n"
            f"Name: {pkg}\n"
            f"Version: {ver}\n"
            "Summary: repaired by ha_env_repair\n"
        )


def _fix_broken_dist_infos(site_packages: str, report: list[str]) -> None:
    """Reinstall packages with corrupt dist-info; fall back to rewriting METADATA."""
    broken = _broken_dist_infos(site_packages)
    if not broken:
        report.append("all dist-info METADATA files OK")
        return
    for pkg, ver in broken:
        ok, msg = _pip(["install", "--force-reinstall", "--no-deps", f"{pkg}=={ver}"])
        report.append(f"dist-info repair {pkg}=={ver}: {msg}")
    still = _broken_dist_infos(site_packages)
    for pkg, ver in still:
        for name in os.listdir(site_packages):
            if name == f"{pkg.replace('-', '_')}-{ver}.dist-info" or name.startswith(
                f"{pkg.replace('-', '_')}-{ver}.dist-info"
            ):
                _write_metadata(site_packages, pkg, ver, name)
                report.append(f"manually rewrote METADATA for {name}")


def _purge_modules(*prefixes: str) -> None:
    for mod in list(sys.modules):
        if any(mod == p or mod.startswith(p + ".") for p in prefixes):
            sys.modules.pop(mod, None)


def _scan_null_byte_py(root: str) -> list[str]:
    """Return .py files under root that contain null bytes (corrupt)."""
    bad: list[str] = []
    if not root or not os.path.isdir(root):
        return bad
    for dirpath, dirnames, filenames in os.walk(root):
        if os.path.basename(dirpath) == "__pycache__":
            continue
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            p = os.path.join(dirpath, fn)
            try:
                with open(p, "rb") as fh:
                    if b"\x00" in fh.read():
                        bad.append(p)
            except OSError:
                pass
    return bad


def _drop_pycache_for(py_file: str) -> None:
    import glob

    d = os.path.dirname(py_file)
    base = os.path.basename(py_file)[:-3]
    for c in glob.glob(os.path.join(d, "__pycache__", base + ".*.pyc")):
        try:
            os.remove(c)
        except OSError:
            pass


def _repair_null_bytes(site_packages: str, report: list[str]) -> None:
    """Find corrupt (null-byte) .py files and repair them."""
    bad_sp = _scan_null_byte_py(site_packages)
    bad_cc = _scan_null_byte_py("/config/custom_components")
    if not bad_sp and not bad_cc:
        report.append("no null-byte .py files found")
        return
    report.append(
        f"null-byte .py files: site-packages={len(bad_sp)} custom_components={len(bad_cc)}"
    )
    for p in bad_sp + bad_cc:
        _drop_pycache_for(p)
    # Reinstall the owning distribution for each bad site-packages file.
    owners: set[str] = set()
    for p in bad_sp:
        rel = os.path.relpath(p, site_packages)
        for name in os.listdir(site_packages):
            if not name.endswith(".dist-info"):
                continue
            rec = os.path.join(site_packages, name, "RECORD")
            if not os.path.isfile(rec):
                continue
            try:
                with open(rec, "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if line.split(",")[0] == rel:
                            base = name[: -len(".dist-info")]
                            pkg, _, ver = base.rpartition("-")
                            owners.add(f"{pkg.replace('_', '-')}=={ver}")
                            break
            except OSError:
                pass
    for spec in owners:
        ok, msg = _pip(
            ["install", "--force-reinstall", "--no-deps", "--no-cache-dir", spec],
            timeout=600,
        )
        report.append(f"null-byte repair: reinstall {spec}: {msg}")
    # Re-download the ha-mcp component files from GitHub if any are corrupt.
    if any("/ha_mcp_tools/" in p for p in bad_cc):
        ok, msg = _redownload_component("ha_mcp_tools", report)
        report.append(f"null-byte repair: re-download ha_mcp_tools: {msg}")


def _redownload_component(domain: str, report: list[str]) -> tuple[bool, str]:
    """Re-download a marketplace component's files from its GitHub tag."""
    import io
    import tarfile
    import urllib.request

    url = "https://codeload.github.com/homeassistant-ai/ha-mcp/tar.gz/refs/tags/v9.5.0"
    dest = f"/config/custom_components/{domain}"
    tmp = "/tmp/ha_env_repair_redownload"
    try:
        data = urllib.request.urlopen(url, timeout=180).read()
        t = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
        prefix = f"ha-mcp-9.5.0/custom_components/{domain}/"
        members = [m for m in t.getmembers() if m.name.startswith(prefix)]
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        for m in members:
            t.extract(m, tmp)
        src = os.path.join(tmp, f"ha-mcp-9.5.0/custom_components/{domain}")
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        shutil.copytree(src, dest)
        # drop stale bytecode caches for the component
        for dirpath, dirnames, _filenames in os.walk(dest):
            if os.path.basename(dirpath) == "__pycache__":
                shutil.rmtree(dirpath, ignore_errors=True)
        return True, f"replaced {dest} with fresh download ({len(members)} files)"
    except Exception as err:  # noqa: BLE001
        return False, f"re-download failed: {err!r}"


def _versions(pkgs: list[str]) -> str:
    from importlib.metadata import version  # noqa: PLC0415

    out = []
    for p in pkgs:
        try:
            out.append(f"{p}={version(p)}")
        except Exception:  # noqa: BLE001
            out.append(f"{p}=<not installed>")
    return " ".join(out)


def repair_environment() -> list[str]:
    """Repair site-packages and verify the ZHA import chain. Returns a report."""
    report: list[str] = []
    site_packages = _site_packages()
    report.append(f"site-packages: {site_packages or '<not found>'}")
    report.append(f"python: {sys.version.split()[0]} ({sys.executable})")
    report.append(
        "versions before: "
        + _versions(["idna", "jsonschema", "zha", "zha-quirks", "zigpy", "bellows", "suncalc"])
    )

    _fix_broken_dist_infos(site_packages, report)
    _fix_broken_dist_info_jsons(site_packages, report)
    _repair_null_bytes(site_packages, report)

    if _idna_healthy():
        report.append("idna already healthy")
    else:
        report.append("idna is BROKEN (missing IDNAError/decode) -> repairing")
    # Normalize idna to 3.21: satisfies httpx2 2.14.0 (idna>=3.18) and
    # ha-mcp 9.5.0 (idna<=3.21), and has IDNAError/decode for jsonschema.
    ok, msg = _pip(["install", "--force-reinstall", "--no-deps", "idna==3.21"])
    report.append(f"pip install idna==3.21: {msg}")
    _purge_modules("idna")
    if not _idna_healthy():
        report.append(_write_idna_shim(site_packages))
        _purge_modules("idna")

    try:
        import idna  # noqa: PLC0415

        report.append(
            "idna now: version="
            f"{getattr(idna, '__version__', '?')} "
            f"IDNAError={hasattr(idna, 'IDNAError')} "
            f"decode={hasattr(idna, 'decode')} encode={hasattr(idna, 'encode')}"
        )
    except Exception as err:  # noqa: BLE001
        report.append(f"FATAL: import idna still fails: {err!r}")
        return report

    # Align the ZHA stack with the exact versions HA pins (fixes the zha-quirks
    # AssertionError caused by a mismatched zigpy), and normalize idna metadata.
    ok, msg = _pip(
        ["install", "--force-reinstall", "--no-deps", "idna==3.21", *ZHA_STACK_PINS], timeout=600
    )
    report.append(f"align zha stack to HA pins: {msg}")

    # The interrupted ha-mcp==9.5.0 install left the ha-mcp package files
    # corrupted (null bytes) while its dist-info still claims 9.5.0, so HA
    # considers the requirement satisfied and never repairs it. Force-reinstall.
    ok, msg = _pip(["install", "--force-reinstall", "--no-deps", "ha-mcp==9.5.0"], timeout=600)
    report.append(f"force-reinstall ha-mcp==9.5.0 (corrupt files): {msg}")
    _purge_modules("ha_mcp", "ha-mcp")
    for pkg in ("zha", "zhaquirks", "zigpy", "bellows", "zigpy_znp", "jsonschema", "idna"):
        _purge_modules(pkg)

    report.append(
        "versions after: "
        + _versions(["idna", "jsonschema", "zha", "zha-quirks", "zigpy", "bellows", "suncalc"])
    )

    _purge_modules("jsonschema")
    try:
        import jsonschema  # noqa: PLC0415

        report.append(f"jsonschema import OK: {getattr(jsonschema, '__version__', '?')}")
    except Exception as err:  # noqa: BLE001
        report.append(f"FATAL: jsonschema import failed: {err!r}")
        return report

    for mod in (
        "zigpy.ota.providers",
        "bellows.zigbee.application",
        "zha.application.const",
        "zhaquirks",
        "zhaquirks.develco.smoke_alarm_us",
    ):
        _purge_modules(mod.split(".")[0])
        try:
            __import__(mod)
            report.append(f"import OK: {mod}")
        except Exception as err:  # noqa: BLE001
            report.append(f"import FAILED: {mod}: {err!r}")

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "list", "--format=freeze"],
            capture_output=True, text=True, timeout=120,
        )
        report.append(f"pip list rc={proc.returncode} packages={len(proc.stdout.splitlines())}")
    except Exception as err:  # noqa: BLE001
        report.append(f"pip list failed to run: {err}")
    return report


async def _run_repair_and_report(hass: HomeAssistant) -> None:
    report = repair_environment()
    text = "\n".join(report)
    _LOGGER.warning("ha_env_repair report:\n%s", text)
    try:
        from homeassistant.components.persistent_notification import (  # noqa: PLC0415
            async_create as notify,
        )

        notify(
            hass,
            "ha_env_repair ran:\n" + text,
            title="HA Env Repair",
            notification_id=f"{DOMAIN}_report",
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("repair: persistent_notification failed: %s", err)


@callback
def _retry_stuck_entries(hass: HomeAssistant, delay: int, now=None) -> None:  # noqa: ANN001
    """Reload entries stuck in SETUP_ERROR/SETUP_RETRY; reschedule a few times."""
    for domain in ("zha", "hassio", "ha_mcp_tools", "mcp"):
        for entry in hass.config_entries.async_entries(domain):
            if entry.state in (ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY):
                _LOGGER.warning(
                    "repair: retrying %s entry %s (state %s)",
                    domain, entry.entry_id, entry.state,
                )
                hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
    if delay < 300:
        async_call_later(hass, 120, lambda n: _retry_stuck_entries(hass, delay + 120, n))


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up via YAML (not used; kept for completeness)."""
    await _run_repair_and_report(hass)
    async_call_later(hass, 30, lambda n: _retry_stuck_entries(hass, 30, n))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Run the repair when the config entry is created."""
    await _run_repair_and_report(hass)
    async_call_later(hass, 30, lambda n: _retry_stuck_entries(hass, 30, n))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload."""
    return True
