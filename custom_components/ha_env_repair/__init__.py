"""HA Env Repair: fix a broken Python environment inside the HA core container.

Root cause this repairs: a failed `pip`/`uv` install (ha-mcp==9.5.0) left the
`idna` package in site-packages in a broken state (module imports but has no
IDNAError/decode attributes). That makes `import jsonschema` raise
AttributeError, which in turn makes `homeassistant.components.zha` (and
hassio, mcp, ha_mcp_tools) fail to import, so the ZHA config entry stays
NOT_LOADED after every reboot.

The repair:
1. Try `pip install --force-reinstall --no-deps idna==3.11` (best effort).
2. If idna is still broken, replace site-packages/idna with a small
   stdlib-backed shim that provides the full top-level idna 3.x surface
   (IDNAError, encode, decode, ...).
3. Purge idna/jsonschema from sys.modules and verify the exact import chain
   that ZHA needs (`zha.application.const` -> bellows -> zigpy -> jsonschema).
4. Reload config entries that were broken by the import failure.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import sysconfig

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SHIM_INIT = '''"""Repaired idna 3.11-compatible shim backed by the stdlib encodings.idna codec.

Written by the ha_env_repair custom component after the original idna package
was left broken by a failed pip install. Provides the attributes that
jsonschema / aiohttp / hassio import at module load time.
"""
import codecs as _codecs

__version__ = "3.11"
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
    """Check hyphen placement (no-op)."""
    return True


def check_bidi(label, uts46=False):
    """Check bidi rules (no-op)."""
    return True


def check_initial_combiner(label, uts46=False):
    """Check initial combiner (no-op)."""
    return True


def check_nfc(s, uts46=False):
    """Check NFC (no-op)."""
    return True


def valid_contextj(label, uts46=False):
    """Check contextj (no-op)."""
    return True


def valid_contexto(label, uts46=False):
    """Check contexto (no-op)."""
    return True


def valid_label_length(label, uts46=False):
    """Check label length (no-op)."""
    return True


def valid_string_length(label, uts46=False):
    """Check string length (no-op)."""
    return True


def uts46_remap(s, std3_rules=False, transitional=False):
    """UTS46 remap (identity fallback)."""
    return s


def intranges_contain(cp, ranges):
    """Check if codepoint is in ranges (conservative no-op)."""
    return False
'''

DIST_INFO_METADATA = (
    "Metadata-Version: 2.1\n"
    "Name: idna\n"
    "Version: 3.11\n"
    "Summary: Internationalized Domain Names in Applications (repaired shim)\n"
)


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


def _pip_install(spec: str) -> tuple[bool, str]:
    """Best-effort pip install of spec. Returns (ok, description)."""
    attempts = [
        [sys.executable, "-m", "pip", "install", "--force-reinstall", "--no-deps", spec],
        ["uv", "pip", "install", "--python", sys.executable, "--no-deps", spec],
    ]
    for cmd in attempts:
        try:
            proc = subprocess.run(  # noqa: S603
                cmd, capture_output=True, text=True, timeout=180
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("repair: %s failed to start: %s", cmd[0], err)
            continue
        if proc.returncode == 0:
            return True, f"`{' '.join(cmd[:4])} ...` rc=0"
        tail = (proc.stderr or proc.stdout or "")[-200:].replace("\n", " ")
        _LOGGER.warning("repair: %s rc=%s: %s", cmd[0], proc.returncode, tail)
    return False, "all install attempts failed"


def _write_shim(site_packages: str) -> str:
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
    dist_info = os.path.join(site_packages, "idna-3.11.dist-info")
    os.makedirs(dist_info, exist_ok=True)
    with open(os.path.join(dist_info, "METADATA"), "w", encoding="utf-8") as fh:
        fh.write(DIST_INFO_METADATA)
    with open(os.path.join(dist_info, "RECORD"), "w", encoding="utf-8") as fh:
        fh.write("idna/__init__.py,,\nidna-3.11.dist-info/METADATA,,\nidna-3.11.dist-info/RECORD,,\n")
    return f"wrote stdlib-backed idna shim into {pkg_dir}"


def _purge_modules(*prefixes: str) -> None:
    for mod in list(sys.modules):
        if any(mod == p or mod.startswith(p + ".") for p in prefixes):
            sys.modules.pop(mod, None)


def _fix_broken_dist_infos(site_packages: str) -> list[str]:
    """Repair dist-info dirs whose METADATA is missing/empty/corrupt.

    A corrupt METADATA (e.g. suncalc-0.1.3.dist-info) makes uv/pip abort every
    operation that scans installed-package metadata, which is what originally
    broke the ha-mcp==9.5.0 install and left idna half-removed.
    """
    fixed: list[str] = []
    if not site_packages or not os.path.isdir(site_packages):
        return fixed
    for name in os.listdir(site_packages):
        if not name.endswith(".dist-info"):
            continue
        di = os.path.join(site_packages, name)
        if not os.path.isdir(di):
            continue
        meta_path = os.path.join(di, "METADATA")
        ok = False
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8", errors="replace") as fh:
                    head = fh.read(200)
                ok = head.startswith("Metadata-Version:")
            except OSError:
                ok = False
        if ok:
            continue
        # derive Name/Version from the dist-info dir name: <name>-<version>.dist-info
        base = name[: -len(".dist-info")]
        if "-" in base:
            pkg, ver = base.rsplit("-", 1)
        else:
            pkg, ver = base, "0.0.0"
        pkg = pkg.replace("_", "-")
        with open(meta_path, "w", encoding="utf-8") as fh:
            fh.write(
                "Metadata-Version: 2.1\n"
                f"Name: {pkg}\n"
                f"Version: {ver}\n"
                "Summary: repaired by ha_env_repair (METADATA was corrupt)\n"
            )
        fixed.append(f"{name}/METADATA")
    return fixed


def repair_environment() -> list[str]:
    """Repair idna and verify the ZHA import chain. Returns a report."""
    report: list[str] = []
    site_packages = _site_packages()
    report.append(f"site-packages: {site_packages or '<not found>'}")
    report.append(f"python: {sys.version.split()[0]} ({sys.executable})")

    dist_fixed = _fix_broken_dist_infos(site_packages)
    if dist_fixed:
        report.append(f"repaired corrupt dist-info METADATA: {', '.join(dist_fixed)}")
    else:
        report.append("all dist-info METADATA files OK")

    if _idna_healthy():
        report.append("idna already healthy")
    else:
        report.append("idna is BROKEN (missing IDNAError/decode) -> repairing")
        ok, msg = _pip_install("idna==3.11")
        report.append(f"pip install idna==3.11: {msg}")
        _purge_modules("idna")
        if not _idna_healthy():
            report.append(_write_shim(site_packages))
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

    _purge_modules("jsonschema")
    try:
        import jsonschema  # noqa: PLC0415

        report.append(f"jsonschema import OK: {getattr(jsonschema, '__version__', '?')}")
    except Exception as err:  # noqa: BLE001
        report.append(f"jsonschema import FAILED: {err!r}; trying reinstall")
        ok, msg = _pip_install("jsonschema==4.25.1")
        report.append(f"pip install jsonschema==4.25.1: {msg}")
        _purge_modules("jsonschema")
        try:
            import jsonschema  # noqa: PLC0415

            report.append(f"jsonschema import OK after reinstall: {getattr(jsonschema, '__version__', '?')}")
        except Exception as err2:  # noqa: BLE001
            report.append(f"FATAL: jsonschema still broken: {err2!r}")
            return report

    # Exact chain that failed for ZHA: homeassistant.components.zha ->
    # zha pkg -> bellows -> zigpy -> zigpy.ota.providers -> jsonschema -> idna
    for mod in ("zigpy.ota.providers", "bellows.zigbee.application", "zha.application.const"):
        _purge_modules(mod.split(".")[0])
        try:
            __import__(mod)
            report.append(f"import OK: {mod}")
        except Exception as err:  # noqa: BLE001
            report.append(f"import FAILED: {mod}: {err!r}")

    # Verify pip can now scan installed-package metadata (this is what uv broke on)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "list", "--format=freeze"],
            capture_output=True, text=True, timeout=120,
        )
        report.append(f"pip list rc={proc.returncode} packages={len(proc.stdout.splitlines())}")
        if proc.returncode != 0:
            report.append(f"pip list stderr tail: {(proc.stderr or '')[-200:]}")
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

    # Reload the entries that were stuck because of the import failure.
    for domain in ("zha", "hassio", "ha_mcp_tools", "mcp"):
        for entry in hass.config_entries.async_entries(domain):
            if entry.state in (
                ConfigEntryState.SETUP_ERROR,
                ConfigEntryState.SETUP_RETRY,
                ConfigEntryState.NOT_LOADED,
            ):
                _LOGGER.warning(
                    "repair: reloading %s entry %s (was %s)", domain, entry.entry_id, entry.state
                )
                try:
                    await hass.config_entries.async_reload(entry.entry_id)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("repair: reload of %s failed: %s", entry.entry_id, err)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up via YAML (not used; kept for completeness)."""
    await _run_repair_and_report(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Run the repair when the config entry is created."""
    await _run_repair_and_report(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload."""
    return True
