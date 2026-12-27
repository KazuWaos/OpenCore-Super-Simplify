#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Asistente macOS - Setup Assistant GUI

macOS Setup Assistant-inspired, fully UI-driven wizard.
Uses the real backend to detect hardware and build a bootable EFI.
No terminal interaction required.
"""

import os
import sys
import threading
import queue
import traceback
import platform
import json
import math
import time
import locale
import struct
import subprocess
import webbrowser
import plistlib
import shutil
import random
import string
import ctypes
import ctypes.util

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
APP_DIR = SCRIPT_DIR
if getattr(sys, 'frozen', False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    # bundled resources live in _MEIPASS; SCRIPT_DIR points there for resource lookups
    SCRIPT_DIR = getattr(sys, '_MEIPASS', APP_DIR)
os.chdir(APP_DIR)
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

# Make backend auto/non-interactive globally
from Scripts import utils
utils.Utils.gui_mode = True
utils.Utils.auto_mode = True

from Scripts.datasets import os_data
from Scripts import hardware_detector
from Scripts.usb_mapping import USBToolBoxSession
import updater
import importlib.util

def load_ocpe_module():
    path = os.path.join(SCRIPT_DIR, "OpCore-Simplify.py")
    spec = importlib.util.spec_from_file_location("ocpe_cli", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

ocpe_cli = load_ocpe_module()
OCPE = ocpe_cli.OCPE


def force_auto_mode(obj, seen=None):
    if seen is None:
        seen = set()
    if obj is None or id(obj) in seen:
        return
    seen.add(id(obj))
    if isinstance(obj, utils.Utils):
        obj.auto_mode = True
        obj.gui_mode = True
        return
    # set on known containers
    if hasattr(obj, '__dict__'):
        for k, v in vars(obj).items():
            if isinstance(v, utils.Utils):
                v.auto_mode = True
                v.gui_mode = True
            elif hasattr(v, '__dict__') and (v.__class__.__module__ or '').startswith(('Scripts', 'ocpe_cli')):
                force_auto_mode(v, seen)

# ----------------------------- Backend -----------------------------

def emit_progress(progress_cb, phase, message, value):
    """Send a phase-aware progress update; keep compatibility with (msg, value) callbacks."""
    if not progress_cb:
        return
    try:
        value = max(0.0, min(100.0, float(value)))
    except (TypeError, ValueError):
        value = 0.0
    try:
        progress_cb(message, value, phase)
    except TypeError:
        # Legacy two-argument callbacks receive an overall approximation.
        if phase == "efi":
            legacy = 10 + value * 0.65
        elif phase == "recovery":
            legacy = 80 + value * 0.15
        else:
            legacy = 95
        progress_cb(message, legacy)


class EfiCopyLogger:
    """Report files copied into the EFI folder while the build is running.

    Polls the EFI directory on a background thread so the GUI log shows each
    copied file in near real time without changing how the backend copies it.
    """

    def __init__(self, result_dir, log_fn, interval=0.07):
        self.result_dir = os.path.abspath(str(result_dir))
        self.efi_dir = os.path.join(self.result_dir, "EFI")
        self.log = log_fn
        self.interval = interval
        self._stop = threading.Event()
        self._seen = {}
        self._identity = None
        self._thread = None

    def start(self):
        # Ignore files left over from a previous build; only report what is
        # copied once this build starts (the build recreates the results folder).
        self.scan(announce=False)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            try:
                self._thread.join(timeout=0.6)
            except RuntimeError:
                pass
        # Catch files copied just before the build finished.
        self.scan()

    def _directory_identity(self):
        try:
            st = os.stat(self.efi_dir)
            # Only identity fields that stay stable while files are added. On
            # POSIX, ctime changes whenever the directory content changes.
            created = getattr(st, "st_birthtime_ns", None)
            if created is None and os.name == "nt":
                created = getattr(st, "st_ctime_ns", 0)
            return (getattr(st, "st_dev", 0), getattr(st, "st_ino", 0), created or 0)
        except OSError:
            return None

    def scan(self, announce=True):
        identity = self._directory_identity()
        if identity is None:
            # The build removes and recreates the results folder first.
            self._identity = None
            self._seen.clear()
            return
        if identity != self._identity:
            self._identity = identity
            self._seen.clear()
        current = {}
        try:
            for dirpath, dirnames, filenames in os.walk(self.efi_dir):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                for name in sorted(filenames):
                    if name.startswith("."):
                        continue
                    full = os.path.join(dirpath, name)
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    rel = os.path.relpath(full, self.result_dir).replace(os.sep, "/")
                    current[rel] = (getattr(st, "st_mtime_ns", 0), st.st_size)
        except OSError:
            return
        # New files are reported as soon as they appear (even while still being
        # written); growth updates and later edits do not repeat the same line.
        new_paths = [rel for rel in current if rel not in self._seen]
        self._seen = current
        if not announce:
            return
        for rel in sorted(new_paths):
            try:
                self.log(f"Copiando: {rel}")
            except Exception:
                pass

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                self.scan()
            except Exception:
                pass


class Backend:
    def __init__(self, log_fn):
        self.log = log_fn
        self.ocpe = OCPE()
        force_auto_mode(self.ocpe)
        self.detector = hardware_detector.HardwareDetector()
        self.hardware_report = None
        self.hardware_report_path = None
        self.customized_hardware = None
        self.disabled_devices = None
        self.native_macos_version = None
        self.ocl_patched_macos_version = None
        self.suggested_macos_version = None
        self.macos_version = None
        self.needs_oclp = False
        self.smbios_model = None
        self.macos_name = None
        self.usb_session = None
        self.usb_map_output = os.path.join(APP_DIR, ".usbtoolbox", "Generated")

    def detect_hardware(self):
        self.log("Detectando hardware del sistema...")
        report = self.detector.detect()
        if report is None:
            # Windows: use Hardware Sniffer export (real detection, includes ACPI)
            if os.name == "nt":
                self.log("Usando el informe completo de Windows para detectar hardware...")
                return self.export_report_windows()
            raise RuntimeError("La detección no está disponible en este sistema. Carga un Report.json o usa la exportación de informe en Windows.")
        # Save it so the rest of the pipeline works the same
        report_dir = os.path.join(APP_DIR, "SysReport")
        os.makedirs(report_dir, exist_ok=True)
        report_path = os.path.join(report_dir, "Report.json")
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=4, ensure_ascii=False)
        self.log(f"Reporte guardado en: {report_path}")
        self.hardware_report = report
        self.hardware_report_path = report_path
        # Try to load ACPI tables from SysReport/ACPI if present
        acpi_dir = os.path.join(report_dir, "ACPI")
        if os.path.isdir(acpi_dir):
            try:
                self.ocpe.ac.read_acpi_tables(acpi_dir)
            except Exception:
                pass
        return report

    def load_report(self, path):
        self.log(f"Cargando reporte: {path}")
        path = self.ocpe.u.normalize_path(path)
        is_valid, errors, warnings, data = self.ocpe.v.validate_report(path)
        for e in errors:
            self.log(f"  [Error] {e}")
        for w in warnings:
            self.log(f"  [Aviso] {w}")
        if not is_valid:
            raise ValueError("El reporte de hardware no es válido.")
        self.hardware_report = data
        self.hardware_report_path = path
        acpi_dir = os.path.join(os.path.dirname(path), "ACPI")
        if os.path.isdir(acpi_dir):
            try:
                self.log("Cargando tablas ACPI...")
                self.ocpe.ac.read_acpi_tables(acpi_dir)
            except Exception as e:
                self.log(f"  Aviso ACPI: {e}")
        return data

    def export_report_windows(self):
        if os.name != "nt":
            raise RuntimeError("La exportación automática solo está disponible en Windows.")
        self.log("Generando informe completo del hardware...")
        hardware_sniffer = self.ocpe.o.gather_hardware_sniffer()
        if not hardware_sniffer:
            raise RuntimeError("No se pudo generar el informe completo del hardware.")
        report_dir = os.path.join(APP_DIR, "SysReport")
        output = self.ocpe.r.run({"args": [hardware_sniffer, "-e", "-o", report_dir]})
        if output[-1] != 0:
            errors = {3: "Error collecting hardware.", 4: "Error generating hardware report.", 5: "Error dumping ACPI tables."}
            raise RuntimeError(errors.get(output[-1], f"La exportación del informe falló (código {output[-1]})"))
        report_path = os.path.join(report_dir, "Report.json")
        data = self.ocpe.u.read_file(report_path)
        if not data or not isinstance(data, dict):
            raise RuntimeError("No se pudo leer Report.json.")
        try:
            self.ocpe.ac.read_acpi_tables(os.path.join(report_dir, "ACPI"))
        except Exception:
            pass
        self.hardware_report = data
        self.hardware_report_path = report_path
        # Return the parsed report (not the path) so inline detection gets a dict.
        return data

    def validate_report_file(self, path):
        path = self.ocpe.u.normalize_path(path)
        is_valid, errors, warnings, data = self.ocpe.v.validate_report(path)
        return is_valid, errors, warnings, data

    def check_compatibility(self):
        if not self.hardware_report:
            raise RuntimeError("No hay reporte de hardware cargado.")
        force_auto_mode(self.ocpe)
        self.log("Comprobando compatibilidad con macOS...")
        self.hardware_report, self.native_macos_version, self.ocl_patched_macos_version, suggested = self.ocpe.c.check_compatibility(self.hardware_report)
        self.suggested_macos_version = suggested
        self.macos_version = suggested
        self.macos_name = os_data.get_macos_name_by_darwin(self.macos_version)
        self.log(f"macOS recomendado: {self.macos_name} ({self.macos_version})")
        return {
            "suggested": suggested,
            "macos_name": self.macos_name,
            "native": self.native_macos_version,
            "oclp": self.ocl_patched_macos_version,
        }

    def finalize_config(self):
        if not self.hardware_report:
            raise RuntimeError("No hay reporte de hardware cargado.")
        if not self.macos_version:
            self.macos_version = self.suggested_macos_version or "24.99.99"
        force_auto_mode(self.ocpe)

        self.log("Aplicando configuración automática de hardware...")
        self.customized_hardware, self.disabled_devices, self.needs_oclp = self.ocpe.h.hardware_customization(self.hardware_report, self.macos_version)

        self.log("Seleccionando SMBIOS...")
        self.smbios_model = self.ocpe.s.select_smbios_model(self.customized_hardware, self.macos_version)
        self.log(f"SMBIOS: {self.smbios_model}")

        self.log("Preparando ACPI...")
        try:
            if not self.ocpe.ac.ensure_dsdt():
                if self.hardware_report_path:
                    acpi_dir = os.path.join(os.path.dirname(self.hardware_report_path), "ACPI")
                    if os.path.isdir(acpi_dir):
                        self.ocpe.ac.read_acpi_tables(acpi_dir)
                self.ocpe.ac.dsdt = self.ocpe.ac.acpi.load_dsdt()
        except Exception as e:
            self.log(f"  Aviso ACPI: {e}")

        try:
            self.ocpe.ac.select_acpi_patches(self.customized_hardware, self.disabled_devices)
        except Exception as e:
            self.log(f"  Aviso parches ACPI: {e}")

        self.log("Seleccionando kexts...")
        try:
            self.needs_oclp = self.ocpe.k.select_required_kexts(self.customized_hardware, self.macos_version, self.needs_oclp, self.ocpe.ac.patches)
        except Exception as e:
            self.log(f"  Aviso kexts: {e}")

        try:
            self.ocpe.s.smbios_specific_options(self.customized_hardware, self.smbios_model, self.macos_version, self.ocpe.ac.patches, self.ocpe.k)
        except Exception as e:
            self.log(f"  Aviso SMBIOS opciones: {e}")

        return {
            "macos_version": self.macos_version,
            "macos_name": self.macos_name,
            "smbios_model": self.smbios_model,
            "needs_oclp": self.needs_oclp,
            "disabled_devices": list(self.disabled_devices.keys()) if self.disabled_devices else [],
        }

    def prepare(self):
        # Backward-compatible wrapper
        self.check_compatibility()
        return self.finalize_config()

    def start_usb_mapping(self):
        if self.usb_session is None:
            data_dir = os.path.join(SCRIPT_DIR, "Results", "USBToolBox", "Session")
            self.usb_session = USBToolBoxSession(data_dir, self.log)
        if self.usb_session.mapper is None:
            return self.usb_session.start()
        return self.usb_session.snapshot()

    def refresh_usb_mapping(self):
        if self.usb_session is None:
            return self.start_usb_mapping()
        self.log("Actualizando la detección; conecta o mueve el dispositivo de prueba y espera unos segundos...")
        return self.usb_session.refresh()

    def build(self, progress_cb=None, download_macos=False, usb_selections=None):
        if not all([self.customized_hardware, self.macos_version, self.smbios_model]):
            raise RuntimeError("Falta la preparación. Volvé a los pasos anteriores.")
        force_auto_mode(self.ocpe)

        usb_map_bundle = None
        if usb_selections is not None:
            if self.usb_session is None:
                raise RuntimeError("La sesión de mapeo USB no está iniciada.")
            selected_count = sum(1 for selected, _port_type in usb_selections.values() if selected)
            if not selected_count:
                raise RuntimeError("Selecciona los puertos que quieres incluir en el mapa USB.")
            from Scripts.datasets import kext_data
            usb_toolbox_index = kext_data.kext_index_by_name["USBToolBox"]
            default_map_index = kext_data.kext_index_by_name["UTBDefault"]
            self.ocpe.k.kexts[usb_toolbox_index].checked = True
            self.ocpe.k.kexts[default_map_index].checked = False

        emit_progress(progress_cb, "efi", "Descargando recursos...", 8)
        self.log("Descargando recursos del gestor de arranque y kexts...")
        self.ocpe.o.gather_bootloader_kexts(self.ocpe.k.kexts, self.macos_version)

        emit_progress(progress_cb, "efi", "Construyendo EFI...", 45)
        self.log("Construyendo la EFI...")
        copy_logger = EfiCopyLogger(self.ocpe.result_dir, self.log)
        copy_logger.start()
        try:
            self.ocpe.build_opencore_efi(self.customized_hardware, self.disabled_devices, self.smbios_model, self.macos_version, self.needs_oclp)

            if usb_selections is not None:
                emit_progress(progress_cb, "efi", "Instalando mapa de puertos USB...", 82)
                usb_map_bundle = self.usb_session.create_map(usb_selections, self.usb_map_output)
                if not os.path.isdir(usb_map_bundle):
                    raise RuntimeError("No se pudo crear el mapa personalizado de puertos USB.")
                self._install_usb_map(usb_map_bundle)
        finally:
            copy_logger.stop()

        # The EFI phase ends by filling the progress bar completely.
        emit_progress(progress_cb, "efi", "EFI construida.", 100)

        if download_macos:
            # Starting the recovery phase asks the UI to rewind the bar to 0 first.
            emit_progress(progress_cb, "recovery", "Preparando descarga de macOS...", 0)
            try:
                self.download_macos_recovery(self.macos_version, progress_cb=progress_cb)
            except Exception as e:
                self.log(f"Aviso: no se pudo descargar macOS: {e}")
                raise
            emit_progress(progress_cb, "recovery", "Recuperación de macOS lista.", 100)

        emit_progress(progress_cb, "finalize", "Finalizando...", 100)
        self.log(f"EFI generada en: {self.ocpe.result_dir}")
        return self.ocpe.result_dir

    def _install_usb_map(self, source_bundle):
        source_bundle = os.path.abspath(str(source_bundle))
        if not os.path.isdir(source_bundle):
            raise RuntimeError(f"No existe el mapa de puertos generado: {source_bundle}")
        oc_dir = os.path.join(self.ocpe.result_dir, "EFI", "OC")
        kexts_dir = os.path.join(oc_dir, "Kexts")
        config_path = os.path.join(oc_dir, "config.plist")
        if not os.path.isdir(kexts_dir) or not os.path.isfile(config_path):
            raise RuntimeError("No se encontró la EFI generada para instalar el mapa USB.")

        destination = os.path.join(kexts_dir, "UTBMap.kext")
        if os.path.exists(destination):
            shutil.rmtree(destination)
        shutil.copytree(source_bundle, destination)

        with open(config_path, "rb") as file:
            config = plistlib.load(file)
        kernel_add = config.setdefault("Kernel", {}).setdefault("Add", [])
        kernel_add[:] = [
            entry for entry in kernel_add
            if os.path.basename(str(entry.get("BundlePath", ""))).lower() != "utbdefault.kext"
        ]
        with open(os.path.join(destination, "Contents", "Info.plist"), "rb") as file:
            info = plistlib.load(file)
        kernel_add.append({
            "BundlePath": "UTBMap.kext",
            "Enabled": True,
            "ExecutablePath": "",
            "PlistPath": "Contents/Info.plist",
            "BundleIdentifier": info.get("CFBundleIdentifier"),
            "BundleVersion": info.get("CFBundleVersion", "1.1"),
            "BundleLibraries": info.get("OSBundleLibraries", {}),
            "MinKernel": os_data.get_lowest_darwin_version(),
            "MaxKernel": os_data.get_latest_darwin_version(),
        })
        with open(config_path, "wb") as file:
            plistlib.dump(config, file, sort_keys=True)
        self.log("Mapa personalizado de puertos USB instalado y registrado en config.plist.")

    @staticmethod
    def _recovery_pair_valid(image_path, chunklist_path):
        """Check an image/chunklist pair is complete without hashing the whole image."""
        try:
            if not (os.path.isfile(image_path) and os.path.isfile(chunklist_path)):
                return False
            image_size = os.path.getsize(image_path)
            chunklist_size = os.path.getsize(chunklist_path)
            if image_size <= 0 or chunklist_size < 4:
                return False
            with open(chunklist_path, "rb") as handle:
                if handle.read(4) != b"CNKL":
                    # Unknown/legacy chunklist layout: trust the non-empty files.
                    return True
                handle.seek(0)
                header = handle.read(0x24)
                if len(header) != 0x24:
                    return False
                (magic, header_size, file_version, chunk_method, signature_method,
                 chunk_count, chunk_offset, signature_offset) = struct.unpack("<4sIBBBxQQQ", header)
                if (header_size != 0x24 or file_version != 1 or chunk_method != 1
                        or signature_method not in (1, 2) or chunk_count <= 0
                        or chunk_offset != 0x24
                        or signature_offset != chunk_offset + 0x24 * chunk_count):
                    return False
                expected_image_size = 0
                for _ in range(chunk_count):
                    chunk_header = handle.read(0x24)
                    if len(chunk_header) != 0x24:
                        return False
                    expected_image_size += struct.unpack("<I", chunk_header[:4])[0]
                if expected_image_size != image_size:
                    return False
                remaining = chunklist_size - handle.tell()
                return remaining >= (32 if signature_method == 2 else 256)
        except (OSError, struct.error):
            return False

    @classmethod
    def _recovery_files_ready(cls, folder):
        try:
            names = set(os.listdir(folder))
        except OSError:
            return False
        for image_name in sorted(names):
            if not image_name.lower().endswith(".dmg"):
                continue
            chunklist_name = image_name[:-4] + ".chunklist"
            if chunklist_name in names and cls._recovery_pair_valid(
                    os.path.join(folder, image_name), os.path.join(folder, chunklist_name)):
                return True
        return False

    @staticmethod
    def _normalize_recovery_folder(folder):
        """Move files left inside a nested recovery folder to the expected root."""
        nested = os.path.join(folder, "com.apple.recovery.boot")
        if not os.path.isdir(nested):
            return
        try:
            entries = os.listdir(nested)
        except OSError:
            return
        for name in entries:
            source = os.path.join(nested, name)
            target = os.path.join(folder, name)
            if os.path.isfile(source) and not os.path.exists(target):
                try:
                    shutil.move(source, target)
                except Exception:
                    pass
        try:
            if not os.listdir(nested):
                os.rmdir(nested)
        except OSError:
            pass

    def download_macos_recovery(self, macos_version, progress_cb=None):
        """Download com.apple.recovery.boot files for the selected macOS version."""
        RECOVERY_MAP = {
            17: ("High Sierra", "Mac-7BA5B2D9E42DDD94"),
            18: ("Mojave",      "Mac-7BA5B2DFE22DDD8C"),
            19: ("Catalina",    "Mac-00BE6ED71E35EB86"),
            20: ("Big Sur",     "Mac-42FD25EABCABB274"),
            21: ("Monterey",    "Mac-FFE5EF870D7BA81A"),
            22: ("Ventura",     "Mac-4B682C642B45593E"),
            23: ("Sonoma",      "Mac-77F17D7DA9285301"),
            24: ("Sequoia",     "Mac-7BA5B2D9E42DDD94"),
            25: ("Tahoe",       "Mac-CFF7D910A743CAAF"),
        }
        try:
            major = int(str(macos_version).split(".")[0])
        except Exception:
            major = 24
        name, board = RECOVERY_MAP.get(major, ("macOS", "Mac-7BA5B2D9E42DDD94"))

        result_dir = self.ocpe.result_dir
        dest = os.path.join(result_dir, "com.apple.recovery.boot")
        os.makedirs(result_dir, exist_ok=True)
        os.makedirs(dest, exist_ok=True)

        # Reuse files from an earlier run and repair the old nested download layout.
        self._normalize_recovery_folder(dest)
        if self._recovery_files_ready(dest):
            self.log("Reutilizando la recuperación de macOS ya descargada.")
            emit_progress(progress_cb, "recovery", "Recuperación de macOS ya disponible.", 100)
            return dest

        # Ensure the recovery downloader is available.
        macrecovery_path = os.path.join(SCRIPT_DIR, "Scripts", "macrecovery.py")
        if not os.path.exists(macrecovery_path) or os.path.getsize(macrecovery_path) == 0:
            self.log("Preparando el descargador de recuperación...")
            from Scripts.resource_fetcher import ResourceFetcher, get_ssl_context
            import urllib.request
            fetcher = ResourceFetcher()
            urls = [
                "https://raw.githubusercontent.com/acidanthera/OpenCorePkg/master/Utilities/macrecovery/macrecovery.py",
                "https://raw.githubusercontent.com/acidanthera/OpenCorePkg/refs/heads/master/Utilities/macrecovery/macrecovery.py",
            ]
            last_error = None
            downloaded = False
            for url in urls:
                response = None
                try:
                    # Use the hardened fetcher context (CA bundle / Windows cert stores).
                    response = fetcher._make_request(url, timeout=30, accept_encoding=False)
                    if not response:
                        last_error = f"no response from {url}"
                        continue
                    status = getattr(response, "status", None) or response.getcode()
                    content = response.read() or b""
                    if status != 200 or not content:
                        last_error = f"HTTP {status} from {url}"
                        continue
                    # Handle compressed responses defensively (in case a proxy compresses anyway).
                    encoding = (response.info().get("Content-Encoding") or "").lower()
                    if encoding == "gzip" or content.startswith(b"\x1f\x8b"):
                        import gzip
                        content = gzip.decompress(content)
                    elif encoding == "deflate":
                        import zlib
                        try:
                            content = zlib.decompress(content)
                        except Exception:
                            content = zlib.decompress(content, -zlib.MAX_WBITS)

                    is_valid = (b"#!/usr/bin/env python" in content or b"import" in content) and b"download" in content.lower()
                    if not is_valid:
                        last_error = f"contenido inesperado desde {url}"
                        continue

                    os.makedirs(os.path.dirname(macrecovery_path), exist_ok=True)
                    tmp_path = macrecovery_path + ".tmp"
                    with open(tmp_path, 'wb') as f:
                        f.write(content)
                    os.replace(tmp_path, macrecovery_path)
                    downloaded = True
                    self.log("Descargador de recuperación listo.")
                    break
                except Exception as e:
                    last_error = str(e)
                    try:
                        if os.path.exists(macrecovery_path + ".tmp"):
                            os.remove(macrecovery_path + ".tmp")
                    except Exception:
                        pass
                finally:
                    try:
                        if response:
                            response.close()
                    except Exception:
                        pass
            if not downloaded:
                detail = f" ({last_error})" if last_error else ""
                raise RuntimeError("No se pudo preparar el descargador de recuperación. Comprueba tu conexión a internet." + detail)

        self.log(f"Descargando recuperación de macOS {name} ({board})...")
        emit_progress(progress_cb, "recovery", f"Descargando recuperación de macOS {name}...", 0)

        # The downloader creates "com.apple.recovery.boot" inside its working directory,
        # so run it from the results folder (not from inside the target folder itself).
        cmd = [sys.executable, macrecovery_path, "-b", board, "-m", "00000000000000000", "download"]
        env = os.environ.copy()
        # Help the recovery downloader (subprocess) trust HTTPS on systems with
        # incomplete/default CA stores (common on Windows portable Python).
        ca_file = os.path.join(SCRIPT_DIR, "Scripts", "cacert.pem")
        if os.path.isfile(ca_file):
            env.setdefault("SSL_CERT_FILE", ca_file)
            env.setdefault("REQUESTS_CA_BUNDLE", ca_file)
        popen_kwargs = {}
        if os.name == 'nt':
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            popen_kwargs['startupinfo'] = si
            popen_kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        proc = subprocess.Popen(cmd, cwd=result_dir, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, env=env, **popen_kwargs)
        output_lines = []
        current_is_image = False
        import re as _re
        results_root = os.path.realpath(result_dir)
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            output_lines.append(line)
            lowered = line.lower().strip()
            if lowered.startswith("saving ") and line.endswith("..."):
                # The chunklist downloads first and is tiny; map it to 0-2% so
                # the main image fills almost the whole recovery segment.
                current_is_image = ".dmg" in lowered
                # Show the destination file in the log instead of the raw URL.
                if " to " in line:
                    saved_path = os.path.realpath(os.path.normpath(line.rsplit(" to ", 1)[1][:-3].strip()))
                    try:
                        if os.path.commonpath([saved_path, results_root]) == results_root:
                            shown = os.path.relpath(saved_path, results_root)
                        else:
                            shown = os.path.basename(saved_path)
                    except (ValueError, OSError):
                        shown = os.path.basename(saved_path)
                    self.log(f"Copiando: {shown.replace(os.sep, '/')}")
                continue
            if "%" in line:
                m = _re.search(r"(\d+(?:\.\d+)?)%", line)
                if m:
                    if current_is_image:
                        mapped = min(2.0 + max(0.0, min(100.0, float(m.group(1)))) * 0.96, 98.0)
                    else:
                        mapped = min(2.0, max(0.0, min(100.0, float(m.group(1)))) * 0.02)
                    emit_progress(progress_cb, "recovery", f"Descargando macOS... {m.group(1)}%", mapped)
                    continue
            if lowered.startswith("chunk "):
                # Per-chunk verification progress is too noisy for the log.
                continue
            if lowered.startswith("download complete"):
                continue
            if lowered.startswith("verifying image"):
                self.log("Verificando la imagen descargada...")
                continue
            if lowered.startswith("image verification complete"):
                self.log("Imagen verificada correctamente.")
                continue
            self.log(line)
        proc.wait()
        if proc.returncode != 0:
            tail = "\n".join(output_lines[-10:])
            raise RuntimeError(f"No se pudo descargar la recuperación de macOS (código {proc.returncode}).\n{tail}")

        self._normalize_recovery_folder(dest)
        if not self._recovery_files_ready(dest):
            raise RuntimeError("La descarga terminó pero no se encontraron los archivos BaseSystem completos en com.apple.recovery.boot.")

        self.log(f"Recuperación macOS guardada en: {dest}")
        return dest

# ----------------------------- UI (Tkinter) -----------------------------

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

# macOS-inspired typography. SF Pro fonts are bundled in Fonts/ and registered
# for the current process at startup; native fallbacks are used if unavailable.
_SYSTEM = platform.system()
_DEFAULT_UI_FONT = "Helvetica Neue" if _SYSTEM == "Darwin" else ("Segoe UI" if _SYSTEM == "Windows" else "Cantarell")
UI_FONT = _DEFAULT_UI_FONT
UI_DISPLAY_FONT = _DEFAULT_UI_FONT
MONO_FONT = "Menlo" if _SYSTEM == "Darwin" else ("Consolas" if _SYSTEM == "Windows" else "DejaVu Sans Mono")

BUNDLED_FONTS_DIR = os.path.join(SCRIPT_DIR, "Fonts")
BUNDLED_SF_FONTS = {
    "SF-Pro-Text-Regular.otf": "SF Pro Text",
    "SF-Pro-Text-Bold.otf": "SF Pro Text",
    "SF-Pro-Display-Regular.otf": "SF Pro Display",
    "SF-Pro-Display-Bold.otf": "SF Pro Display",
}


def _bundled_font_paths():
    return [
        os.path.join(BUNDLED_FONTS_DIR, name)
        for name in BUNDLED_SF_FONTS
        if os.path.isfile(os.path.join(BUNDLED_FONTS_DIR, name))
    ]


def _register_fonts_macos(paths):
    """Register bundled fonts privately for this process via CoreText."""
    try:
        import ctypes
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ct = ctypes.CDLL("/System/Library/Frameworks/CoreText.framework/CoreText")
        cf.CFURLCreateFromFileSystemRepresentation.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool,
        ]
        cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        ct.CTFontManagerRegisterFontsForURL.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
        ]
        ct.CTFontManagerRegisterFontsForURL.restype = ctypes.c_bool
        registered = 0
        for path in paths:
            raw = os.fsencode(path)
            url = cf.CFURLCreateFromFileSystemRepresentation(None, raw, len(raw), False)
            if not url:
                continue
            error = ctypes.c_void_p()
            try:
                if ct.CTFontManagerRegisterFontsForURL(url, 1, ctypes.byref(error)):
                    registered += 1
            finally:
                cf.CFRelease(url)
        return registered
    except Exception:
        return 0


def _register_fonts_windows(paths):
    """Load bundled fonts privately for this process via GDI."""
    try:
        import ctypes
        from ctypes import wintypes
        gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        add_font = gdi.AddFontResourceExW
        add_font.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
        add_font.restype = ctypes.c_int
        registered = 0
        for path in paths:
            if add_font(os.path.normpath(path), 0x10, None):  # FR_PRIVATE
                registered += 1
        if registered:
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                send = user32.SendMessageTimeoutW
                send.argtypes = [
                    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
                ]
                send.restype = wintypes.LPARAM
                result = ctypes.c_size_t()
                send(wintypes.HWND(0xFFFF), 0x001D, 0, 0, 0x0002, 1000, ctypes.byref(result))
            except Exception:
                pass
        return registered
    except Exception:
        return 0


def _register_fonts_linux(paths):
    """Stage bundled fonts in the user font directory so fontconfig/Tk see them."""
    try:
        target = os.path.join(os.path.expanduser("~"), ".local", "share", "fonts", "macos-assistant")
        changed = not os.path.isdir(target)
        os.makedirs(target, exist_ok=True)
        for path in paths:
            dest = os.path.join(target, os.path.basename(path))
            try:
                same = os.path.isfile(dest) and os.path.getsize(dest) == os.path.getsize(path)
            except OSError:
                same = False
            if not same:
                shutil.copy2(path, dest)
                changed = True
        if changed:
            cache_tool = shutil.which("fc-cache")
            if cache_tool:
                subprocess.run([cache_tool, "-f", target], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10, check=False)
        return len(paths)
    except Exception:
        return 0


def _prepare_bundled_fonts():
    """Make the bundled SF Pro files available before Tk creates its window."""
    paths = _bundled_font_paths()
    if not paths:
        return paths
    try:
        if _SYSTEM == "Darwin":
            _register_fonts_macos(paths)
        elif _SYSTEM == "Windows":
            _register_fonts_windows(paths)
        elif _SYSTEM == "Linux":
            _register_fonts_linux(paths)
    except Exception:
        pass
    return paths


def _apply_typography(root):
    """Choose SF Pro Text / Display when the families are available."""
    global UI_FONT, UI_DISPLAY_FONT
    try:
        available = set(tkfont.families(root))
    except Exception:
        available = set()
    has_text = "SF Pro Text" in available
    has_display = "SF Pro Display" in available
    if has_text and has_display:
        UI_FONT, UI_DISPLAY_FONT = "SF Pro Text", "SF Pro Display"
    elif has_text:
        UI_FONT, UI_DISPLAY_FONT = "SF Pro Text", "SF Pro Text"
    elif has_display:
        UI_FONT, UI_DISPLAY_FONT = "SF Pro Display", "SF Pro Display"
    else:
        UI_FONT, UI_DISPLAY_FONT = _DEFAULT_UI_FONT, _DEFAULT_UI_FONT
    return UI_FONT, UI_DISPLAY_FONT

UI_LANGUAGE = "Español"
# Display names shown in the first-run selector.
UI_LANGUAGES = (
    "Español", "English", "Français", "Deutsch", "Italiano", "Português",
    "Русский", "日本語", "한국어", "简体中文", "العربية", "Türkçe",
)
EN_TRANSLATIONS = {
    "OK": "OK", "Cancelar": "Cancel", "Sí": "Yes", "No": "No",
    "Ver detalles": "Show Details", "Ocultar detalles": "Hide Details",
    "Bienvenida": "Welcome", "Idioma": "Language", "Términos": "Terms", "Detección": "Detection",
    "Analizando": "Analyzing", "Resumen": "Summary", "Compatibilidad": "Compatibility",
    "Configuración": "Configuration", "Mapa USB": "USB Mapping", "Generar EFI": "Build EFI", "Finalizado": "Finished",
    "Atrás": "Back", "Continuar": "Continue", "Finalizar": "Finish", "Selecciona el idioma de la interfaz.": "Select the interface language.",
    "Asistente macOS": "macOS Assistant", "Bienvenido.": "Welcome.",
    "Este asistente te guiará para detectar tu hardware y generar una EFI de arranque\nlista para usar, con una configuración automática y segura.": "This assistant will detect your hardware and build a ready-to-use bootable EFI\nwith an automatic, secure configuration.",
    "Pulsa Continuar para empezar.": "Select Continue to get started.",
    "(La interfaz del asistente se muestra en español en esta versión.)": "Choose your preferred interface language.",
    "Términos y avisos importantes": "Terms and Important Notices", "Lee esto antes de continuar.": "Please read this before continuing.",
    "He leído y acepto continuar bajo mi responsabilidad.": "I have read and accept these terms and wish to continue at my own responsibility.",
    "Detectar tu hardware": "Detect Your Hardware", "Detectar hardware": "Detect Hardware",
    "Este asistente analizará este equipo para identificar la CPU, GPU, red, audio, almacenamiento y otros componentes.": "This assistant will inspect this computer to identify its CPU, GPU, networking, audio, storage, and other components.",
    "Crear informe completo del hardware": "Create a full hardware report", "Cargar un reporte de hardware (Report.json)": "Load a hardware report (Report.json)",
    "La detección no está disponible en este sistema. Carga un Report.json o usa la exportación de informe en Windows.": "Hardware detection is unavailable on this system. Load a Report.json or use the Windows report export.",
    "No se pudo generar el informe completo del hardware.": "The full hardware report could not be generated.", "Generando informe completo del hardware...": "Generating the full hardware report...", "Informe completo del hardware cargado.": "Full hardware report loaded.", "Usando el informe completo de Windows para detectar hardware...": "Using the full Windows hardware report...",
    "La exportación del informe falló (código ": "Hardware report export failed (code ",
    "Analizando el hardware": "Analyzing Hardware", "Esto puede tardar unos segundos. No cierres la ventana.": "This may take a few moments. Please keep this window open.",
    "Iniciando detección...": "Starting hardware detection...", "Iniciando detección": "Starting hardware detection", "Preparando...\n": "Preparing...\n",
    "Detectando componentes...": "Detecting components...", "Detección completada.": "Hardware detection complete.",
    "Resumen del hardware": "Hardware Summary", "Hardware detectado correctamente.": "Hardware detected successfully.",
    "Revisa la información detectada. Se usará para configurar la EFI automáticamente.": "Review the detected information. It will be used to configure the EFI automatically.",
    "Placa base": "Motherboard", "núcleos": "cores", "No detectada": "Not detected", "No detectado": "Not detected",
    "Memoria": "Memory", "Almacenamiento": "Storage", "Red": "Network", "Audio": "Audio", "Firmware": "Firmware",
    "Esto es compatible (y lo que no) con tu hardware. macOS recomendado: ": "Hardware compatibility results. Recommended macOS: ",
    "Soportado:": "Supported:", "Soporte nativo:": "Native support:", "Con parches heredados:": "With legacy patches:",
    "Compatibilidad no determinada": "Compatibility unknown", "No compatible / sin soporte": "Unsupported / no support",
    "Sin información de compatibilidad": "No compatibility information", "Sin datos de compatibilidad explícitos": "No explicit compatibility data",
    "Sin datos": "No data", "No se pudo determinar la compatibilidad.": "Compatibility could not be determined.", "  Monitor conectado": "  Connected monitor",
    "No soportado (controlador incompatible)": "Unsupported (incompatible controller)", "Sin datos": "No data",
    "Limitado con parches": "Limited with patches", "Compatible": "Compatible", "No compatible": "Unsupported", "Advertencia": "Warning",
    "¡Alto!": "Stop!", "  Revisa estas advertencias antes de continuar": "  Review these warnings before continuing",
    "No hay versión de macOS compatible detectada": "No compatible macOS version detected",
    "Este hardware no tiene una versión de macOS soportada según la comprobación actual. Puedes continuar, pero la EFI podría no arrancar correctamente.": "This hardware has no supported macOS version according to the current check. You can continue, but the EFI may not boot correctly.",
    "Se necesitan parches posteriores a la instalación": "Post-installation patches are needed",
    "Algunos componentes (gráficos/red/Wi‑Fi) necesitan parches posteriores a la instalación para funcionar con la versión de macOS elegida.": "Some components (graphics/network/Wi-Fi) need post-installation patches to work with the selected macOS version.",
    "Parches posteriores a la instalación": "Post-installation patches", "Necesarios tras instalar macOS": "Required after installing macOS", "No necesarios": "Not required",
    "Compatibilidad de CPU no confirmada": "CPU compatibility not confirmed", "No se pudo confirmar compatibilidad para: ": "Could not confirm compatibility for: ",
    "Verifica manualmente antes de instalar.": "Verify this manually before installation.", "GPU sin soporte confirmado": "GPU support not confirmed",
    " no aparece como compatible. macOS podría arrancar sin aceleración gráfica o no arrancar.": " is not listed as supported. macOS may boot without graphics acceleration or may not boot at all.",
    "Controlador de almacenamiento incompatible": "Incompatible storage controller", " está marcado como incompatible. macOS no podrá instalarse en discos conectados a este controlador.": " is marked as incompatible. macOS cannot be installed on drives connected to this controller.",
    "El firmware no parece UEFI": "Firmware does not appear to be UEFI", "Tipo de firmware detectado: ": "Detected firmware type: ",
    ". El arranque funciona mejor en sistemas UEFI. Revisa la configuración de tu BIOS/UEFI.": ". Booting works best on UEFI systems. Check your BIOS/UEFI settings.",
    "Secure Boot puede estar activado": "Secure Boot may be enabled", "Secure Boot está activado según el reporte. Para arrancar desde la EFI normalmente debe estar desactivado en BIOS/UEFI.": "The report indicates Secure Boot is enabled. It usually needs to be disabled in BIOS/UEFI to boot from the EFI.",
    "No se detectaron discos": "No drives detected", "No se detectaron unidades de almacenamiento. Necesitas un disco compatible para instalar macOS.": "No storage drives were detected. You need a compatible drive to install macOS.",
    "Configuración": "Configuration", "Ajusta la versión de macOS si lo necesitas. El resto se configura automáticamente.": "Choose a macOS version if needed. The rest is configured automatically.",
    "Versión de macOS": "macOS Version", "Modelo SMBIOS": "SMBIOS Model", "Necesario (se aplicará soporte)": "Required (support will be applied)",
    "No necesario": "Not required", "Descargar macOS": "Download macOS", "Descargar recuperación de macOS (com.apple.recovery.boot) automáticamente": "Automatically download macOS Recovery (com.apple.recovery.boot)",
    "Se descargará la carpeta com.apple.recovery.boot junto a la EFI (requiere internet). No instala macOS.": "The com.apple.recovery.boot folder will be downloaded next to the EFI (internet required). This does not install macOS.",
    "Dispositivos deshabilitados por incompatibilidad": "Devices disabled due to incompatibility",
    "Elegir tipo…": "Choose type…", "USB-C con interruptor": "USB-C with switch", "USB-C sin interruptor": "USB-C without switch", "USB-C (solo USB 2)": "USB-C (USB 2 only)", "Interno": "Internal",
    "Mapeo de puertos USB": "USB Port Mapping", "Conecta un dispositivo USB y pruébalo en cada puerto físico, uno por uno. Pulsa Actualizar después de moverlo; el asistente irá marcando los puertos detectados.": "Connect a USB device and test every physical port one at a time. Click Refresh after moving it; detected ports will be marked automatically.",
    "En Windows, la detección puede vincular los puertos USB 2/3 compañeros. En macOS prueba también un dispositivo USB 2 y otro USB 3 en cada puerto USB 3; la detección puede ser más limitada.": "On Windows, detection can link USB 2/3 companion ports. On macOS, also test both a USB 2 and USB 3 device in each USB 3 port; detection may be more limited.",
    "La detección nativa de puertos no está disponible en Linux. Puedes continuar con el mapa automático o hacer este paso desde Windows/macOS en el equipo que vas a configurar.": "Native USB port detection is unavailable on Linux. Continue with the automatic map, or perform this step from Windows/macOS on the target computer.",
    "Detectar controladores USB": "Detect USB Controllers", "Actualizar tras mover el USB": "Refresh after moving the USB device", "Usar configuración automática": "Use Automatic USB Configuration",
    "Todavía no se ha realizado el escaneo de USB.": "USB scan has not started yet.", "Preparando el escaneo…": "Preparing the scan…", "Detección nativa de puertos no disponible en esta plataforma; puedes omitir este paso.": "Native USB port detection is not available on this platform; you can skip this step.",
    "No se detectaron controladores/puertos USB. Comprueba permisos y vuelve a escanear.": "No USB controllers or ports were detected. Check permissions and scan again.", "Sin puertos detectados.": "No ports detected.",
    "Puertos detectados/probados: ": "Detected/tested ports: ", " · Seleccionados: ": " · Selected: ", "seleccionados": "selected", "Revisa que hayas recorrido los puertos físicos y no superes 15 por controlador XHCI.": "Check that you have tested all physical ports and do not exceed 15 ports per XHCI controller.",
    "Puerto ": "Port ", "Detectado: ": "Detected: ", "Aún no observado; mueve el dispositivo de prueba aquí y pulsa Actualizar.": "Not observed yet; connect the test device here and click Refresh.", " · Tipo sugerido: ": " · Suggested type: ",
    "Generar EFI": "Build EFI", "Se descargarán los recursos necesarios y se construirá tu EFI automáticamente.": "Required resources will be downloaded and your EFI will be built automatically.",
    "Progreso y registro:": "Progress and log:", "Listo para generar.\n": "Ready to build.\n", "Nota: la descarga de kexts requiere conexión a internet.": "Note: downloading kexts requires an internet connection.",
    "> Ver detalles del proceso": "> Show process details", "v Ocultar detalles del proceso": "v Hide process details",
    "Verificando la imagen descargada...": "Verifying the downloaded image...", "Imagen verificada correctamente.": "Image verified successfully.",
    "EFI generada correctamente": "EFI generated successfully", "Tu EFI de arranque está lista.": "Your bootable EFI is ready.", "Ver en carpeta": "Show in Folder", "Flashear en USB": "Copy to USB", "Copiar al USB": "Copy to USB",
    "Se copiarán las carpetas EFI y com.apple.recovery.boot (si existe) a la unidad elegida. Se reemplazarán las carpetas EFI y com.apple.recovery.boot que ya existan. Selecciona la unidad correcta.": "The EFI and com.apple.recovery.boot folders (if present) will be copied to the selected drive. Existing EFI and com.apple.recovery.boot folders will be replaced. Select the correct drive.",
    "El mapa personalizado de puertos USB ya está incluido en esta EFI si completaste ese paso.": "Your custom USB port map is already included in this EFI if you completed that step.",
    "Reutilizando la recuperación de macOS ya descargada.": "Reusing the already downloaded macOS recovery.", "Recuperación de macOS ya disponible.": "macOS recovery is already available.",
    "Preparando el descargador de recuperación...": "Preparing the recovery downloader...",
    "No se pudo preparar el descargador de recuperación. Comprueba tu conexión a internet.": "Could not prepare the recovery downloader. Check your internet connection.",
    "No se pudo descargar la recuperación de macOS (código ": "Could not download macOS recovery (code ",
    "La descarga terminó pero no se encontraron los archivos BaseSystem completos en com.apple.recovery.boot.": "The download finished, but complete BaseSystem files were not found in com.apple.recovery.boot.",
    "Descargando recursos del gestor de arranque y kexts...": "Downloading bootloader resources and kexts...",
    "Comprobando compatibilidad...": "Checking compatibility...", "Preparando configuración...": "Preparing configuration...", "Detección USB actualizada.": "USB detection updated.", "Ocurrió un error.": "An error occurred.",
    "Detectando controladores USB...": "Detecting USB controllers...", "Actualizando puertos USB...": "Refreshing USB ports...", "Se usará la configuración USB automática predeterminada.": "The default automatic USB configuration will be used.",
    "Generando EFI...": "Building EFI...", "Copiando...": "Copying...", "Copiado correctamente.": "Copied successfully.", "Error": "Error", "Destino no válido": "Invalid destination",
    "Selecciona una unidad USB/partición EFI, no una carpeta del sistema.": "Select a USB drive/EFI partition, not a system folder.", "¡Alto! - Formato no recomendado": "Stop! - Format not recommended", "Aviso de formato": "Format warning", "Confirmar copia a USB": "Confirm USB copy", "USB listo": "USB ready",
    "No se encontró la carpeta de resultados.": "The results folder could not be found.", "Destino no válido": "Invalid destination", "Aviso sobre el formato del USB": "USB format warning",
    "Detección USB parcial": "Partial USB detection", "Continuar sin mapa USB": "Continue without a USB map", "Usar configuración automática": "Use automatic configuration",
    "Seleccionar Report.json": "Select Report.json", "JSON": "JSON", "Todos": "All files", "Copiando...": "Copying...", "Sin puertos detectados.": "No ports detected.",
    "Seleccionando la configuración automática de hardware...": "Selecting automatic hardware settings...", "Comprobando compatibilidad con macOS...": "Checking macOS compatibility...",
    "Preparando la configuración automática de hardware...": "Preparing automatic hardware configuration...", "Seleccionando SMBIOS...": "Selecting SMBIOS...",
    "Preparando ACPI...": "Preparing ACPI...", "Seleccionando kexts...": "Selecting kexts...",
    "Construyendo la EFI...": "Building the EFI...", "Mapa personalizado de puertos USB instalado y registrado en config.plist.": "Custom USB port map installed and registered in config.plist.", "Recuperación macOS guardada en: ": "macOS Recovery saved to: ", "EFI generada en: ": "EFI generated at: ",
    "Reporte guardado en: ": "Hardware report saved to: ", "Cargando reporte: ": "Loading hardware report: ", "Detectando hardware del sistema...": "Detecting system hardware...",
    "No hay reporte de hardware cargado.": "No hardware report is loaded.", "El reporte de hardware no es válido.": "The hardware report is invalid.",
    "No se pudo leer Report.json.": "Could not read Report.json.",
    "No se encontró la carpeta EFI en el resultado.": "The EFI folder was not found in the results.",
    "La sesión de mapeo USB no está iniciada.": "The USB mapping session is not running.", "No se pudo crear el mapa personalizado de puertos USB.": "The custom USB port map could not be created.",
    "Selecciona la raíz del USB / partición EFI destino": "Select the USB root or destination EFI partition",
    "Se copiará la EFI en:": "The EFI will be copied to:", "AVISO: se eliminará cualquier carpeta 'EFI' y 'com.apple.recovery.boot' existentes en ese destino y se reemplazarán por las nuevas.": "WARNING: any existing 'EFI' and 'com.apple.recovery.boot' folders at the destination will be replaced.",
    "Asegúrate de haber seleccionado el USB/partición EFI correcto. ¿Continuar?": "Make sure you selected the correct USB/EFI partition. Continue?", "¿Quieres continuar de todos modos?": "Do you want to continue anyway?",

    "No hay puertos USB seleccionados/detectados. Se usará la configuración automática predeterminada, que puede no ser óptima y puede superar el límite de puertos de macOS. ¿Continuar sin el mapa personalizado?": "No USB ports are selected or detected. The default automatic configuration will be used; it may not be optimal and may exceed the macOS port limit. Continue without a custom map?",
    "Se conservará la configuración USB predeterminada. Puede no ser óptima; no se añadirá un mapa personalizado. ¿Continuar con esa opción?": "The default USB configuration will be kept. It may not be optimal, and no custom map will be added. Continue with this option?",
    "Reporte cargado correctamente.": "Hardware report loaded successfully.",
    "Aplicando configuración automática de hardware...": "Applying automatic hardware configuration...",
    "Descargando recursos...": "Downloading resources...", "Construyendo EFI...": "Building EFI...",
    "Instalando mapa de puertos USB...": "Installing USB port map...", "EFI construida.": "EFI built.",
    "Preparando descarga de macOS...": "Preparing macOS download...", "Recuperación de macOS lista.": "macOS Recovery ready.",
    "Descargando macOS (recuperación)...": "Downloading macOS (Recovery)...", "Finalizando...": "Finishing...",
    "Actualizando la detección; conecta o mueve el dispositivo de prueba y espera unos segundos...": "Updating detection; connect or move the test device and wait a few seconds...",
    "Detectando controladores y puertos USB...": "Detecting USB controllers and ports...",
    "Falta una dependencia de Windows; los nombres de dispositivos y los puertos compañeros pueden detectarse de forma incompleta.": "A Windows dependency is missing; device names and companion ports may be detected incompletely.",
    "La detección nativa de puertos no está disponible en Linux. Haz el mapeo en Windows/macOS o continúa sin mapa USB.": "Native USB port detection is not available on Linux. Perform the mapping on Windows/macOS or continue without a USB map.",
    "Primero detecta los puertos USB.": "Detect the USB ports first.",
    "No has seleccionado puertos para el mapa USB.": "You have not selected any ports for the USB map.",
    "Agradecimientos": "Acknowledgements", "¡Gracias!": "Thank you!", "Gracias por usar este asistente.": "Thank you for using this assistant.",
    "Gracias a las personas que desarrollan y mantienen OpenCore Simplify, OpenCorePkg (Acidanthera), USBToolBox y OpenCore Legacy Patcher (Dortania), así como a quienes contribuyen con pruebas, documentación y soporte.": "With thanks to the developers and maintainers of OpenCore Simplify, OpenCorePkg (Acidanthera), USBToolBox, and OpenCore Legacy Patcher (Dortania), and to everyone contributing testing, documentation, and support.",
    "Este asistente es independiente y no está afiliado ni respaldado por Apple. Apple y macOS son marcas de Apple Inc.": "This assistant is independent and is not affiliated with or endorsed by Apple. Apple and macOS are trademarks of Apple Inc.",
}

OTHER_TRANSLATIONS = {
    "Français": {
        "OK": "OK", "Cancelar": "Annuler", "Sí": "Oui", "No": "Non",
        "Ver detalles": "Afficher les détails", "Ocultar detalles": "Masquer les détails",
        "Bienvenida": "Bienvenue", "Idioma": "Langue", "Términos": "Conditions",
        "Detección": "Détection", "Analizando": "Analyse", "Resumen": "Résumé",
        "Compatibilidad": "Compatibilité", "Configuración": "Configuration",
        "Mapa USB": "Mappage USB", "Generar EFI": "Créer l’EFI",
        "Finalizado": "Terminé", "Atrás": "Retour", "Continuar": "Continuer",
        "Finalizar": "Terminer", "Selecciona el idioma de la interfaz.": "Sélectionnez la langue de l’interface.",
        "Asistente macOS": "Assistant macOS", "Bienvenido.": "Bienvenue.",
        "Pulsa Continuar para empezar.": "Cliquez sur Continuer pour commencer.",
        "Términos y avisos importantes": "Conditions et avis importants",
        "Lee esto antes de continuar.": "Veuillez lire ceci avant de continuer.",
        "He leído y acepto continuar bajo mi responsabilidad.": "J’ai lu et j’accepte de continuer sous ma responsabilité.",
        "Detectar tu hardware": "Détecter votre matériel", "Detectar hardware": "Détecter le matériel",
        "Analizando el hardware": "Analyse du matériel", "Esto puede tardar unos segundos. No cierres la ventana.": "Cela peut prendre quelques secondes. Ne fermez pas la fenêtre.",
        "Resumen del hardware": "Résumé du matériel", "Placa base": "Carte mère",
        "Memoria": "Mémoire", "Almacenamiento": "Stockage", "Red": "Réseau",
        "Audio": "Audio", "Firmware": "Micrologiciel", "Versión de macOS": "Version de macOS",
        "Modelo SMBIOS": "Modèle SMBIOS", "Descargar macOS": "Télécharger macOS",
        "Mapeo de puertos USB": "Mappage des ports USB", "Generar EFI": "Créer l’EFI",
        "Progreso y registro:": "Progression et journal :", "Ver en carpeta": "Afficher dans le dossier",
        "Flashear en USB": "Copier sur USB", "Copiar al USB": "Copier sur USB",
        "Agradecimientos": "Remerciements", "¡Gracias!": "Merci !",
        "Gracias por usar este asistente.": "Merci d’utiliser cet assistant.",
    },
    "Deutsch": {
        "OK": "OK", "Cancelar": "Abbrechen", "Sí": "Ja", "No": "Nein",
        "Ver detalles": "Details anzeigen", "Ocultar detalles": "Details ausblenden",
        "Bienvenida": "Willkommen", "Idioma": "Sprache", "Términos": "Bedingungen",
        "Detección": "Erkennung", "Analizando": "Analyse", "Resumen": "Übersicht",
        "Compatibilidad": "Kompatibilität", "Configuración": "Konfiguration",
        "Mapa USB": "USB-Zuordnung", "Generar EFI": "EFI erstellen",
        "Finalizado": "Abgeschlossen", "Atrás": "Zurück", "Continuar": "Weiter",
        "Finalizar": "Fertigstellen", "Selecciona el idioma de la interfaz.": "Wählen Sie die Sprache der Benutzeroberfläche.",
        "Asistente macOS": "macOS-Assistent", "Bienvenido.": "Willkommen.",
        "Pulsa Continuar para empezar.": "Wählen Sie „Weiter“, um zu beginnen.",
        "Términos y avisos importantes": "Bedingungen und wichtige Hinweise",
        "Lee esto antes de continuar.": "Bitte lesen Sie dies, bevor Sie fortfahren.",
        "He leído y acepto continuar bajo mi responsabilidad.": "Ich habe dies gelesen und stimme zu, auf eigene Verantwortung fortzufahren.",
        "Detectar tu hardware": "Hardware erkennen", "Detectar hardware": "Hardware erkennen",
        "Analizando el hardware": "Hardware wird analysiert", "Esto puede tardar unos segundos. No cierres la ventana.": "Dies kann einige Sekunden dauern. Schließen Sie das Fenster nicht.",
        "Resumen del hardware": "Hardwareübersicht", "Placa base": "Mainboard",
        "Memoria": "Arbeitsspeicher", "Almacenamiento": "Speicher", "Red": "Netzwerk",
        "Audio": "Audio", "Firmware": "Firmware", "Versión de macOS": "macOS-Version",
        "Modelo SMBIOS": "SMBIOS-Modell", "Descargar macOS": "macOS laden",
        "Mapeo de puertos USB": "USB-Port-Zuordnung", "Progreso y registro:": "Fortschritt und Protokoll:",
        "Ver en carpeta": "Im Ordner anzeigen", "Flashear en USB": "Auf USB schreiben",
        "Copiar al USB": "Auf USB kopieren", "Agradecimientos": "Danksagungen",
        "¡Gracias!": "Vielen Dank!", "Gracias por usar este asistente.": "Danke, dass Sie diesen Assistenten verwenden.",
    },
    "Italiano": {
        "OK": "OK", "Cancelar": "Annulla", "Sí": "Sì", "No": "No",
        "Ver detalles": "Mostra dettagli", "Ocultar detalles": "Nascondi dettagli",
        "Bienvenida": "Benvenuto", "Idioma": "Lingua", "Términos": "Termini",
        "Detección": "Rilevamento", "Analizando": "Analisi", "Resumen": "Riepilogo",
        "Compatibilidad": "Compatibilità", "Configuración": "Configurazione",
        "Mapa USB": "Mappatura USB", "Generar EFI": "Crea EFI",
        "Finalizado": "Completato", "Atrás": "Indietro", "Continuar": "Continua",
        "Finalizar": "Fine", "Selecciona el idioma de la interfaz.": "Seleziona la lingua dell’interfaccia.",
        "Asistente macOS": "Assistente macOS", "Bienvenido.": "Benvenuto.",
        "Pulsa Continuar para empezar.": "Seleziona Continua per iniziare.",
        "Términos y avisos importantes": "Termini e avvisi importanti",
        "Lee esto antes de continuar.": "Leggi prima di continuare.",
        "He leído y acepto continuar bajo mi responsabilidad.": "Ho letto e accetto di continuare sotto la mia responsabilità.",
        "Detectar tu hardware": "Rileva il tuo hardware", "Detectar hardware": "Rileva hardware",
        "Analizando el hardware": "Analisi dell’hardware", "Esto puede tardar unos segundos. No cierres la ventana.": "L’operazione potrebbe richiedere alcuni secondi. Non chiudere la finestra.",
        "Resumen del hardware": "Riepilogo hardware", "Placa base": "Scheda madre",
        "Memoria": "Memoria", "Almacenamiento": "Archiviazione", "Red": "Rete",
        "Audio": "Audio", "Firmware": "Firmware", "Versión de macOS": "Versione di macOS",
        "Modelo SMBIOS": "Modello SMBIOS", "Descargar macOS": "Scarica macOS",
        "Mapeo de puertos USB": "Mappatura porte USB", "Progreso y registro:": "Avanzamento e registro:",
        "Ver en carpeta": "Mostra nella cartella", "Flashear en USB": "Scrivi su USB",
        "Copiar al USB": "Copia su USB", "Agradecimientos": "Ringraziamenti",
        "¡Gracias!": "Grazie!", "Gracias por usar este asistente.": "Grazie per aver usato questo assistente.",
    },
    "Português": {
        "OK": "OK", "Cancelar": "Cancelar", "Sí": "Sim", "No": "Não",
        "Ver detalles": "Ver detalhes", "Ocultar detalles": "Ocultar detalhes",
        "Bienvenida": "Boas-vindas", "Idioma": "Idioma", "Términos": "Termos",
        "Detección": "Deteção", "Analizando": "A analisar", "Resumen": "Resumo",
        "Compatibilidad": "Compatibilidade", "Configuración": "Configuração",
        "Mapa USB": "Mapeamento USB", "Generar EFI": "Criar EFI",
        "Finalizado": "Concluído", "Atrás": "Voltar", "Continuar": "Continuar",
        "Finalizar": "Concluir", "Selecciona el idioma de la interfaz.": "Selecione o idioma da interface.",
        "Asistente macOS": "Assistente macOS", "Bienvenido.": "Bem-vindo.",
        "Pulsa Continuar para empezar.": "Selecione Continuar para começar.",
        "Términos y avisos importantes": "Termos e avisos importantes",
        "Lee esto antes de continuar.": "Leia antes de continuar.",
        "He leído y acepto continuar bajo mi responsabilidad.": "Li e aceito continuar por minha conta e risco.",
        "Detectar tu hardware": "Detetar o hardware", "Detectar hardware": "Detetar hardware",
        "Analizando el hardware": "A analisar o hardware", "Esto puede tardar unos segundos. No cierres la ventana.": "Isto pode demorar alguns segundos. Não feche a janela.",
        "Resumen del hardware": "Resumo do hardware", "Placa base": "Placa-mãe",
        "Memoria": "Memória", "Almacenamiento": "Armazenamento", "Red": "Rede",
        "Audio": "Áudio", "Firmware": "Firmware", "Versión de macOS": "Versão do macOS",
        "Modelo SMBIOS": "Modelo SMBIOS", "Descargar macOS": "Descarregar macOS",
        "Mapeo de puertos USB": "Mapeamento de portas USB", "Progreso y registro:": "Progresso e registo:",
        "Ver en carpeta": "Mostrar na pasta", "Flashear en USB": "Gravar na USB",
        "Copiar al USB": "Copiar para USB", "Agradecimientos": "Agradecimentos",
        "¡Gracias!": "Obrigado!", "Gracias por usar este asistente.": "Obrigado por utilizar este assistente.",
    },
    "Русский": {
        "OK": "ОК", "Cancelar": "Отмена", "Sí": "Да", "No": "Нет",
        "Ver detalles": "Показать подробности", "Ocultar detalles": "Скрыть подробности",
        "Bienvenida": "Приветствие", "Idioma": "Язык", "Términos": "Условия",
        "Detección": "Обнаружение", "Analizando": "Анализ", "Resumen": "Сводка",
        "Compatibilidad": "Совместимость", "Configuración": "Настройка",
        "Mapa USB": "Карта USB", "Generar EFI": "Создать EFI",
        "Finalizado": "Завершено", "Atrás": "Назад", "Continuar": "Продолжить",
        "Finalizar": "Завершить", "Selecciona el idioma de la interfaz.": "Выберите язык интерфейса.",
        "Asistente macOS": "Ассистент macOS", "Bienvenido.": "Добро пожаловать.",
        "Pulsa Continuar para empezar.": "Нажмите «Продолжить», чтобы начать.",
        "Términos y avisos importantes": "Условия и важные уведомления",
        "Lee esto antes de continuar.": "Прочитайте перед продолжением.",
        "He leído y acepto continuar bajo mi responsabilidad.": "Я прочитал(а) условия и принимаю ответственность за продолжение.",
        "Detectar tu hardware": "Обнаружить оборудование", "Detectar hardware": "Обнаружить оборудование",
        "Analizando el hardware": "Анализ оборудования", "Esto puede tardar unos segundos. No cierres la ventana.": "Это может занять несколько секунд. Не закрывайте окно.",
        "Resumen del hardware": "Сведения об оборудовании", "Placa base": "Материнская плата",
        "Memoria": "Память", "Almacenamiento": "Накопитель", "Red": "Сеть",
        "Audio": "Аудио", "Firmware": "Прошивка", "Versión de macOS": "Версия macOS",
        "Modelo SMBIOS": "Модель SMBIOS", "Descargar macOS": "Загрузить macOS",
        "Mapeo de puertos USB": "Настройка портов USB", "Progreso y registro:": "Ход выполнения и журнал:",
        "Ver en carpeta": "Открыть папку", "Flashear en USB": "Записать на USB",
        "Copiar al USB": "Скопировать на USB", "Agradecimientos": "Благодарности",
        "¡Gracias!": "Спасибо!", "Gracias por usar este asistente.": "Спасибо, что воспользовались ассистентом.",
    },
    "日本語": {
        "OK": "OK", "Cancelar": "キャンセル", "Sí": "はい", "No": "いいえ",
        "Ver detalles": "詳細を表示", "Ocultar detalles": "詳細を隠す",
        "Bienvenida": "ようこそ", "Idioma": "言語", "Términos": "利用規約",
        "Detección": "検出", "Analizando": "解析中", "Resumen": "概要",
        "Compatibilidad": "互換性", "Configuración": "設定", "Mapa USB": "USB マッピング",
        "Generar EFI": "EFI を作成", "Finalizado": "完了", "Atrás": "戻る",
        "Continuar": "続ける", "Finalizar": "終了", "Selecciona el idioma de la interfaz.": "表示言語を選択してください。",
        "Asistente macOS": "macOS アシスタント", "Bienvenido.": "ようこそ。",
        "Pulsa Continuar para empezar.": "「続ける」を選択して開始してください。",
        "Términos y avisos importantes": "利用規約と重要なお知らせ",
        "Lee esto antes de continuar.": "続行する前にお読みください。",
        "He leído y acepto continuar bajo mi responsabilidad.": "内容を読み、自己責任で続行することに同意します。",
        "Detectar tu hardware": "ハードウェアを検出", "Detectar hardware": "ハードウェアを検出",
        "Analizando el hardware": "ハードウェアを解析中", "Esto puede tardar unos segundos. No cierres la ventana.": "数秒かかる場合があります。ウィンドウを閉じないでください。",
        "Resumen del hardware": "ハードウェア概要", "Placa base": "マザーボード",
        "Memoria": "メモリ", "Almacenamiento": "ストレージ", "Red": "ネットワーク",
        "Audio": "オーディオ", "Firmware": "ファームウェア", "Versión de macOS": "macOS バージョン",
        "Modelo SMBIOS": "SMBIOS モデル", "Descargar macOS": "macOS をダウンロード",
        "Mapeo de puertos USB": "USB ポートのマッピング", "Progreso y registro:": "進行状況とログ：",
        "Ver en carpeta": "フォルダで表示", "Flashear en USB": "USB に書き込む",
        "Copiar al USB": "USB にコピー", "Agradecimientos": "謝辞", "¡Gracias!": "ありがとうございます！",
        "Gracias por usar este asistente.": "このアシスタントをご利用いただきありがとうございます。",
    },
    "한국어": {
        "OK": "확인", "Cancelar": "취소", "Sí": "예", "No": "아니요",
        "Ver detalles": "세부 정보 보기", "Ocultar detalles": "세부 정보 숨기기",
        "Bienvenida": "환영", "Idioma": "언어", "Términos": "약관", "Detección": "감지",
        "Analizando": "분석 중", "Resumen": "요약", "Compatibilidad": "호환성",
        "Configuración": "구성", "Mapa USB": "USB 매핑", "Generar EFI": "EFI 생성",
        "Finalizado": "완료", "Atrás": "뒤로", "Continuar": "계속", "Finalizar": "마침",
        "Selecciona el idioma de la interfaz.": "인터페이스 언어를 선택하세요.",
        "Asistente macOS": "macOS 도우미", "Bienvenido.": "환영합니다.",
        "Pulsa Continuar para empezar.": "계속을 눌러 시작하세요.",
        "Términos y avisos importantes": "약관 및 중요 안내", "Lee esto antes de continuar.": "계속하기 전에 읽어 주세요.",
        "He leído y acepto continuar bajo mi responsabilidad.": "내용을 읽었으며 본인 책임으로 계속 진행하는 데 동의합니다.",
        "Detectar tu hardware": "하드웨어 감지", "Detectar hardware": "하드웨어 감지",
        "Analizando el hardware": "하드웨어 분석 중", "Esto puede tardar unos segundos. No cierres la ventana.": "몇 초 정도 걸릴 수 있습니다. 창을 닫지 마세요.",
        "Resumen del hardware": "하드웨어 요약", "Placa base": "메인보드", "Memoria": "메모리",
        "Almacenamiento": "저장 장치", "Red": "네트워크", "Audio": "오디오", "Firmware": "펌웨어",
        "Versión de macOS": "macOS 버전", "Modelo SMBIOS": "SMBIOS 모델",
        "Descargar macOS": "macOS 다운로드", "Mapeo de puertos USB": "USB 포트 매핑",
        "Progreso y registro:": "진행 상황 및 로그:", "Ver en carpeta": "폴더에서 보기",
        "Flashear en USB": "USB에 기록", "Copiar al USB": "USB에 복사",
        "Agradecimientos": "감사의 말", "¡Gracias!": "감사합니다!",
        "Gracias por usar este asistente.": "이 도우미를 사용해 주셔서 감사합니다.",
    },
    "简体中文": {
        "OK": "确定", "Cancelar": "取消", "Sí": "是", "No": "否",
        "Ver detalles": "查看详情", "Ocultar detalles": "隐藏详情",
        "Bienvenida": "欢迎", "Idioma": "语言", "Términos": "条款", "Detección": "检测",
        "Analizando": "正在分析", "Resumen": "摘要", "Compatibilidad": "兼容性",
        "Configuración": "配置", "Mapa USB": "USB 映射", "Generar EFI": "生成 EFI",
        "Finalizado": "已完成", "Atrás": "返回", "Continuar": "继续", "Finalizar": "完成",
        "Selecciona el idioma de la interfaz.": "请选择界面语言。",
        "Asistente macOS": "macOS 助手", "Bienvenido.": "欢迎。",
        "Pulsa Continuar para empezar.": "点击“继续”开始。",
        "Términos y avisos importantes": "条款与重要提示", "Lee esto antes de continuar.": "继续前请阅读。",
        "He leído y acepto continuar bajo mi responsabilidad.": "我已阅读并同意自行承担继续操作的责任。",
        "Detectar tu hardware": "检测硬件", "Detectar hardware": "检测硬件",
        "Analizando el hardware": "正在分析硬件", "Esto puede tardar unos segundos. No cierres la ventana.": "这可能需要几秒钟，请勿关闭窗口。",
        "Resumen del hardware": "硬件摘要", "Placa base": "主板", "Memoria": "内存",
        "Almacenamiento": "存储", "Red": "网络", "Audio": "音频", "Firmware": "固件",
        "Versión de macOS": "macOS 版本", "Modelo SMBIOS": "SMBIOS 机型",
        "Descargar macOS": "下载 macOS", "Mapeo de puertos USB": "USB 端口映射",
        "Progreso y registro:": "进度和日志：", "Ver en carpeta": "在文件夹中显示",
        "Flashear en USB": "写入 USB", "Copiar al USB": "复制到 USB",
        "Agradecimientos": "致谢", "¡Gracias!": "谢谢！", "Gracias por usar este asistente.": "感谢使用此助手。",
    },
    "العربية": {
        "OK": "موافق", "Cancelar": "إلغاء", "Sí": "نعم", "No": "لا",
        "Ver detalles": "عرض التفاصيل", "Ocultar detalles": "إخفاء التفاصيل",
        "Bienvenida": "مرحبًا", "Idioma": "اللغة", "Términos": "الشروط",
        "Detección": "الكشف", "Analizando": "جارٍ التحليل", "Resumen": "الملخص",
        "Compatibilidad": "التوافق", "Configuración": "الإعدادات", "Mapa USB": "تخطيط USB",
        "Generar EFI": "إنشاء EFI", "Finalizado": "اكتمل", "Atrás": "رجوع",
        "Continuar": "متابعة", "Finalizar": "إنهاء", "Selecciona el idioma de la interfaz.": "اختر لغة الواجهة.",
        "Asistente macOS": "مساعد macOS", "Bienvenido.": "مرحبًا.",
        "Pulsa Continuar para empezar.": "اختر «متابعة» للبدء.",
        "Términos y avisos importantes": "الشروط والتنبيهات المهمة", "Lee esto antes de continuar.": "يرجى القراءة قبل المتابعة.",
        "He leído y acepto continuar bajo mi responsabilidad.": "قرأت وأوافق على المتابعة على مسؤوليتي.",
        "Detectar tu hardware": "اكتشاف مكونات جهازك", "Detectar hardware": "اكتشاف المكونات",
        "Analizando el hardware": "جارٍ تحليل مكونات الجهاز", "Esto puede tardar unos segundos. No cierres la ventana.": "قد يستغرق ذلك بضع ثوانٍ. لا تغلق النافذة.",
        "Resumen del hardware": "ملخص مكونات الجهاز", "Placa base": "اللوحة الأم",
        "Memoria": "الذاكرة", "Almacenamiento": "التخزين", "Red": "الشبكة",
        "Audio": "الصوت", "Firmware": "البرنامج الثابت", "Versión de macOS": "إصدار macOS",
        "Modelo SMBIOS": "طراز SMBIOS", "Descargar macOS": "تنزيل macOS",
        "Mapeo de puertos USB": "تخطيط منافذ USB", "Progreso y registro:": "التقدم والسجل:",
        "Ver en carpeta": "عرض في المجلد", "Flashear en USB": "الكتابة إلى USB",
        "Copiar al USB": "نسخ إلى USB", "Agradecimientos": "شكر وتقدير",
        "¡Gracias!": "شكرًا!", "Gracias por usar este asistente.": "شكرًا لاستخدام هذا المساعد.",
    },
    "Türkçe": {
        "OK": "Tamam", "Cancelar": "İptal", "Sí": "Evet", "No": "Hayır",
        "Ver detalles": "Ayrıntıları göster", "Ocultar detalles": "Ayrıntıları gizle",
        "Bienvenida": "Hoş geldiniz", "Idioma": "Dil", "Términos": "Koşullar",
        "Detección": "Algılama", "Analizando": "Analiz ediliyor", "Resumen": "Özet",
        "Compatibilidad": "Uyumluluk", "Configuración": "Yapılandırma", "Mapa USB": "USB eşlemesi",
        "Generar EFI": "EFI oluştur", "Finalizado": "Tamamlandı", "Atrás": "Geri",
        "Continuar": "Devam", "Finalizar": "Bitir", "Selecciona el idioma de la interfaz.": "Arayüz dilini seçin.",
        "Asistente macOS": "macOS Yardımcısı", "Bienvenido.": "Hoş geldiniz.",
        "Pulsa Continuar para empezar.": "Başlamak için Devam'ı seçin.",
        "Términos y avisos importantes": "Koşullar ve önemli uyarılar", "Lee esto antes de continuar.": "Devam etmeden önce okuyun.",
        "He leído y acepto continuar bajo mi responsabilidad.": "Okudum ve kendi sorumluluğumda devam etmeyi kabul ediyorum.",
        "Detectar tu hardware": "Donanımınızı algılayın", "Detectar hardware": "Donanımı algıla",
        "Analizando el hardware": "Donanım analiz ediliyor", "Esto puede tardar unos segundos. No cierres la ventana.": "Bu işlem birkaç saniye sürebilir. Pencereyi kapatmayın.",
        "Resumen del hardware": "Donanım özeti", "Placa base": "Anakart", "Memoria": "Bellek",
        "Almacenamiento": "Depolama", "Red": "Ağ", "Audio": "Ses", "Firmware": "Ürün yazılımı",
        "Versión de macOS": "macOS sürümü", "Modelo SMBIOS": "SMBIOS modeli",
        "Descargar macOS": "macOS'i indir", "Mapeo de puertos USB": "USB bağlantı noktası eşlemesi",
        "Progreso y registro:": "İlerleme ve günlük:", "Ver en carpeta": "Klasörde göster",
        "Flashear en USB": "USB'ye yaz", "Copiar al USB": "USB'ye kopyala",
        "Agradecimientos": "Teşekkürler", "¡Gracias!": "Teşekkürler!",
        "Gracias por usar este asistente.": "Bu yardımcıyı kullandığınız için teşekkürler.",
    },
}

def translate_ui(value):
    if not isinstance(value, str):
        return value
    if UI_LANGUAGE in OTHER_TRANSLATIONS:
        return OTHER_TRANSLATIONS[UI_LANGUAGE].get(value, value)
    if UI_LANGUAGE != "English":
        return value
    exact = EN_TRANSLATIONS.get(value)
    if exact is not None:
        return exact
    # Logs and errors that carry variable data (paths, device names, versions).
    for source, target in (
        ("Reporte guardado en: ", "Hardware report saved to: "),
        ("Cargando reporte: ", "Loading hardware report: "),
        ("macOS recomendado: ", "Recommended macOS: "),
        ("Descargando recuperación de macOS ", "Downloading macOS Recovery "),
        ("Descargando macOS... ", "Downloading macOS... "),
        ("Copiando: ", "Copying: "),
        ("Aviso: no se pudo descargar macOS: ", "Warning: macOS could not be downloaded: "),
        ("Copiado a USB: ", "Copied to USB: "),
        ("  [Aviso] ", "  [Notice] "),
        ("  Aviso ACPI: ", "  ACPI notice: "),
        ("  Aviso parches ACPI: ", "  ACPI patch notice: "),
        ("  Aviso kexts: ", "  Kexts notice: "),
        ("  Aviso SMBIOS opciones: ", "  SMBIOS options notice: "),
        ("Aviso: ", "Warning: "),
        ("No se pudo iniciar el mapeo USB en macOS. El Python elegido debe incluir PyObjC/IOKit. "
         "En macOS la detección es más limitada; si es posible, realiza este paso desde Windows.",
         "Could not start USB mapping on macOS. The selected Python must include PyObjC/IOKit. "
         "Detection is more limited on macOS; if possible, perform this step from Windows."),
        ("No se pudo consultar el mapeo USB en Windows. Comprueba que estás usando Windows de 64 bits, "
         "que el componente de análisis USB está disponible y que WMI funciona.",
         "Could not query USB mapping on Windows. Check that you are using 64-bit Windows, "
         "that the USB analysis component is available, and that WMI works."),
        ("No se pudo iniciar el mapeo USB: ", "Could not start USB mapping: "),
    ):
        if value.startswith(source):
            return target + value[len(source):]
    # Translate common fragments in hardware-derived text without changing device names.
    translated = value
    for source, target in (
        ("Soporte nativo:", "Native support:"), ("Soportado nativo:", "Supported natively:"), ("Soportado:", "Supported:"),
        ("Con OCLP:", "With legacy patches:"), ("Nativo:", "Native:"), ("Compatibilidad no determinada", "Compatibility unknown"),
        ("No compatible / sin soporte", "Unsupported / no support"), ("Compatibilidad no confirmada", "Compatibility not confirmed"),
        ("Soportado: ", "Supported: "), ("No detectada", "Not detected"),
        ("No detectado", "Not detected"), (" · Secure Boot:", " · Secure Boot:"),
        ("núcleos", "cores"), ("Puerto ", "Port "), ("Detectado: ", "Detected: "),
        (" · Tipo sugerido: ", " · Suggested type: "), ("seleccionados", "selected"),
        (" no aparece como compatible. macOS podría arrancar sin aceleración gráfica o no arrancar.", " is not listed as supported. macOS may boot without graphics acceleration or may not boot at all."),
        (" está marcado como incompatible. macOS no podrá instalarse en discos conectados a este controlador.", " is marked as incompatible. macOS cannot be installed on drives connected to this controller."),
        ("Tipo de firmware detectado: ", "Detected firmware type: "),
        (". El arranque funciona mejor en sistemas UEFI. Revisa la configuración de tu BIOS/UEFI.", ". Booting works best on UEFI systems. Check your BIOS/UEFI settings."),
        ("¡Alto! La memoria no está correctamente formateada para alojar macOS", "Stop! The USB drive is not formatted correctly for macOS"),
        ("El destino detectado usa '", "The detected destination uses '"), ("El destino usa '", "The destination uses '"),
        ("Se copiará la EFI en:", "The EFI will be copied to:"),
        ("AVISO: se eliminará cualquier carpeta 'EFI' y 'com.apple.recovery.boot' existentes en ese destino y se reemplazarán por las nuevas.", "WARNING: any existing 'EFI' and 'com.apple.recovery.boot' folders at the destination will be replaced."),
        ("Asegúrate de haber seleccionado el USB/partición EFI correcto. ¿Continuar?", "Make sure you selected the correct USB/EFI partition. Continue?"),
        ("EFI copiada correctamente en:", "EFI copied successfully to:"),
        ("Para un USB de arranque de macOS, ", "For a bootable macOS USB, "),
        ("Para un USB/EFI arrancable por UEFI usa FAT32 (vfat). ", "For a UEFI-bootable USB/EFI, use FAT32 (vfat). "),
        ("Para arrancar desde la EFI en la mayoría de equipos, la partición EFI/USB debe estar en FAT32. ", "To boot from the EFI on most systems, the EFI/USB partition must use FAT32. "),
        ("ExFAT puede funcionar para copiar archivos, pero para arranque UEFI lo más compatible es FAT32 (MS-DOS/FAT). ", "ExFAT may work for file storage, but FAT32 (MS-DOS/FAT) is the most compatible choice for UEFI boot. "),
        ("Puede funcionar para copiar archivos, pero el arranque UEFI más compatible es FAT32. ", "It may work for file storage, but FAT32 is the most compatible option for UEFI boot. "),
        ("Si tu equipo no arranca desde este USB, ", "If your system does not boot from this USB, "),
        ("¿Quieres continuar de todos modos?", "Do you want to continue anyway?"),
        ("formatea la unidad como MS-DOS (FAT32) con esquema GUID (GPT)", "format the drive as MS-DOS (FAT32) with a GUID (GPT) partition scheme"),
        ("usando Utilidad de Discos (macOS)", "using Disk Utility (macOS)"), ("Luego vuelve a copiar la EFI.", "Then copy the EFI again."),
        ("No compatible", "Unsupported"), ("Advertencia", "Warning"),
    ):
        translated = translated.replace(source, target)
    return translated


def sanitize_visible_text(value):
    """Hide upstream project names from routine UI logs/messages.

    The final Acknowledgements card intentionally uses the real project names.
    """
    if not isinstance(value, str):
        return value
    english = UI_LANGUAGE == "English"
    replacements = [
        ("OpenCore Legacy Patcher (OCLP)", "post-installation patches" if english else "parches posteriores a la instalación"),
        ("OpenCore Legacy Patcher", "post-installation patches" if english else "parches posteriores a la instalación"),
        ("opencore-legacy-patcher", "post-installation patches" if english else "parches posteriores a la instalación"),
        ("OpenCore Simplify", "macOS Assistant" if english else "Asistente macOS"),
        ("OpCore Simplify", "macOS Assistant" if english else "Asistente macOS"),
        ("OpCore-Simplify-GUI.py", "assistant.py" if english else "asistente.py"),
        ("OpCore-Simplify.py", "builder.py" if english else "constructor.py"),
        ("OpCore-Simplify", "Asistente" if english else "Asistente"),
        ("OpCore", "Asistente"),
        ("OpenCorePkg", "bootloader resources" if english else "recursos del gestor de arranque"),
        ("opencorepkg", "bootloader resources" if english else "recursos del gestor de arranque"),
        ("USBToolBox.kext", "USB map kext" if english else "kext de mapa USB"),
        ("USBToolBox", "USB mapping" if english else "mapeo USB"),
        ("usbtoolbox", "USB mapping" if english else "mapeo USB"),
        ("Hardware Sniffer", "full hardware report" if english else "informe completo del hardware"),
        ("hardware-sniffer", "full hardware report" if english else "informe completo del hardware"),
        ("Acidanthera", "the community" if english else "la comunidad"),
        ("acidanthera", "the community" if english else "la comunidad"),
        ("Dortania", "the community" if english else "la comunidad"),
        ("dortania", "the community" if english else "la comunidad"),
        ("OpenCore", "bootloader" if english else "gestor de arranque"),
        ("opencore", "bootloader" if english else "gestor de arranque"),
        ("OCLP", "post-installation patches" if english else "parches posteriores a la instalación"),
        ("macrecovery.py", "recovery downloader" if english else "descargador de recuperación"),
        ("macrecovery", "recovery downloader" if english else "descargador de recuperación"),
    ]
    cleaned = value
    for source, target in replacements:
        cleaned = cleaned.replace(source, target)
    return cleaned


class _SanitizedStream:
    """Console stream wrapper so backend prints never expose project names."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        try:
            text = sanitize_visible_text(text)
        except Exception:
            pass
        try:
            return self._stream.write(text)
        except Exception:
            return len(text) if isinstance(text, str) else 0

    def flush(self):
        try:
            self._stream.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._stream, name)


def install_console_filter():
    if sys.stdout is not None and not isinstance(sys.stdout, _SanitizedStream):
        sys.stdout = _SanitizedStream(sys.stdout)
    if sys.stderr is not None and not isinstance(sys.stderr, _SanitizedStream):
        sys.stderr = _SanitizedStream(sys.stderr)


_original_tk_label = tk.Label
def _translated_label(master=None, *args, **kwargs):
    if isinstance(kwargs.get("text"), str):
        kwargs["text"] = translate_ui(kwargs["text"])
    return _original_tk_label(master, *args, **kwargs)
tk.Label = _translated_label

def _round_native_dialog_corners(dialog, radius=14):
    """Clip a borderless Tk dialog to rounded corners where the OS permits it."""
    if sys.platform != "darwin":
        return
    try:
        objc_path = ctypes.util.find_library("objc")
        if not objc_path:
            return
        objc = ctypes.cdll.LoadLibrary(objc_path)
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]

        def send0(receiver, selector):
            fn = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(
                ("objc_msgSend", objc)
            )
            return fn(receiver, objc.sel_registerName(selector.encode("ascii")))

        def send_bool(receiver, selector, value):
            fn = ctypes.CFUNCTYPE(
                None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool
            )(("objc_msgSend", objc))
            fn(receiver, objc.sel_registerName(selector.encode("ascii")), value)

        def send_ptr(receiver, selector, value):
            fn = ctypes.CFUNCTYPE(
                None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
            )(("objc_msgSend", objc))
            fn(receiver, objc.sel_registerName(selector.encode("ascii")), value)

        def send_float(receiver, selector, value):
            fn = ctypes.CFUNCTYPE(
                None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_double
            )(("objc_msgSend", objc))
            fn(receiver, objc.sel_registerName(selector.encode("ascii")), value)

        view = ctypes.c_void_p(dialog.winfo_id())
        window = send0(view, "window")
        if not window:
            return
        color_class = objc.objc_getClass(b"NSColor")
        clear = send0(color_class, "clearColor")
        send_bool(window, "setOpaque:", False)
        send_ptr(window, "setBackgroundColor:", clear)
        content = send0(window, "contentView")
        send_bool(content, "setWantsLayer:", True)
        layer = send0(content, "layer")
        if layer:
            send_float(layer, "setCornerRadius:", float(radius))
            send_bool(layer, "setMasksToBounds:", True)
            clear_cg = send0(clear, "CGColor")
            if clear_cg:
                send_ptr(layer, "setBackgroundColor:", clear_cg)
        # Use macOS's native backdrop material for true Gaussian/vibrancy blur.
        try:
            import AppKit
            import objc
            native_view = objc.objc_object(c_void_p=ctypes.c_void_p(dialog.winfo_id()))
            native_window = native_view.window()
            native_content = native_window.contentView()
            effect = AppKit.NSVisualEffectView.alloc().initWithFrame_(
                native_content.bounds()
            )
            effect.setMaterial_(AppKit.NSVisualEffectMaterialPopover)
            effect.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
            effect.setState_(AppKit.NSVisualEffectStateActive)
            effect.setAutoresizingMask_(
                AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable
            )
            native_content.addSubview_positioned_relative_(
                effect, AppKit.NSWindowBelow, None
            )
            native_window.setOpaque_(False)
            native_window.setBackgroundColor_(AppKit.NSColor.clearColor())
            dialog._native_visual_effect = effect
        except Exception:
            pass
    except Exception:
        # Keep dialogs usable on Tk builds where the native Cocoa view is not exposed.
        return


def _apply_dialog_backdrop_effect(dialog):
    """Request native acrylic/blur when the desktop compositor supports it."""
    try:
        if platform.system() == "Windows":
            import ctypes.wintypes as wintypes
            hwnd = wintypes.HWND(dialog.winfo_id())
            applied = False
            try:
                dwm = ctypes.windll.dwmapi
                backdrop = ctypes.c_int(3)  # DWMSBT_TRANSIENTWINDOW (Windows 11)
                applied = dwm.DwmSetWindowAttribute(
                    hwnd, 38, ctypes.byref(backdrop), ctypes.sizeof(backdrop)
                ) == 0
            except Exception:
                pass
            if not applied:
                class AccentPolicy(ctypes.Structure):
                    _fields_ = [
                        ("state", ctypes.c_int),
                        ("flags", ctypes.c_int),
                        ("gradient_color", ctypes.c_uint32),
                        ("animation_id", ctypes.c_int),
                    ]

                class CompositionData(ctypes.Structure):
                    _fields_ = [
                        ("attribute", ctypes.c_int),
                        ("data", ctypes.POINTER(AccentPolicy)),
                        ("size", ctypes.c_size_t),
                    ]

                accent = AccentPolicy(4, 2, 0xCCF5F5F7, 0)
                data = CompositionData(
                    19, ctypes.pointer(accent), ctypes.sizeof(accent)
                )
                ctypes.windll.user32.SetWindowCompositionAttribute(
                    hwnd, ctypes.byref(data)
                )
        elif platform.system() == "Linux":
            # KWin recognizes this X11 hint; other compositors safely ignore it.
            x11_path = ctypes.util.find_library("X11")
            if not x11_path:
                return
            x11 = ctypes.cdll.LoadLibrary(x11_path)
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            display = x11.XOpenDisplay(None)
            if not display:
                return
            x11.XInternAtom.restype = ctypes.c_ulong
            x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            x11.XChangeProperty.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
                ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_ubyte),
                ctypes.c_int,
            ]
            x11.XChangeProperty.restype = ctypes.c_int
            blur_atom = x11.XInternAtom(
                display, b"_KDE_NET_WM_BLUR_BEHIND_REGION", 0
            )
            cardinal = x11.XInternAtom(display, b"CARDINAL", 0)
            x11.XChangeProperty(
                display, ctypes.c_ulong(dialog.winfo_id()), blur_atom, cardinal,
                32, 0, None, 0,
            )
            x11.XFlush(display)
            x11.XCloseDisplay(display)
    except Exception:
        # Translucency and dialogs still work if the platform has no blur API.
        return


def _show_styled_dialog(kind, *args, **kwargs):
    """Show a compact macOS-like modal instead of the platform-native dialog."""
    parent = kwargs.pop("parent", None)
    title = kwargs.pop("title", "")
    message = kwargs.pop("message", "")
    if args:
        if len(args) >= 3:
            parent, title, message = args[:3]
        elif len(args) == 2:
            title, message = args
        else:
            message = args[0]
    title = translate_ui(title or {"error": "Error", "warning": "Advertencia",
                                   "info": "Información", "ask": ""}.get(kind, ""))
    message = sanitize_visible_text(translate_ui(str(message)))
    is_usb_partial = (
        kind == "warning"
        and title in ("Detección USB parcial", translate_ui("Detección USB parcial"))
    )
    content_width = 260 if is_usb_partial else 390
    horizontal_pad = 10 if is_usb_partial else 26
    button_top_pad = 48 if is_usb_partial else 22
    parent = parent or tk._default_root
    if parent is None:
        return False if kind == "ask" else "ok"

    app = getattr(parent, "_ui_app", None)
    theme = getattr(app, "theme", None) or (
        DARK if getattr(parent, "_ui_theme_name", "light") == "dark" else LIGHT
    )
    dialog = tk.Toplevel(parent)
    dialog.withdraw()
    dialog.transient(parent)
    dialog.overrideredirect(True)
    dialog.resizable(False, False)
    transparent_key = "#010203"
    dialog_bg = theme["bg"]
    if platform.system() == "Windows":
        dialog_bg = transparent_key
        try:
            dialog.configure(bg=transparent_key)
            dialog.attributes("-transparentcolor", transparent_key)
        except tk.TclError:
            dialog_bg = theme["bg"]
            dialog.configure(bg=dialog_bg)
    else:
        dialog.configure(bg=dialog_bg)
    if kind == "warning":
        try:
            dialog.attributes("-alpha", 0.94)
        except tk.TclError:
            pass
    is_question = kind in ("yesno", "okcancel")
    result = {"value": False if is_question else "ok"}

    shell = tk.Canvas(dialog, bg=dialog_bg, highlightthickness=0, bd=0)
    shell.pack(fill="both", expand=True)
    body = tk.Frame(
        shell, bg=theme["bg"], padx=horizontal_pad,
        pady=(16 if is_usb_partial else 22),
    )
    icon = tk.Canvas(body, width=72, height=62, bg=theme["bg"],
                     highlightthickness=0, bd=0)
    icon.grid(row=0, column=0, columnspan=2, sticky="n", pady=(0, 12))
    if kind == "warning":
        alert_path_candidates = (
            os.path.join(SCRIPT_DIR, "Alert.png"),
            os.path.join(APP_DIR, "Alert.png"),
            os.path.join(os.path.dirname(SCRIPT_DIR), "OpCore-Simplify-UI", "Alert.png"),
        )
        alert_path = next((path for path in alert_path_candidates if os.path.isfile(path)), None)
        alert_photo = None
        if alert_path:
            try:
                source = tk.PhotoImage(master=dialog, file=alert_path)
                scale = max(1, int(math.ceil(max(source.width() / 72, source.height() / 62))))
                alert_photo = source.subsample(scale, scale)
                icon._alert_photo = alert_photo
                icon.create_image(36, 31, image=alert_photo, anchor="center")
            except tk.TclError:
                alert_photo = None
        if alert_photo is None:
            icon.create_polygon(36, 2, 70, 53, 69, 59, 3, 59, 2, 53,
                                fill="#E8E8E8", outline="#D5D5D5", width=1,
                                joinstyle="round")
            icon.create_polygon(36, 4, 68, 52, 67, 56, 5, 56, 4, 52,
                                fill="#FFFFFF", outline="#FFFFFF", width=2,
                                joinstyle="round")
            icon.create_polygon(36, 8, 64, 51, 8, 51, fill="#E5AE00",
                                outline="#D99F00", width=1, joinstyle="round")
            icon.create_polygon(36, 11, 61, 49, 11, 49, fill="#FFD60A",
                                outline="#FFE44D", width=1, joinstyle="round")
            icon.create_line(36, 23, 36, 37, fill="#FFFFFF", width=5,
                             capstyle="round")
            icon.create_oval(33.5, 42, 38.5, 47, fill="#FFFFFF", outline="#F4F4F4")
    else:
        symbol = "×" if kind == "error" else "i"
        icon.create_oval(8, 3, 64, 59, fill=theme["accent"], outline="")
        icon.create_text(36, 31, text=symbol, fill="#FFFFFF",
                         font=(UI_DISPLAY_FONT, 28, "bold"))

    text_box = tk.Frame(body, bg=theme["bg"])
    text_box.grid(row=1, column=0, columnspan=2, sticky="ew")
    body.grid_columnconfigure(0, weight=1)
    if title:
        tk.Label(text_box, text=title, bg=theme["bg"], fg=theme["text"],
                 font=(UI_DISPLAY_FONT, 14 if is_usb_partial else 16, "bold"), anchor="center",
                 justify="center", wraplength=content_width).pack(fill="x", pady=(1, 8))
    tk.Label(text_box, text=message, bg=theme["bg"], fg=theme["text"],
             font=(UI_FONT, 11 if is_usb_partial else 12), anchor="center", justify="center",
             wraplength=content_width).pack(fill="x")

    buttons = tk.Frame(body, bg=theme["bg"])
    buttons.grid(
        row=2, column=0, columnspan=2, sticky="ew",
        pady=(button_top_pad, 0),
    )

    def finish(value):
        result["value"] = value
        dialog.destroy()

    if is_question:
        cancel_text = translate_ui("No" if kind == "yesno" else "Cancelar")
        yes_text = translate_ui("Sí" if kind == "yesno" else "OK")
        tk.Button(buttons, text=cancel_text, command=lambda: finish(False),
                  bg=theme["secondary_bg"], fg=theme["text"], relief="flat",
                  padx=16, pady=5, font=(UI_FONT, 11)).pack(side="right", padx=(8, 0))
        if app is not None:
            app._make_button(buttons, yes_text, command=lambda: finish(True),
                             font_size=11, compact=True).pack(side="right")
        else:
            tk.Button(buttons, text=yes_text, command=lambda: finish(True),
                      bg=theme["accent"], activebackground=theme["accent_hover"],
                      fg="#FFFFFF", activeforeground="#FFFFFF", relief="flat",
                      padx=18, pady=5, font=(UI_FONT, 11, "bold")).pack(side="right")
    else:
        if app is not None:
            app._make_button(buttons, "OK", command=lambda: finish("ok"),
                             font_size=11 if is_usb_partial else 13,
                             compact=True, width=content_width).pack(fill="x")
        else:
            tk.Button(buttons, text=translate_ui("OK"), command=lambda: finish("ok"),
                      bg=theme["accent"], activebackground=theme["accent_hover"],
                      fg="#FFFFFF", activeforeground="#FFFFFF", relief="flat",
                      padx=20, pady=7, font=(UI_FONT, 13, "bold")).pack(fill="x")
    dialog.protocol("WM_DELETE_WINDOW", lambda: finish(False if is_question else "ok"))
    dialog.bind("<Escape>", lambda _event: finish(False if is_question else "ok"))
    dialog.bind("<Return>", lambda _event: finish(True if is_question else "ok"))
    dialog.bind("<ButtonPress-1>", lambda event: setattr(
        dialog, "_drag_origin", (event.x_root, event.y_root, dialog.winfo_x(), dialog.winfo_y())
    ))
    dialog.bind("<B1-Motion>", lambda event: (
        dialog.geometry(
            f"+{dialog._drag_origin[2] + event.x_root - dialog._drag_origin[0]}"
            f"+{dialog._drag_origin[3] + event.y_root - dialog._drag_origin[1]}"
        ) if hasattr(dialog, "_drag_origin") else None
    ))
    dialog.update_idletasks()
    body_width = body.winfo_reqwidth()
    body_height = body.winfo_reqheight()
    corner_pad = 14
    shell_width = body_width + corner_pad * 2
    shell_height = body_height + corner_pad * 2
    shell.configure(width=shell_width, height=shell_height)
    _canvas_round_rect(
        shell, 1, 1, shell_width - 1, shell_height - 1, corner_pad,
        theme["bg"],
    )
    shell.create_line(
        corner_pad, 1, shell_width - corner_pad, 1, fill=theme["line"], width=1
    )
    shell.create_line(
        corner_pad, shell_height - 1, shell_width - corner_pad, shell_height - 1,
        fill=theme["line"], width=1
    )
    shell.create_line(
        1, corner_pad, 1, shell_height - corner_pad, fill=theme["line"], width=1
    )
    shell.create_line(
        shell_width - 1, corner_pad, shell_width - 1, shell_height - corner_pad,
        fill=theme["line"], width=1
    )
    shell.create_window(
        corner_pad, corner_pad, anchor="nw", window=body,
        width=body_width, height=body_height, tags="dialog-body",
    )
    dialog.update_idletasks()
    dialog_width = max(shell_width, dialog.winfo_reqwidth())
    dialog_height = max(shell_height, dialog.winfo_reqheight())
    screen_width = dialog.winfo_screenwidth()
    screen_height = dialog.winfo_screenheight()
    x = max(0, (screen_width - dialog_width) // 2)
    y = max(0, (screen_height - dialog_height) // 2)
    dialog.geometry(f"{dialog_width}x{dialog_height}+{x}+{y}")
    dialog.deiconify()
    try:
        dialog.wait_visibility()
    except tk.TclError:
        pass
    dialog.update_idletasks()
    actual_width = max(dialog_width, dialog.winfo_width())
    actual_height = max(dialog_height, dialog.winfo_height())
    x = max(0, (screen_width - actual_width) // 2)
    y = max(0, (screen_height - actual_height) // 2)
    dialog.geometry(f"{actual_width}x{actual_height}+{x}+{y}")
    dialog.lift()
    _round_native_dialog_corners(dialog, corner_pad)
    _apply_dialog_backdrop_effect(dialog)

    def recenter_dialog():
        try:
            if not dialog.winfo_exists() or not parent.winfo_exists():
                return
            dialog.update_idletasks()
            parent.update_idletasks()
            current_width = max(dialog_width, dialog.winfo_width())
            current_height = max(dialog_height, dialog.winfo_height())
            center_x = parent.winfo_rootx() + parent.winfo_width() // 2
            center_y = parent.winfo_rooty() + parent.winfo_height() // 2
            dialog.geometry(
                f"{current_width}x{current_height}+"
                f"{max(0, center_x - current_width // 2)}+"
                f"{max(0, center_y - current_height // 2)}"
            )
            dialog.lift()
        except tk.TclError:
            return

    dialog.after(40, recenter_dialog)
    dialog.after(140, recenter_dialog)
    try:
        dialog.attributes("-topmost", True)
    except tk.TclError:
        pass
    dialog.grab_set()
    dialog.focus_force()
    dialog.after_idle(dialog.lift)
    parent.wait_window(dialog)
    return result["value"]


messagebox.showerror = lambda *a, **k: _show_styled_dialog("error", *a, **k)
messagebox.showwarning = lambda *a, **k: _show_styled_dialog("warning", *a, **k)
messagebox.showinfo = lambda *a, **k: _show_styled_dialog("info", *a, **k)
messagebox.askyesno = lambda *a, **k: _show_styled_dialog("yesno", *a, **k)
messagebox.askokcancel = lambda *a, **k: _show_styled_dialog("okcancel", *a, **k)

# Palette (macOS-like, light/dark aware-ish simple)
LIGHT = {
    "bg": "#F5F5F7",
    "card": "#FFFFFF",
    "text": "#1D1D1F",
    "muted": "#6E6E73",
    "line": "#D2D2D7",
    "accent": "#0071E3",
    "accent_hover": "#0077ED",
    "accent_text": "#FFFFFF",
    "secondary_bg": "#E8E8ED",
    "danger": "#D70015",
    "success": "#248A3D",
    "secondary_hover": "#DCDCE1",
}
DARK = {
    "bg": "#1E1E1E",
    "card": "#2C2C2E",
    "text": "#F5F5F7",
    "muted": "#A1A1A6",
    "line": "#3A3A3C",
    "accent": "#0A84FF",
    "accent_hover": "#409CFF",
    "accent_text": "#FFFFFF",
    "secondary_bg": "#3A3A3C",
    "danger": "#FF453A",
    "success": "#32D74B",
    "secondary_hover": "#48484A",
}

# Fixed window size: midpoint between the old 900x640 and 680x520 layouts.
# The 900x640-style 24 px gutters are kept so the smaller window still looks
# like the roomy layout instead of the compact 680x520 one.
WINDOW_WIDTH = 790
WINDOW_HEIGHT = 610
WINDOW_GEOMETRY = f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}"
WINDOW_PADX = 24


# Embedded icons: Apple silhouette for the welcome/build pages (recolored per
# theme so it stays visible on light and dark backgrounds), and the language
# globe, terms raised hand and hardware CPU chip rendered from the supplied
# SVGs in the same blue as the UI (light #0071E3, dark #0A84FF). The globe,
# hand and CPU PNGs are pre-composited onto the exact page background so they
# have no fringe or border; vector fallbacks are included.
GLOBE_ICON_PNG = {
    "light": {
        78: (
            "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"
        ),
        96: (
            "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"
        ),
    },
    "dark": {
        78: (
            "iVBORw0KGgoAAAANSUhEUgAAAE4AAABOCAIAAAAByLdKAAAVi0lEQVR42u1ce5RdVXn/9uM87nverySTSTJ5h4QkDgQQCCgspGBq"
            "aysUW9Eq/NUl+KBFcS3f1YpKdVGLVqtddAmCVQqUAmKIECAxIYQBMjNJJplM5j135r7vuefsvb/+cc4992a4c+cShmorZ901a2Wd"
            "ffbZ3/5ev+/37RPS2dkJfxgXhT+Y621R3xb1bVH/b1x8MScjDAAApfsvNOqUWS8aN8iGtTK2UtatUmYDMgMI8YaLPM3PsMQxlhxk"
            "M/18po9aM6SQrDjbIqxucZINYUAIKAEAKtQmGtc7HRc5be8QLVtLY1DSQgIASG6aAKpgMwBRZsMZGz95SBv/rTayl8eP0NwEAADl"
            "gLgoAi+GqJS7QorWbXbn5fbSS0TzljlDWGpImfV8pk8F22S0EwBY6iTNx0VdNy0kZHT5XGObPKSffkY/9Ws+eaj8Fb97rYrWbdba"
            "6+zOy1SwBQC8ZREChBE7Ra0EUq7CHSw1hFpIBZoAgObjxMnI8BKamyRKqEAjaiFACYiebAA0O64P7zb77uOTL/3utYp6OLf91kL3"
            "+1SgEQBAOQDEXSgA0Pw0KIF6BLUQALDZo2jUqWAzANDcFCnMyvo1AECcLCkkgWrureJmIVDNncQ4/kjw4LdKbnxWF4vFYmcVfhAA"
            "CquuTV35fWfZTtSCoASgBKoBoQBA7JQ2cRAIUdHlwHRQAgilThqo5opNnCwBhUYdKAHcRC1IcxN8ZgCNGDADCAXCQDmAiHpYtJxr"
            "r7qGZsd44lj5At5iUSkHlGjW5867PbvjM6hHPSVQDoSBEny6N/DKj0LPfV40n+MseSegBFRAOc2M6qd/I2NdqEcAgBQS+vAeFWpH"
            "PQJKACEYaNRHn4vs/jjLTaMRU4FGoBwIdbcJjZi96hrUI9rUYSLyZyHtGxSVMEAp67rTO79dWHVNydgoBwBt5NngS3eHn71Dmzho"
            "bf6YtelGAABCgVA2OxB74mN8qtdadx3wAAAQaYefvcM4/rDTcQEGmlxbEE0baT4efOlus/9nNDeJWkBFlvnSukFBNG/WJg9Ra+aN"
            "SvtGtYqi5dz0u+4Wzef4rwdCWXo4tP9r4Re+yqd7AcDpuCBz8d8DoDuAJY5Hn7iJJY7J+jX2iqtQC7oWrg/v1qYO6yN7nWWXolHn"
            "7ppo69HG9rH0aT7daww+yrITomEdGjF/W1Wsy1lykRZ/hWZG3xqtEgaA9rKd6cvvUtFOQOnHHrPv/vDez+qnf+MaKlIt/e5/UqE2"
            "z2mdbPTJm/jMETfl2quu9UQVWfPYQzQ3Ra04n+q1u9/r+Tnlsn61OfBzIJRIm0+9rA/vQT0iG9d7NoISA01252V8po+lTtWuW1q7"
            "fzptPZlLvqZC7TQ/7d8JPf/F8LOfYYlB31et9deLpo1+ygke+CaffMmNpQBkzv65kUybOBg88E3/EdGy1Vr7Z6AEEAaEscSxyJ7b"
            "Qi98pWhYSPPTKtiavuQfnNbt5Zu+GKIqIeu6M5d+AwiluQkVaGLpYZYcjD7xsUDvD0spHiXyoHXOR30H1sZeMAcedBdYxSkAwOx/"
            "QBs/4EOF/OabkBmAsigJBl7+fvTJm1nqJMuMqEATzU0AZZlL75SxlTWiC1pj8sxc/BUZW4E86AIAGe1CLaKCbSrYAkqAEsgDAGBt"
            "+KCMLPNUJm3z1X8jhaSHZuedHYEwUkiYr/7YX7SMdlrrbwAA5AF3fhVsVcFW1CIutFKBJuQBWbcyc/FX3ey1OKJme/7Wad8BShCR"
            "K2k62Jx555dSV9xjrfuACrYQkUdmFFZeDQBEFoByPvWSPrLXg+xY1Z1QAoA2slebPASUE1kAwgqrrgWqEZFXoTZr3fWpK+/JXPRF"
            "D6h41YIFSjgdF+R6Pr04lU1h1bXWxr8qGhJhmTEZWeobtmjdlmndxqde1k/vodlJDDQBADIDAPShX5FCwrNJQuY1YfcW5dSa0Yee"
            "dNp63Mcx0Git+4AKtdvLdoqmTeVZDQBYZhSZ4QaR/KYP87F9xonH3pSoaNRlz7/dL6lUsCX8zO2yfnV+00fOAPrNm0XzZuJkgTCW"
            "PEGkRQpJfejJEh5WAgCIckpOiwjKmTNAH/qV3Xk5GnXITRVsy57/Gc843TFFOQO9/8Jmj2Yu+bq/sNyOO/TR56ojR169Xsltv1WF"
            "l/g7ag48YPb/DJTQh57KnnebaNzovV45AMRdlowsJagAVfK9D9LMOEsco7lJas3QzKiMdbkaAwDkpt15maxfrUIdyqxXwRZZv1qF"
            "2pAHgDAkxAvaZWAYlODxV0P7v66N7AWqOe07Cqvf5y5MRpbmtt8Seu4LVWqgeeA+YYBStGxNvufHHkylnKWHo4/ewFJD/l4UVlxt"
            "bbhBNKwvpfi35iKFJJ85Yr52rzH4X37tKqNdyWt+qsId7vKINRt77EN86rC7+JohBKEAmNv+CdH2Dt/2gvu/po/sLaVsVHy23xx4"
            "UJvupXbaxejItFK8dQsAREAFgD54el1AQkAFqLzB/hjl0EKCJU8ag48ED30neOBbfHagZP+E0cIsEZa97BIAAoCgBYGAPvQrd/G1"
            "iUo5oBTNm3M9n0Ae9LL8+P7QgW8RJeduGOUsdVIfflo0bZSxFUAYteI0NwmUAw8AYS4G9n4V97T0Y0AosVMsfdqN4UQWtNG94b2f"
            "Y+lhoBxQnZGNCWOpk6KtR0U7ARUQqkId2uhempt43eD5fFUJALC7rlRmIyjhRnyz7z5ip4HyufulBBAmo8vt5Vd41aYS5mv36sNP"
            "q0CTinTKcAcGGlWoVelRNBtkZKlPGrH0MLFmaSFJc5MkH2eZEZoepvkpe9ll+c03oRZCLWQvf7d8+QcsdaqCBxJCCkmz/37RvAW5"
            "CUqoQKPddRWffqWiu1YOSyrYai+9tKT6xDFj8NF5PR4lmnUq2Oz6DBoxbfwAn36lXPPIAwDEaevJ7LzT5ZNofib87Of45EsASES+"
            "fGbUoznX+ZVQwVY06gBPVFYJYcaxh/KbPuJlIwB76cXmaz+hualaIYRoXC+aN/t5zDj2EChRBQbI2MqyzJ7n070ufPXXROw0sVO0"
            "MFuyK5TEmiV2itjpkpyEAWF86mUi8mWTr6gOWo1jD5X8ruVc0bixZrREmLPkneXRzzj2n9V5SlG/pmQCyZPEyXrwtdz/AZBqJcRP"
            "irxMOVhHCSiJky3FeQBRv7o6zDIGHyF2ysvVAE7HhRWhKK2IeJ3287zVAGiThzyect4MrMm6klbZbH9loOv/rXhrTrScKU0i61ZV"
            "r11oZpRPHvYX7LSfh3q4JlGV2SgaN/hARD/16wUQFdU8mEEIALDkiTefSFnqpD+hCi9Bqlcfrw/v9hcsGzcqo74mUUXjhmJ5CQCg"
            "jT63UMnAZKi9fI8Xob+SGSltfagd6AJliT7ybGnrmS6aNtQkqmxYW7qdj9Ps2EJa1dEs7SIrW+XZazVTeqkKNC6oVZoZIYVESYSy"
            "2FFVVNfxUAIAmx1w68nKP8qBMDRj5ZUasWb9W2U/CoTNUQ4WYcPr5yTWjOfGKN30U2nOsh8id91bCc+9a8mrMrrCt3uWGiJOtip/"
            "AN6WE+YGV5qfBpRzkQZKACBOvryyISI3N1AX5/QSox+NmF5hzvKk4WRZashpP999REa7ahIVjajXJsuOESfrtJ9fBYcDoIx1scTx"
            "otwoWrYSa3YuECUUlCOaNiHT/dWL1u2ohYGyM4MwAVRo1rPZo8WeHXFazlVmvYd156t6nSxLHAdmyMjS8gq+WmUTv7EXAKg1g1oY"
            "UC1Al3jbo8qhaeU9UQq54VHkxYxN3MbHvDmTlJUfta2BUrfAaLi3pwat6lFip30a6a270IjhWzAtjx9Rodba0JJfWP2/75oTO+PS"
            "zdSKgyj4Te75+T7qNXxdA/bKTlLBwLipjDq/sqFWAmSl+d3HCfMM2G1So6q2EncZhAGhKtQKStYkKi0kZbRTMZ1mx/WTjxvHH67u"
            "IbKuO7ft4wDKfWXohS/T/PRc7yIUpC2at2TP/zu3Z0ELidC+r7L4a8D0uRaESgWasjvuKMpGgy/+I0scq+axiIXuXXbn5cgDKtzB"
            "0qdr1GrSZf1kdDkadXzq5YV8TpZjYD7TPy/qYDpRwvNP6bD4azz+WuVyJdwhy1A+m+njM33VV5HfdKOfTokVr8lXPRCLEgBkpBN5"
            "sDqEILLgjXfPQph1FdI91YAwZOYZlQ03/Vtz5lQu/HIpG5dYrgohkAdVtNOHECx5siatssRxH0KIxnVAKQhZBUJ4lCRhABIA0Gyo"
            "nO7dRuscB3PxQzmKcNOz2egfMfBeURVCAGWifq2POpjbcV5Qq+WmgkadDC9dgM6TNrFmS2DLrXLe3CXDHeU4nCh7gfGRpeWsJZ/p"
            "r82A40eILE3tLLlooeaVZNnxMjdbBFFVuajZMVALZL4zuARhsRpFpdYsc5khlABgd16+gFaVQ7OjZfxI1yJo1QWxiG5VuKBWvUWi"
            "BAA+3UvdamFBUYmd0sb3+28SzVvK97iSChyWGPTHy/q1lRsz/t+Kt+bUzA3rzogdVduKMrJUNJ3jL4CP7/f4l1poNG3kOX8RqEcK"
            "3bv8QFU5icwOlGvVa7ScyaSV/p5Z7szh0FzGR5WZBk8cnd+iGADYq3a5R0ncBeujz7+BpiOPv8onD3nHaQAKq3aV8xLzBm2vGRMQ"
            "zZt9TqzIDBjITdBCZdieoBZEbpZqneJ40bzFb+0AgGcy8zNbhe5rvb4RYXziRRY/UnN7ijCan9aH94iWrW4alHUrre4/NgcemI8K"
            "ptYszcfd0onIgmjZRjNjKtCIwWYVbFXBZhVsRT0iQ22qWNmgUZfruY1mJ4iTobkJmpui2XGSn6b5aadlG5EFt6dIc1Pl4f31DTRr"
            "7fuL1CwBAP30Hpqfrti2mZeJ008+bq2/wSWykRmFdR8whp4kdrri+1hyUD/xmN11BVANqWZ177LWvL8cQlVIyUx3WrdXMpBBomyQ"
            "NnUyoIR+8nGPUnv9LiOiWW+tvQ6ZAcoBqtHchH7iv+c1vUrtKQTCaG5SRpeL5s1ulaNC7Sw7zqdemnuiBJWsX22t/wtn6cWox5Bp"
            "qEcx0OSxTcoBVF6Hym1SleNYF1SUelMKCEOzXgWagBkgHQKIegSNelpIlJ818Z+31l1XWPvngMr1L+Pof5j9D8zXiavadGzamLr6"
            "XmU2uDQ/zY7HHrmeJUue47T1WJs+7LRuU2WM4Vtx0eyYNnHQ7P2RNnGwnB9OXnOfdxiDcmrFo4/cwGeOvMGmIyBQTrMTKtAkWre7"
            "58HQiKJZr5/6NUEpG9ZmLv1GftstonED6pGiTqjXoVCCKJsIixaSPH5Emzykje0zTjzOkidk3Spgulsqmn336UNPsOQgS5+mXu9L"
            "EVQEEUiReVCOyxbI+jV29y7Rci6f7af5OPJA9sLPi5at/mEe85WfmMd+6bYzag5LZekhePAuu+tKGe1ypyh079LG9qEezvbc5nFc"
            "3hFCDQgQaYO0ibLd6BI8eJc2tu+MbNmy1V5xVfE4Zcbsv/+MLhaA035+bvstKtCkAs1AOXKz2C93gFDkpr38CnvZZaH9XyciX1j5"
            "R4DSo/uSg8FD362Qz2oStcjEhZ7/curKe/zInN/80VIzqniKkqWGtJG9LH2qsPIa0bQJzAZZv0YM79HG9nnhhHJQ4nU9G60UbygH"
            "JUTLVqfjQm9l073G8UdkbIXTcaH0qxbKgfLsjs+y5CDNT6tAk8sEhJ7/UjVmsxZRAUAfejLQ+8P85ptACZC2jC7399LtI5t99+un"
            "nmIz/UB5YcV73HyDzCisuMrof4C6pWOVwzzuLSVUoLH8cVAicPifAUA0rHc6L7fWXecJ7FbI0eU0O+GuJHD4ewt2W6DGzxSCB74p"
            "GtY7Sy9Gs84HQETkAi//wDj6SzdQITeJsIzjD4umTe5CRdM5zrJLjKO/8E72VynBCAOUztJLRdMmN7cBSreViNzkM0f4zBH95GOF"
            "1X+SP+ej7rkQAHAXow8/HTz47ZpiWy2DiLDCz9zOZo8SK0GtOKCkmVGaGWfJE15AppwICwDM1+5l6WE/5eY33+zZWLXZCaBUweb8"
            "lptLx5JSQ+aRf3dfXSxBB2lyiGbHaWYUUFIrTqwEn+kLP3O7xw0siqhAGEsPR57+JEGJPMQSg2jWy7qV6cvuym39G1eHLoIlIh/o"
            "/ZHvgaJxvbXxQwvODgDWxhtFwzq/eR04fA+RtoeKlUBu5rbfktl5p4ytQLOOJQaRh4iyw09/kmZGa2KqaxUVJVDOpw6H93yK5sZl"
            "/WofuOZ6PpXZeadoWFc8+qgZffd5dBTlAJDfcrPTdp63F69rb7gw2+nYkdtys/8In3jRHHgQqObOKevXZHZ+O7f9Vh9Oy/rVxIqH"
            "n/40n36lSnapMa9W5s5Z+rQ+8pxo6/ESN6Fu585e8R5AyWcHiLQISpY8YXfv8rAR5aJ9hz6yl+anVbTLXnl18ehzRj/5OMucFg3r"
            "M++6u4iuBJGFyO5bWGYEUKEetTZ8MPPOr4jWreUxn0+/Gtl9qzb54pmNhcUStYTs49rIb1R0RanbpQTqYWfZpaLtHaAF2UwfSw0B"
            "KTEDaMScpRdrEweIyBXWvB+9A+1W4Mi9KtqZfvf3ZHSZz6GGfvsN4/jDyIPWhr/M9XzaWn896uHyE+X6qaciu29lVSq7xRIVCKOF"
            "hH7qKQAUbed5HC9KAFSRZXbnZU7XFSrYYhx/FLWQbNzg3kKzwV5+JRoxGV5S/ExhFgONue23qnC7108g1Oy73zz6c+ucv85ecEdh"
            "zZ96J81Q+eEqeOi7oRe+RPPxs/hM4ay+symCTLvzXdkdn/XU68OmYouAz/Qps849t+Ud3UudRB50PzuiuUkicjLa5YUilCwxSO2U"
            "qF9bOsmgHI+zB2CzR0MvfFkffvrs29Nn851NcTtZ8oTZfz8QqiKdXrdXOV5Pgekq3EFQkUIKCAVuuuIBDxSBYY44WQw0AqHEydL8"
            "NBgRHyGXf7VDs2OBV/41svsWXkYA/K+JWs6hCX1krzbyLKDCQCOa9Z49owJUqIeBUJqPEyeLWpA6OaC87JMiRC1Ms+PUSWOgCfVY"
            "kStGH2+aR38Rfv4LxuAj5E1/AfhmRXUzBM1N6sO7tbHnaXYcKFWRztKhQqajEaPWDFDGEoNoNvhwn6VPo1lHnayMdnmWXzxvqI0+"
            "Hzjy08CL3zEHHqTWTMUzg29YK4v2PwgUWQJlNsqGtU7HDqetR7RuL2eJaD5OnDQo6eoN9Wj5R51EWHzigDa2Xxvfx2YGPIJzMb5x"
            "XGxR4YyvWF2qURkxWdctG9bJ2EpZt1IFmgAQedD1VaCUZidYcpAlBtnsAJ8dIHaK2JnS3i3Sl6tvgai/39fbn9W/Lerbor4t6u/Z"
            "9T/ypBiMJg/eMgAAAABJRU5ErkJggg=="
        ),
        96: (
            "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"
        ),
    },
}
HAND_ICON_PNG = {
    "light": {
        60: (
            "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"
            "8wAAAABJRU5ErkJggg=="
        ),
    },
    "dark": {
        60: (
            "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"
        ),
    },
}

CPU_ICON_PNG = {
    "light": {
        64: (
            "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAEkklEQVR42u1aXWgcVRQ+Z2bnf7LJ7iZmoX0wmtalsYIaQYIKyaqE"
            "hkjENyu0ICjSKghSEptWq5XaJq2lqaKCT2JLX0TRik3S0gYaxIeaB6nErSlUDZq/3WR3dnZnMnN92GY3XbM7+5NmNmTO0zBn7tzz"
            "3Xt+vnNnUFFUWM9CwToXB4ADwGYAwyG9+VQ40D83MJqdDM6MJbefCD/0UfjsWDJLNXBVDfTPNZ8KD9/QyzQAy8lChMB9R+emYiYA"
            "IMDYm55GH51SRVTS8OGsZgAAsDTc7PbVCJhShWaMh0+GCQAA1MvUH91etGsHVJ2krAcAAnArYqZVk1EzZT0AaAZMRjOqWxGTLF3/"
            "GzMTOtnQMeCy9hMA3VhZpd15f9HM3MkaohsZ1aKZ/RI6xzIyNGCZMfDltWT3D7FIgtiyutU8Htshv/QIVyIA3YBNH8wqGrHRQyQW"
            "J3t9LqqkGIhpxF7rAUCxsmEDBHFa9rQIz25h1sCmwZD+8ai6+gDat7JtjWsBgEIsHIBD5hwAGx2Aa0WOmVgkKa6Wf/AXPycOX4pH"
            "k6XXCjeH+4Piy4/x+SkjSwMA8C5EtALw47j26texGcUsZPoDg8p8eSxD1cnBC0p+APcfnUtd1ErUJ8/LHQE2nwu9dV4p0HoAmF8N"
            "jlQ40ZpRzH3nFYsdKM0fGmvpriauqCHf/Jq8MWuUwCwsALz2OP/+xXix733hQe7g02JxrSBA35V4sUPeeEKwANDdKnZu4/6MGCky"
            "t+tc1PY8c26nW2IRADZXU1tqaess1FRPN9XTABBWCVSAPNnAVPPoFLJ1VMiiSTIVMwnAQqIiXGh82pBZBAS/THlFtADw1S+J179V"
            "koukcta49bNIusc/2SnvbubzudChoXhFWZ/Vox++FLeIAbPCQxatgvhAUGToCrWec+G7z0gWMbDrUf65bdw/URMAFpKkbcn/bJTR"
            "PTVVHCJAnUTJHFpnIY+AHqGCCtm9HtopZOurkP0+bfw1bwJAVKsIFxoKaRKDgLC5mtrud1kA6B9R3xlUKmqNlzPi3qDY0yrmAzBw"
            "tZQPNt9dT/IMFP6hhQB8/1uyhIk+/SlhAUBmcab4Dbg+ZRwaiq/Bbrj/l0azg7ivQ6qTCo3sKg7vhk25ZJObOtFpVch2BNibPd4U"
            "HQqrpHHpRGBF6Q2K7w3HyzmCl1ncH7ToRf/u9aXqABaYhRCAdyEA8FYnv3tbhL0tgllGrqIKWH2EfNHlKt8HKLQzRzmV2AGw+lQi"
            "l1ye0IS1+EADlye0uwLg+Ih6fER1XGgNAUgs8gzaa5/AoJjXhnwAWBqOtEuCfRgEBo+0S/l7dOv/hXQDYjnIQlwjW/syXOPMi+6n"
            "Gm6H+fi0Efw8009ffKXmgbrbhlyZ0HeeXUirQvu8udZIZtHyhME6iBkaPMLKE3B0NrdLP+m+s4t18xlVFgX0CFjOJm/sQiYw6BWp"
            "5XQ3fe2XqfQvJi4K/PLKj/lEKkUc7QGACKe75PoqSmbx7TYx7eUA4BXxWIdcI6BHwL4OefmhbOAeuqdVlFn0V1Gnu2QsL0eg8+ux"
            "A8ABsL7lP3V1i8rIID88AAAAAElFTkSuQmCC"
        ),
        56: (
            "iVBORw0KGgoAAAANSUhEUgAAADgAAAA4CAIAAAAn5KxJAAAEP0lEQVR42u1aW2wUVRj+z9nbzOyw3e7KkpIQEV52MZZISqRemxqJ"
            "lFYgRl9MSOgDSfUBbVASqpAUi0arNQ3pgw+aaAjGRI2UlQa5RCWWQLAFiWsfRNJqg+De2tmZ2dmdOT4sO52tO9vdqTtbzPxPf87s"
            "2fPlv3znO2cGpVIC3A2G4S4xC+gSAXpxKts0GA/2xz4bT2vHRyakB96PNw7ERyYk7fix8XSwP9Y0GL80lTW2IjLWTG0fJb+7ngEA"
            "D4WmX/ej/HjjQPy3qAwAa/22q6/U5wYJgYY3o7NpAgAtax3hXXXmRTTGk5wzIxJZmRuP88o8BwCyCuRQAkA8P/F/W6N2vQcygY8v"
            "iZFbMoEiMZiemQvY3jCH87nnM0R1uk9wOV/RhPzPGUUdLyhBQKGArXMjpf5VuTU6NCq+GuZMDlt/O9u1iaos9dduZs3Pb4lFdYGS"
            "WhQiIZXXqNZ6WpnH7nNUCdwPv2f6zvLGm0lrT6xxPLK6WkAxgr6z1hZqAV1cjc6zKK+8971wm1MMzA2wuPtx2s/gRQEdncz0fssn"
            "RAIAfyR1cbx9ThgaNX4ukGR4d6u76KPhiDQ2nQAAL4XeeJJ5WNPBBUB3f8Fdj8oLrnRzVllMEktMj/FKLK9mdn/JXeuuLw50VqyM"
            "5h9a5WgPOcv88XAkfbESMZqSiG7qDz7FvBZOqcJiQXvmfufLj9LlKl8E5QP1uNChzYwu0F1N1M4NlCQTANhzPHV0TDS5tXduoI5s"
            "ZwEAY0Clu96GgcYo55hvCOmuaxF+VQl/ZELaP5JKigQAkmINhN6x8fTXv6QBoJ7Gb21xd2gopQDonuNcCZ43wSSZSAIAQEKQu4e5"
            "jpCveOoVspSKEunX6EAHu8Zv8zHYx2CXHZkPjnGghmW4YRkOBWyD21jdGm0POdWdpusr7pPLZvPoc42uoR2sRU810aOEQFapWWNl"
            "lTtaxGVHdqwP9NOfxL3hFJeuWfMfHRNzAoN2oHfa3J0bqeJAD5ziK0J58leJKpscThZeRJY2IUN6T/O6QFknulVJAM7fyJy/kalS"
            "dOsopJv6D59lD53hEwIBgKnknNieZ8vZRbVgienL3Xi1DwOAl8I9rfp6tPlexzeddQvy6L4WWiHkNmeklAMs2teiq7Xbgk49HjVy"
            "Cl3B4g86WItHLaBL6KbkwmSWclRLTF2YzP5nQA+cSlmpLzyFGgAaCtjMBxrUX1Q39S820wAQ+UsuSusnIlJcuLNvvfDg3DuXz6+I"
            "aRkAwGWD59dT6glHvcvwMXhr0Fk0lutW2LqadfcCg68YNx1J/Jx/g5HsvUeVZKv6ojGBAICPRlM9/txgRgbvwb9z/voG+48veS0e"
            "/Zd5aaQKLu0lTB2N5zkAYMfgdqKimqjqQHtamZUe7HGhw1vc2pV7NzM+BvsZrL2LQwgOP+32uNBKD95fqIkqIATrmxIL6BK3fwDn"
            "SIjkpzaoGwAAAABJRU5ErkJggg=="
        ),
        48: (
            "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAIAAADYYG7QAAAEHUlEQVR42u2ZW2wUVRiA/zNnZnaHsmBLdQUUubTFLgWyaKBC44uY"
            "oiExhmsMNAFSIIEYAjyqPAjEeOGSkCgPCKISSYEY4aUokRXQGqpJ6dICbVfaQtpC9wKb7mVmzjk+TDN0tzOdXdiBNun/NHvOnHO+"
            "Of/l/P9Z1NcXh+EkHAwzGQXKLRBjsL4mOmVvaM+FmN7Y0KXO3R+eeyDc0KXqjbsvxKbsDW2oiTJmJ1BLLznZkAzG6Oe+mL7SsfpE"
            "a5C09pJj9QmthTL4whcLxuhPDcnWILERSCb9FCoFyvTG9AfKQKXpQzIU3qyjNUia75G0De+IPPrcs80yh1IaOyLklyZZA9LlYkBp"
            "C9KBkyAEpS/gognYcF1kGIdu3CdvHArLxC7LFTHUbc2f+TzOVGWNXap9NJpy/d1qdirTZfJ4jtd088SiUnb3Qb/6WLY2pMnLz+Eb"
            "O/NzuDevfhnujJDH9zI+14HTcsLRoyOrOMQYtPQSmbDOB9Tw7a//ih/+O0FoFgraVC5tLncO7uqMUH+3KmJUVIgH+kxKHKo6GT3d"
            "mBw4bFoB9m9/ZNSer0LtYZrVF0/N567vKNB/lu0L/xdKMer3yxw/rHYZ71DtLdnKbwEAJAEtmipYoly5rcQVpljx/9Yim6qser7z"
            "4OU4tTp8KqYJP1eNswR677uHaYsZ6nRzuWQKtLsyb9fiPMLYmUa5+nTUbJYMo+TQrx1d6VpW5uAQIDRkYBQwCIAEbL97I8DciHP7"
            "a13q9/8mFcLaQsTuhb+9mvi9TREwVM1zzpvMGwOtPhFtD5OnsxO+gOILKABQe1Nu3llgrDKWbQKcG2NCpio78cG44/8kFAKBENHw"
            "7ZO3ioQZE7CA0VqvwxTIO4n3ThoLADXXknYDVb3mXD7bMQJPe61gIPbbkkwgrrDBiXKKynb9GjtwKabSp7ET1aei1aeAQ/DhImnP"
            "kjxjoMN18UxortxWVv34cOiTgQH82W5thZTBkasJU6C3i8Uz/qRlAtons3PNcq5y1ndmiqYqO77K9cniMTKB87fkj2r7Bg/euED6"
            "pi6eeYKGOdi0QDLs+uzdvMoSUcTwSj42BUIIigsxADT1GH/XtgppW4WUExua6OJKCvEIdPvhDkRyHQIsJ7SoXDsiZM7+cK7KRZWm"
            "3J88Zm3fFiTPXmUeN8/baV08Bx43n8X9EAA09ZDrPWramXYnQj4+33+7eGSFSyvwjtYn/ggoAPDmdGHd604t/m6o6a8RPq0c89J4"
            "nJb8z3LzHjfOTmUeNx48xt+t6kArZju0LN0XUDSg6QV45RyHZis6UGWJOMvN2+X2Akb6nuuJnl6i6A8DKwp9iC1AxYV4aakoYrRl"
            "oaQX5Gu8TvdY7kUXt8br1IG2LpREDEtLRbO7RNNqbvS/jlGgJ5T/AQCtn2uzc1R0AAAAAElFTkSuQmCC"
        ),
    },
    "dark": {
        64: (
            "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAEmUlEQVR42u1aW2gcVRj+z9x2d3aa3SaG4BKDVYmKpkSStLoqrdVa"
            "6EvBG0IsFKlQgk8t1ULxFpQ+WFvUoohVkVCwCBVBBFMpirWNabaIERJEm4aWLhiz2dvcdnbO8WGzl8TsnNmdNbtL5jzN7n8u33fO"
            "/5/vP2cGdXV1QTMXBpq8uARcAg4LGwgEnLQ3Orckd3yi9u4DQPzfl0tNeveTqe0faffuYfQkF5sqNak9e1OPndDuepZLzrLJWScA"
            "kLNdCMV2T2DfTQAAQNaffoRNzOQMxBOY3x0BhgcAwEbbSB/SEzmTGbxt4ZlzAAgAGHWudWQAgNTHhQjny6MHAISlzoIJix2L6AGA"
            "4bHYUTRJnTn0AIB97YTzrOkY4Oz4CbB8mQha+j/DASsUZn2piS8xcf8x4ZX7Nw2qd1FiQL/z6fQDrxKhpS6zizJJ6cKw548vq3Uh"
            "hk8/OFwv9ABAhJb0Q8PLV8w+AcL7CSfW18UJJxJeXOtBvFh8k5/y139YBUxG51a15/naExCuneOv/7QasUuwfQJuMucSWOsEuJWj"
            "iPMAAOG81o21uweV/v2ElxxobUqMHPdOnbKUAi+YGQBApg6EUAhkuraltx7F3jY7w8ubDznUacJ55c2HrAnEBi8teosWk358SZg9"
            "a+VCcvgNm+hzUl+TfMFmTextlcOvUVaACNX4A5uY8cx8W1ETfcNOM7ChisyCQsD7+2dK/4FK+/Vc+Ua8dLRCLES578VKB/L99jGF"
            "gHj5PeHqKJZCAIjw/tSj79d9n2kZfQEZCgAw6Rts4gp9F+Ji0xCbBgDiCTbCRslHx5CedIWsiYSMCBL2tQMAEdY1AkQzeAfKpHN3"
            "MEhboBDQup+SHz5CCgfwBijxXV/lhSArnT/snf7CyoWUgYMNhX7ZrYfSv58WAwg1tMsTTCEgTrwD2GhM8MjU/eNv05R4+rRn5jss"
            "tgMgIqyL7zpTd9zBMzvzQfwPMmT6LoT0OKvHG0fI2NQ1V8iaS8jM4O1YCgGAk6NWDUvmli3IUAEIk77BzU9RCKi9Q/KmlxtqjlPb"
            "ThQ3ycgxMfKuJYGNe6sYQ791B2S1Cps8XsVA2j17KASQoYDtI2XR69Z3KwMHV0MKMilKEPsvvM6o83a7M9K1wGS3E0aO+n9+hRID"
            "wuz3rSN9hBUAEPEEYs+NW/QoThxX+g9YX3/TpkAWI8es67R9vjGvA8TmvRBBpg4AYFLuhXyTJ32TJwE52IsJtlPJ4kUTVwPHtAXC"
            "FTKXQPOkEmUlPRSuVK2qzB1C4f+FgNo7pPYOuS60igSQISNTqy8+lNWQoVa7AtjwX3wLZbU6ovePvWl9RrfxvRDDE96/soJxvtjg"
            "WOFny+g+PnqxcKgoPU8Hv36Cjf+VezZC4eT2Dwum1lObUFYv5wLUGwYbQYwNpMfLZKGZZbldoeaytBFlUkXT0hQQ6Qkni7y2hQyZ"
            "KlNyWcnI0eKzOgfYzK9hllHnVq6mxcr5j907C4cf/bHJq8bN9wOA+OsHpW+ZUFZj9AWjow+ZujR+hI/+UgoagMm29zB6XDp/mI3/"
            "6WgS3U+PXQIugeYu/wKM5qksHveBQAAAAABJRU5ErkJggg=="
        ),
        56: (
            "iVBORw0KGgoAAAANSUhEUgAAADgAAAA4CAIAAAAn5KxJAAAEN0lEQVR42u1aXWwUVRQ+987Pzu5OmbZg6ZZksyS2YAKJ2EptgUBs"
            "CD6YGCQg9kl944UYbYT4uxAlJtrwwIMxPsBTA8YXjSZIfbANLH+CgdRUCw9bBYFSOu12dnb+rw+7OzttdtrdWbtbdM7D5ubM3Dlf"
            "zjn3u9+9WRSNRuFxMAyPiflAlwlQo2mTuHdwqjehtu52+rVoj7h/WNw/pEWfd/rV1penehPi3kGjaZO3iMjbYpp58bTe0gUASJtd"
            "eWojAMn6xVeGTCEGANRMsuHM9nwQ9Oi1EcLwAMDcvSD80Fu9jJJAfW7A1gGmbL/F1c8bAAAgOosSAIjT/5/sUdq9KbDyVK/Z0EaK"
            "PbTCzfZY6o4DsXIJo4P2QNpy1P6UY2Kk4HdGA6DEMW50wP5UqT2a2fBGuvujKqeNT8S5kZPlld5cub769TUa13voUVSLVkTl96jD"
            "QteOM/cuLRE0PdIlt79ZwWJyGPN3grl3ZamSSCwoAai/1/9vgdIe5lhcY+bpA1ZwlYd+xPJk8MYXWBErAqo3d8gdfSQgAIDFt7jN"
            "yTxzMLPhde/JodhwIl70ibZ21/QTGwEAqanQL/3M/SvFgUo7+s0VscUzGmqqpIgLTLcC9VZe7kg7+htObysOlLB1ZYVkHlxnx8+V"
            "+LIa21WWGCVMyLX0oaufp7s+tIXFosYmzwZvfFlyZFI6UKRJocufugLlRge4388QigGA9NZjStueKi9t7o+v+eHDuV0AyIKrnpjI"
            "MLODGpAQIW5xfcJfUsLXoj3p594l7AoAyP5W2dTW3eraFwAAqzPhSx+zyR9deHTrJxYfqWHaCMUCxQKAGRCkLUcbHUDnlh6hZVTs"
            "uYenOUD5Cx9QqXGsiFgRkanVQN8bGSxPYHmCEm/x599z7VE2eY5N5nYaaftnyrp9VQYauP0dP/yOT0+10aMIAaLn3RpUMW90Vosg"
            "UwPLcAWqrNuX7o4TJlyrtClte7ICAxlK+OIRbnSgOFB586GyUGrRHmSopb9cBjXRnPxsnytQpKehnAOGHunUI51LRVXqrGvp+Z/f"
            "ljveIqwAAFbdGltsz2+kzGRFfeg+HWce4dk/AQCrqdC1465AmftXhe9fXZRHg7+eIAgTL4c7QPLD4PUTrkp8/Cc3HvVyCsXyQ/78"
            "+z6P+kCX0U2Jsbq9dL4s14zV7f8a0PTmw37pKwZKiWPVR7NAUNfSB0dOAoDZ0Fb0Xl2L7bT3LW7sGyC5ywLlyZeyhx4wNe72t3mW"
            "x/ZdBlan2eRg8fOSOBb87VT5PWoZwZtfuT2cXnXWBsoPH7IlmRrbSSgWAJAh80N9+bIxBaDS3YLf51HHlq2lCoLLKlzCYDU1bwAA"
            "QAyky3lNlPLYvoIgeJkm/aWv2QZAwpeP0ZM3HTJgwmjpRkYmfPEILd4q+LVpvbkTK1N8Ik5Jd7ykxv9PiQ90mds/OjV//IEEqDoA"
            "AAAASUVORK5CYII="
        ),
        48: (
            "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAIAAADYYG7QAAAEAklEQVR42u2ZX2hTVxzHf+ece5MbkzQk3YMmtkszNe0y/zxoi90Q"
            "46BzOIayYXUb3cbEbUxEfRD7LOiLFAe+qAj+QQXpy/4woejs9lKcgmi1mGKrpcNuU5q2ITfJvfec40PsbZvemz/mxink93Q5N+fc"
            "zz3f8/t3g+rr6+FVMgyvmFWBLAZCKLHhx/GOW/LqvfqY9kYk3t4bb+/VaiP6oLx633jHrUT0KACqIBD1hDJLNjPJJ6/aBej53HR4"
            "G/U0UE9DunHbNDeWV+1iki+zdAv1NFQQiGNxep4w8+rElnuBMGAyPSiW9AjBfDMaqHdZ7qB7sX6tBNuAs9mD1L1YCX4AADM0AGrg"
            "XVoTzFmHxAfJ5EPjQ2EYh6h3afyTy4DFSh1dpnq7N5KJB8VKpvmaKkgDAFjUaptKk2xmbnIMMWoJBseEORe94Bl6Lnbysff8Wgu3"
            "Jv55H3X6y/Aypll9erRq6ijPhJzMQD0hjkXmMpY59c7X6UgHIFK8QI6Bs9Ld0wZ3XAHN14iYSiYfZuOZAVDi/WOZ0Ed51k8t/4a5"
            "60p6Y3n5DkOgZEsntHQCgH34N/eV742BlLpoIYUFAEBaSvznBgDPn4fVhc1ckLJT8phSt85UMmngXGrFTj1rmpk49lfN5Y6CezP1"
            "4bmchxlrOnf/5gA5rx923jjCEVFCmxLRrjwRrshAmOee+/fd9qFfARhwnjcwMhWBCkytuDtxBpy+bm6v1UYy4U85FucXDJZbuukz"
            "NfAeMFWKXRKe3DFx+7YTsyueiprqb1X9rQCg1G/wXWg1kQyhl68RmhUVc3fI3fNtOrwViEhr3sziV87Ev/8kU48QVe2D3aZAwtN+"
            "19N+AMi89XGlgaTYJfvQL69jtkcYsFAwWFtgxMYFaX6hPEcyuXm/vPK7EpJ5GZZY3wXru4Azx52TzuuHjIFSka+KoVEXNk+1nSzi"
            "Z2uK8DGcfvsLUyDbaG8mtClvLqQAwMUFSrCt6JKoQINgG7li7vZXf1hw8whgUamLJls65092DJxNRb4EJBRLwzXHvTOGd5x9B22j"
            "14CqJDFqnlw5JxPDAIC9YcNVHLePO24ft8ab5H/JxFC1yLceyPIQUGjBAseTugLx9j+AW9QuIoG6AmUBAQD1BP9/yYR4zPomem5t"
            "L4zHSvg+BADUF9Z84ZwvhNTpl1sOTFfpewAYAKQbt6v+tQAgPu6T7l/Mxt9E9KjeOODkWE50EsZjxATIVDJiNEfzNepA9qGfs1W6"
            "6m/NApGpEfuDn7Ltmw5kG71m9mwL3B7pOnI60+XoLYp+MbujKFH60oDI5LBtpAcxxdF/Sm/IpcFuLD/B8n+SXvtx5ug/hZhie9Rj"
            "9i3R9J2r/3VUgcq0Z4HYa2LjiuqkAAAAAElFTkSuQmCC"
        ),
    },
}

APPLE_LOGO_PNG = {
    "light": {
        58: (
            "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"
        ),
        78: (
            "iVBORw0KGgoAAAANSUhEUgAAAE4AAABOCAYAAACOqiAdAAAKhElEQVR42u1cf4xcVRX+zrlvZks7u9NCk7KzuzO0rC1s0gBuUSHg"
            "GgMBQ4woJgaiEWpq0j9IxPAHRP/QkBjRxIhiTDDVpMZqTCOJKJRoUBJrtM2iUlx+bbvdmXkzlGwt3dmW7e675/jH3Fleh9l2fi7z"
            "Fm4y2ezu5N53v/edc79z7j0XWD2NAJixsTEPAOODdtFm3GfF31JUGwNQ90F/f/9GY3pGmXG9tfqC708/7b4jnRjci6hJMgALAOl0"
            "+hZV3gnorUTYaIyBavA4gA+Aq2EhNpPJ3GAtvg3QrcwEVUBVF0Qsq+rpTj+IFzHTFAA8OJh+RIQeNoZYRERV1f2fAfKI6OQHwIVA"
            "S6fTG1R5HzPfLmJVRG3VwkBl5mHK/a7vZ+AYgKRSqctE6IAxtEPELrpnD4OmAIyqLIrwRKeB63a9QwBoeHi4h9l70hjeISKLAGI1"
            "FIESEQB9pVCYOur+L+9X4BiAnZ9f+I4x3s0h0Go1ISKo4im34nZU23WzqRoANp1OjwL8NRFrL/C8CoBFZEGE91aA7PQb7eqmim8S"
            "EV9EsFtmZlXdVygcf9WBLp32IV28IGzeaoy8FGIaLWOipKqnRIJrfN/3O+3fuplxDADM9jPMHHM+i5YxUSEislZ2+76f72S0EAUf"
            "5yZOH78Q0wAoM3tBEDxcKOR+W/GLK/Zmu1CCyMjISBzA1eWg4F3ABUTEzGyCQB/y/dx3HQnsSj2k16XAaalU2gjQJtUww1QAMszs"
            "qcqMquz2/ex+x7RgxX1JV2oRY3oB9FTi0zLDjEdEKqK/AfQj2ewSaBUfWP2JJOMq6R8KOXKtmpSE/l4lQ5TcwgBVDVR1SlWfVeW9"
            "+fzUYQAYGRmJT0xMyAUWBHLAamisrpUjFbBsgy9Q3IcAaCaTWWMtjZVXV8nF4/Gjk5OT50KALVT3kclkEufOxWLx+EKQSCTO1PhO"
            "GMSuAe68BOPIyEj87Nmz14ngoyJyFUApIo0BmFfFmwBeAuTQpk35f4+PY7FqYrVYSKOjo974+PgiAFx22bbeNWvmb2LGJ1RxHZGm"
            "VbGBiDxVtQDNEqkP0BEiff7cOe/5EyeOvRkapyUGtgu4JRmQSqW2el78PlX9HBFtLQfey0UFClV5GaD9IuaXvn/s9TCDhoeHTTwe"
            "14mJicXKJAcGrriGWXcCuJOI0pX+VbXm9CrDi8hJAE+K0OO+f/w/1c+90sAtsWzjxnT/JZfwNwC9l5nXlUFRDT0YVQlXAPCICEQE"
            "ETmjiv1EsieXy/09PKGRkZH47OyZTwLYTYQ7mNm4/sPmTTXGWPKrRGTcOIsAngiChW8Vi8UZ5yaClQRuyemn0+kvqfKjzNQvIgA0"
            "AIjrXLUrk/eY2bFQXwL0sCq/AUgKwMeYeZubONxE6+0/DKStjCOiUyL6Fd+f/ksz4FGrJj40lHmMme93ZhcAZJrsV0PSg8ImHmKX"
            "Vq3UaHIcS0QeACuiu/L56V80Cp5pEjQCwIODmX2eZ3aKiBuwadCq5YuoqlVVcYAhxLC2uRcAzEx39vYmc7Ozp8fxzpZjR4DzANih"
            "ofQeY7wvujR2rEMrdLvAupD4t8x0ZyKRPFIqnZ4IrextjRwMgGBgIL2L2dwXAi2qTZ3JCjMNdcrHMQDt798y5Hn2CBElVLXjoU0n"
            "MzBExKp4Q0TvcYtE3Skpr0GQxfOCR5lNn4hYRPdwiwNNs0GA24rF6VcaXRyoARO16XT6RoAPOocdZdBIVU8y4+bp6cZBa8THaVl9"
            "08NOJmhEQasIYiHSux1osWYEMNf5Hbn88szVRLhNRBTvwbGqdrGNmY2IfD+bzf7ZgbbYqXwcA0Ashi+E8v+R9WvWyjFrFx9x82o6"
            "+VkPcC5JqLcvk8aOkvQgIvlesVg824jYbQY4BqCp1JWDAG13wHFE2WaslWJPT8+vm8gXNgwcAQBRsJ2I1oYyEVEEDgD+MDk5Odsq"
            "2+oGjhnb3MASUTN189A/oU37EfUK4M1RDqsAGBEJrOUX0abUOdcxKFRxeYtpqPd6UYCqnpyf94rheXUcOECTiHgjotLmzcm3251a"
            "uQhwdEntnH6kiGfHx9vXW53SQj1Ev/VkMjNmpYBzcgQLEa4loXLqHZcCWL+iwKnSHEW3BodQPtXUFwSUaTC50XJ2ZKZdq9F71Gx5"
            "G1Kub5eOq9dUs1FfVN3PT6+UjquMezTCOg4oH6xWIoylUpu34p1txs7KEWZ9LcIBfuWFW2bTw2wfWAngBAAWFhZeF5G3Ko42ouAZ"
            "EREi2plKZa5FORdnOsk4KhaLM0Q0sRoCfSKKM+Nn7qisNut+6qGrKUsS/UfE9xsAgFXVGsM7SqW5nzoScDNma+p8U5pM9q0B+G6H"
            "G0UcvIDZjPb2rl8/O/vWM5UMSiOkqNvGE4nEDMC7iLC2FYp3E3jG8I19fckr161b++zc3NwC3kmzabuA41KpdLavb/0NxvC2iO+r"
            "nme2zHwtkfmUOzuSRZsP3RgAkkz2xYn4s6GKZKwG8IhogAhf7uvb0L9uXfLo3NzpkxezqHonbwEgCIKnrZVTjfqDbpcpzoIoFjO7"
            "jcEDIZ/XMnAKwJSPfurvmXkJzFXSyhOy1gK0rx4/17C5EemeiEcRNYU+EbGIvpLPHz+IOrYPG5m8BUC5XO6gqhxyZ01XC+vcZjX2"
            "1BtRNHOwUAD+ARHRKgKNRWTG2sW9qHOzulHgAgDU27v2SWvlv65yOeqss+7Y1xOFQuEkOnSUFQDMxMTEAhE9sgpYpwCMtXIqFjM/"
            "QgOV1c0AZwFwLnd8v4gcImITYdZZZiZAH5uamjqBBo6ycpNvyfkBfhCI7L6hEJERkXw87v0QDZakm1YoPjv71vFEIjlkDI+qahAx"
            "iSLMzNba+7PZ6UONAsct+gcW6XlIRHwi6viVFe1dENhYK8/5fm4vmiiGawU4AUDF4mszIvgqVuDKivbJD0BVzojw7nqzIe0y1TDr"
            "vFLp9Kt9fckEM98UAZO1zOyJyNd9f/oAmrzcpR1yolI+hMHBzAFj+BZX29WNxyYCZvastb/L57N3ocmSy3bFm0tH4IMgdo+IvEbE"
            "rVxlUSmPDGp8bAtZGcc0+3I87u1Eixe7tFPAMgAZGNjyIWPsXwFKObOtl3mVskpTKf59F6Ll8stKBNPIXkHgSs5PWLs4VigUXu0m"
            "4Co+0w4ODm4n8p51hb+VS/KWveIHoRpVa+08ER0B9AhAOVU9q0prmTEI6HaArmXmuAPRhl7acrfhSJlpWrRW7ygUpv+FNtyI04mQ"
            "yQCw/f2ZqzyPfsVMH64qA19iKBGxOy0JVT0MYJ9I8Eff919frvNU6optxujnAdzLzMPlqx0FNczY9c8QsQdV7b35fH4SbbpGqFOx"
            "pgOvf60xPQ8S6S5mHjzf7ABV+R+AZ4j059ls9rkafVAN3wcA2LRp07p4PH4XwDsB3MDM8WqzFtGjRPhJLjf941C6qC3hYSeD9CUf"
            "smXLlmQQBDep0jWAXgrQKYBfjMXon8eOLV1pAZx//8iF+j2vKiaVumKb58kOEVxJRL1ENKNKL6gu/i2fz79d/TxRaFSHVmz2ym2q"
            "wcrl+qdOTGylAGRgLDTe8+28tsexcAwd6v9d7f/t0fPc+BFgDgAAAABJRU5ErkJggg=="
        ),
        88: (
            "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"
        ),
        92: (
            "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"
        ),
    },
    "dark": {
        58: (
            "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"
            "jdH4HGCp5ORfRZMcALuCNeIAAAAASUVORK5CYII="
        ),
        78: (
            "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"
        ),
        88: (
            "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"
        ),
        92: (
            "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"
        ),
    },
}

def system_is_dark():
    # Best-effort macOS dark mode detection
    if platform.system() == "Darwin":
        try:
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True, timeout=2)
            return r.stdout.strip().lower() == "dark"
        except Exception:
            return False
    return False


def _hex_to_rgb(color):
    color = color.lstrip("#")
    if len(color) == 3:
        color = "".join(ch * 2 for ch in color)
    try:
        return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        return (0, 0, 0)


def _blend_hex(start, end, fraction):
    try:
        sr, sg, sb = _hex_to_rgb(start)
        er, eg, eb = _hex_to_rgb(end)
        fraction = max(0.0, min(1.0, fraction))
        return "#%02x%02x%02x" % (
            round(sr + (er - sr) * fraction),
            round(sg + (eg - sg) * fraction),
            round(sb + (eb - sb) * fraction),
        )
    except Exception:
        return end


def _valid_compat_range(compat):
    """Return (max, min) only when both boundaries are real Darwin versions.

    ``(None, None)`` (unsupported) and missing/partial tuples must never be
    rendered as if they were a supported range.
    """
    if not isinstance(compat, (tuple, list)) or len(compat) < 2:
        return None
    bounds = []
    for value in (compat[0], compat[-1]):
        if not isinstance(value, str):
            return None
        text = value.strip()
        parts = text.split(".")
        if len(parts) != 3 or any(not (part.isascii() and part.isdigit()) for part in parts):
            return None
        bounds.append(text)
    return bounds[0], bounds[1]


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _canvas_round_rect(canvas, x1, y1, x2, y2, radius, fill, tags=None):
    """Draw a filled rounded rectangle on a Tk canvas and return its items.

    Capsules (one dimension equal to twice the corner radius, as used by
    progress bars and scrollbar thumbs) need true semicircular caps.  Drawing
    them as a single stretched oval turns long pills into pointed lenses.
    """
    w, h = x2 - x1, y2 - y1
    if w <= 0 or h <= 0:
        return []
    r = max(0.0, min(float(radius), w / 2.0, h / 2.0))
    opts = {"fill": fill, "outline": fill}
    if tags:
        opts["tags"] = tags
    if r < 0.5:
        return [canvas.create_rectangle(x1, y1, x2, y2, **opts)]
    # Circle / dot: both dimensions are fully rounded.
    if w <= 2 * r + 0.01 and h <= 2 * r + 0.01:
        return [canvas.create_oval(x1, y1, x2, y2, **opts)]
    # Horizontal capsule (progress bars and shrinking/growing indeterminate dots).
    if h <= 2 * r + 0.01:
        return [
            canvas.create_oval(x1, y1, x1 + 2 * r, y2, **opts),
            canvas.create_oval(x2 - 2 * r, y1, x2, y2, **opts),
            canvas.create_rectangle(x1 + r, y1, x2 - r, y2, **opts),
        ]
    # Vertical capsule (rounded scrollbar thumbs).
    if w <= 2 * r + 0.01:
        return [
            canvas.create_oval(x1, y1, x2, y1 + 2 * r, **opts),
            canvas.create_oval(x1, y2 - 2 * r, x2, y2, **opts),
            canvas.create_rectangle(x1, y1 + r, x2, y2 - r, **opts),
        ]
    arc_opts = dict(opts, style="pieslice")
    return [
        canvas.create_arc(x1, y1, x1 + 2 * r, y1 + 2 * r, start=90, extent=90, **arc_opts),
        canvas.create_arc(x2 - 2 * r, y1, x2, y1 + 2 * r, start=0, extent=90, **arc_opts),
        canvas.create_arc(x2 - 2 * r, y2 - 2 * r, x2, y2, start=270, extent=90, **arc_opts),
        canvas.create_arc(x1, y2 - 2 * r, x1 + 2 * r, y2, start=180, extent=90, **arc_opts),
        canvas.create_rectangle(x1 + r, y1, x2 - r, y2, **opts),
        canvas.create_rectangle(x1, y1 + r, x2, y2 - r, **opts),
    ]


class RoundedCheckBox(tk.Canvas):
    """Custom blue checkbox drawn entirely on a Tk canvas."""

    def __init__(self, master, text="", variable=None, command=None, theme=None,
                 font=None, bg=None, fg=None, padx=2, **kwargs):
        self._theme = theme or LIGHT
        self._variable = variable if variable is not None else tk.BooleanVar(master=master, value=False)
        self._command = command
        self._text = translate_ui(text)
        self._font = font or (UI_FONT, 12)
        try:
            self._bg = bg or master.cget("bg")
        except Exception:
            self._bg = self._theme["bg"]
        self._fg = fg or self._theme["text"]
        try:
            self._measure = tkfont.Font(root=master, font=self._font)
        except Exception:
            self._measure = None
        line_h = self._measure.metrics("linespace") if self._measure else 20
        text_w = self._measure.measure(self._text) if self._measure else max(120, len(self._text) * 7)
        self._box = 16
        self._gap = 9
        self._padx = int(padx)
        self._box_inset = 4
        self._pref_w = (
            self._padx + self._box_inset + self._box + self._gap
            + text_w + self._padx + 2
        )
        self._pref_h = max(24, int(line_h) + 6)
        kwargs.setdefault("highlightthickness", 0)
        kwargs.setdefault("bd", 0)
        kwargs.setdefault("takefocus", 1)
        super().__init__(master, width=self._pref_w, height=self._pref_h,
                         bg=self._bg, cursor="hand2", **kwargs)
        self._hover = False
        self._focused = False
        self._enabled = True
        self._border_progress = 0.0
        self._border_expand = 0.0
        self._check_fill_scale = 1.0
        self._border_animation_serial = 0
        self._trace_id = None
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<FocusIn>", self._on_focus_in)
        self.bind("<FocusOut>", self._on_focus_out)
        self.bind("<space>", self._on_key)
        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Destroy>", self._on_destroy, add="+")
        try:
            self._trace_id = self._variable.trace_add("write", self._on_variable)
        except Exception:
            try:
                self._trace_id = self._variable.trace("w", self._on_variable)
            except Exception:
                self._trace_id = None
        self._redraw()

    def _alive(self):
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def _value(self):
        try:
            return bool(self._variable.get())
        except Exception:
            return False

    def _set_variable(self, value):
        try:
            self._variable.set(bool(value))
            return True
        except Exception:
            return False

    def invoke(self):
        if self._enabled:
            self._toggle()

    def select(self):
        if self._set_variable(True):
            self._redraw()

    def deselect(self):
        if self._set_variable(False):
            self._redraw()

    def toggle(self):
        self.invoke()

    def _toggle(self):
        if not self._enabled:
            return
        self._set_variable(not self._value())
        self._redraw()
        if self._command:
            try:
                self._command()
            except Exception:
                pass

    def _on_click(self, _event=None):
        if not self._enabled:
            return "break"
        try:
            self.focus_set()
        except tk.TclError:
            pass
        self._toggle()
        return "break"

    def _on_key(self, _event=None):
        if not self._enabled:
            return "break"
        self._toggle()
        return "break"

    def _on_enter(self, _event=None):
        self._hover = True
        self._redraw()

    def _on_leave(self, _event=None):
        self._hover = False
        self._redraw()

    def _on_focus_in(self, _event=None):
        self._focused = True
        self._redraw()

    def _on_focus_out(self, _event=None):
        self._focused = False
        self._redraw()

    def _on_variable(self, *_args):
        if self._alive():
            if self._value():
                self._animate_checked_border()
            else:
                self._border_animation_serial += 1
                self._border_progress = 0.0
                self._border_expand = 0.0
                self._check_fill_scale = 1.0
            self._redraw()

    def _animate_checked_border(self):
        """Animate only the blue checkbox outline, leaving the tick still."""
        self._border_animation_serial += 1
        serial = self._border_animation_serial
        frames = (
            (0.16, -2.0),
            (0.34, -1.2),
            (0.56, -0.4),
            (0.80, 0.2),
            (1.0, 0.5),
        )

        def step(index=0):
            if not self._alive() or serial != self._border_animation_serial or not self._value():
                return
            self._border_progress, self._border_expand = frames[index]
            if index + 1 == len(frames):
                self._check_fill_scale = 1.35
            self._redraw()
            if index + 1 < len(frames):
                self.after(18, lambda: step(index + 1))
            else:
                self._settle_check_fill(serial)

        step()

    def _settle_check_fill(self, serial):
        scales = (1.35, 1.24, 1.14, 1.06, 1.0)

        def step(index=0):
            if not self._alive() or serial != self._border_animation_serial or not self._value():
                return
            self._check_fill_scale = scales[index]
            self._redraw()
            if index + 1 < len(scales):
                self.after(18, lambda: step(index + 1))

        step()

    def _on_destroy(self, event=None):
        if event is not None and getattr(event, "widget", None) is not self:
            return
        trace_id = getattr(self, "_trace_id", None)
        if trace_id:
            try:
                self._variable.trace_remove("write", trace_id)
            except Exception:
                try:
                    self._variable.trace_remove("w", trace_id)
                except Exception:
                    pass
        self._trace_id = None

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        try:
            self.config(cursor="hand2" if self._enabled else "arrow")
        except tk.TclError:
            pass
        self._redraw()

    def _redraw(self):
        if not self._alive():
            return
        try:
            width = self.winfo_width()
            height = self.winfo_height()
            cfg_w = int(self.cget("width"))
            cfg_h = int(self.cget("height"))
        except (tk.TclError, ValueError):
            return
        if width <= 1:
            width = cfg_w
        if height <= 1:
            height = cfg_h
        width = max(width, 12)
        height = max(height, 12)
        t = self._theme
        self.delete("all")
        cy = height / 2.0
        x1 = float(self._padx + self._box_inset)
        y1 = cy - self._box / 2.0
        x2 = x1 + self._box
        y2 = y1 + self._box
        checked = self._value()
        dark = _hex_to_rgb(t["bg"])[0] + _hex_to_rgb(t["bg"])[1] + _hex_to_rgb(t["bg"])[2] < 360
        if self._focused and self._enabled and not checked:
            glow = _blend_hex(self._bg, t["accent"], 0.32)
            _canvas_round_rect(self, x1 - 3, y1 - 3, x2 + 3, y2 + 3, 7, glow)
        if checked:
            fill = t["accent_hover"] if (self._hover or self._focused) else t["accent"]
            if not self._enabled:
                fill = _blend_hex(self._bg, t["muted"], 0.45)
            cx, cy_box = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            reveal_checked = self._border_progress >= 1.0
            if reveal_checked:
                scale = max(1.0, self._check_fill_scale)
                fill_x1, fill_x2 = cx - 8.0 * scale, cx + 8.0 * scale
                fill_y1, fill_y2 = cy_box - 8.0 * scale, cy_box + 8.0 * scale
                radius = 4.5 * scale
                _canvas_round_rect(
                    self, fill_x1, fill_y1, fill_x2, fill_y2, radius, fill
                )
                # Subtle top-to-bottom blue gradient, matching the primary button.
                band_count = 12
                gradient_bottom = _blend_hex(fill, "#000000", 0.10)
                for index in range(band_count):
                    band_y1 = fill_y1 + (fill_y2 - fill_y1) * index / band_count
                    band_y2 = fill_y1 + (fill_y2 - fill_y1) * (index + 1) / band_count
                    inset = 0.0
                    for edge_y in (band_y1, band_y2):
                        if edge_y < fill_y1 + radius:
                            dy = edge_y - (fill_y1 + radius)
                            inset = max(
                                inset,
                                radius - math.sqrt(max(0.0, radius * radius - dy * dy)),
                            )
                        if edge_y > fill_y2 - radius:
                            dy = edge_y - (fill_y2 - radius)
                            inset = max(
                                inset,
                                radius - math.sqrt(max(0.0, radius * radius - dy * dy)),
                            )
                    band_color = _blend_hex(
                        fill, gradient_bottom, (index + 0.5) / band_count
                    )
                    self.create_rectangle(
                        fill_x1 + inset, band_y1, fill_x2 - inset, band_y2,
                        fill=band_color, outline=band_color,
                    )
            else:
                idle_border = (
                    t["accent"] if (self._hover or self._focused)
                    else _blend_hex(t["line"], "#FFFFFF", 0.15)
                )
                inner = "#FFFFFF" if not dark else _blend_hex(t["card"], "#000000", 0.25)
                inner = _blend_hex(self._bg, inner, 0.85) if dark else inner
                _canvas_round_rect(self, x1, y1, x2, y2, 4.5, idle_border)
                _canvas_round_rect(
                    self, x1 + 1.0, y1 + 1.0, x2 - 1.0, y2 - 1.0, 3.5, inner
                )
            if self._border_progress > 0:
                expand = self._border_expand
                bx1, by1 = x1 - expand, y1 - expand
                bx2, by2 = x2 + expand, y2 + expand
                radius = 4.5 + expand
                points = []
                for px, py, start in (
                    (bx2 - radius, by1 + radius, -90),
                    (bx2 - radius, by2 - radius, 0),
                    (bx1 + radius, by2 - radius, 90),
                    (bx1 + radius, by1 + radius, 180),
                ):
                    for n in range(7):
                        angle = math.radians(start + n * 15)
                        points.extend((
                            px + radius * math.cos(angle),
                            py + radius * math.sin(angle),
                        ))
                points.extend(points[:2])
                outline_color = _blend_hex(
                    self._bg, "#379EDB", self._border_progress * 0.72
                )
                self.create_line(
                    *points, fill=outline_color,
                    width=1.0 + self._border_progress * 0.5,
                    capstyle="round", joinstyle="round",
                )
            if reveal_checked:
                check_color = t["accent_text"] if self._enabled else t["bg"]
                self.create_line(cx - 4.0, cy_box + 0.4,
                                 cx - 1.1, cy_box + 3.0,
                                 cx + 4.0, cy_box - 2.8,
                                 fill=check_color, width=2.2,
                                 capstyle="round", joinstyle="round")
        else:
            border = (
                t["accent"] if (self._hover or self._focused) and self._enabled
                else _blend_hex(t["line"], "#FFFFFF", 0.15)
            )
            if not self._enabled:
                border = _blend_hex(self._bg, t["muted"], 0.45)
            inner = "#FFFFFF" if not dark else _blend_hex(t["card"], "#000000", 0.25)
            inner = _blend_hex(self._bg, inner, 0.85) if dark else inner
            _canvas_round_rect(self, x1, y1, x2, y2, 4.5, border)
            _canvas_round_rect(self, x1 + 1.0, y1 + 1.0, x2 - 1.0, y2 - 1.0, 3.5, inner)
        text_color = self._fg if self._enabled else _blend_hex(self._bg, t["muted"], 0.75)
        self.create_text(x2 + self._gap, cy, text=self._text, fill=text_color,
                         font=self._font, anchor="w")


# Public alias matching the widget name used in documentation and tests.
CheckBox = RoundedCheckBox


class PillScrollbar(tk.Canvas):
    """Canvas-painted rounded scrollbar whose gray thumb widens on hover."""

    def __init__(self, master, orient="vertical", command=None, theme=None, bg=None, **kwargs):
        self._theme = theme or LIGHT
        self._orient = orient
        self._command = command
        try:
            self._bg = bg or master.cget("bg")
        except Exception:
            self._bg = self._theme["bg"]
        self._first = 0.0
        self._last = 1.0
        self._hover = 0.0
        self._hover_serial = 0
        self._hovered = False
        self._drag = None
        self._thumb_top = None
        self._thumb_bottom = None
        self._width_cfg = int(kwargs.pop("width", 14))
        kwargs.setdefault("height", 1)  # never let Tk's 7c default inflate layouts
        kwargs.setdefault("highlightthickness", 0)
        kwargs.setdefault("bd", 0)
        super().__init__(master, width=self._width_cfg, bg=self._bg, cursor="arrow", **kwargs)
        self._thumb_normal = _blend_hex(self._bg, self._theme["muted"], 0.42)
        self._thumb_hover = _blend_hex(self._bg, self._theme["muted"], 0.82)
        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_motion)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<MouseWheel>", self._on_wheel)
        self.bind("<Button-4>", self._on_wheel)
        self.bind("<Button-5>", self._on_wheel)

    def _alive(self):
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def _scrollable(self):
        return (self._last - self._first) < 0.998

    def set(self, first, last):
        try:
            f, l = float(first), float(last)
        except (TypeError, ValueError):
            return
        f = max(0.0, min(1.0, f))
        l = max(0.0, min(1.0, l))
        if l < f:
            f, l = l, f
        self._first, self._last = f, l
        self._redraw()

    def _animate_hover(self, target):
        target = 1.0 if target else 0.0
        if abs(self._hover - target) < 0.01:
            self._hover = target
            self._redraw()
            return
        start = self._hover
        self._hover_serial += 1
        serial = self._hover_serial
        steps = 5

        def step(i):
            if serial != self._hover_serial or not self._alive():
                return
            frac = i / float(steps)
            self._hover = start + (target - start) * frac
            self._redraw()
            if i < steps:
                self.after(14, lambda: step(i + 1))

        step(1)

    def _invoke(self, *args):
        if not self._command:
            return
        try:
            self._command(*args)
        except Exception:
            pass

    def _on_enter(self, _event=None):
        self._hovered = True
        if self._scrollable():
            self._animate_hover(True)
            try:
                self.config(cursor="hand2")
            except tk.TclError:
                pass

    def _on_leave(self, _event=None):
        self._hovered = False
        if self._drag is None:
            self._animate_hover(False)
            try:
                self.config(cursor="arrow")
            except tk.TclError:
                pass

    def _on_press(self, event):
        if not self._scrollable() or self._thumb_top is None:
            return "break"
        if self._thumb_top <= event.y <= self._thumb_bottom:
            self._drag = {"y": event.y, "first": self._first}
            self._animate_hover(True)
        elif event.y < self._thumb_top:
            self._invoke("scroll", -1, "pages")
        else:
            self._invoke("scroll", 1, "pages")
        return "break"

    def _on_motion(self, event):
        if self._drag is None or not self._alive():
            return "break"
        vis = self._last - self._first
        span = 1.0 - vis
        if span <= 0:
            return "break"
        height = max(1, self.winfo_height())
        pad = 3.0
        thumb_h = min(max(24.0, vis * (height - 2 * pad)), max(1.0, height - 2 * pad))
        travel = max(1.0, (height - 2 * pad) - thumb_h)
        target = self._drag["first"] + ((event.y - self._drag["y"]) / travel) * span
        target = max(0.0, min(span, target))
        self._invoke("moveto", f"{target:.6f}")
        return "break"

    def _on_release(self, _event=None):
        if self._drag is not None:
            self._drag = None
            if not self._hovered:
                self._animate_hover(False)
                try:
                    self.config(cursor="arrow")
                except tk.TclError:
                    pass
        return "break"

    def _on_wheel(self, event):
        if not self._scrollable():
            return
        num = getattr(event, "num", None)
        if num == 4:
            step = -1
        elif num == 5:
            step = 1
        else:
            delta = getattr(event, "delta", 0)
            if not delta:
                return
            step = -1 if delta > 0 else 1
        self._invoke("scroll", step, "units")
        return "break"

    def _redraw(self):
        if not self._alive():
            return
        try:
            width = max(1, self.winfo_width())
            height = max(1, self.winfo_height())
        except tk.TclError:
            return
        self.delete("all")
        vis = self._last - self._first
        if vis >= 0.998 or vis <= 0.0 or height < 12:
            self._thumb_top = self._thumb_bottom = None
            return
        pad = 3.0
        track = max(1.0, height - 2 * pad)
        thumb_h = min(max(24.0, vis * track), track)
        travel = max(0.0, track - thumb_h)
        span = max(1e-6, 1.0 - vis)
        frac = max(0.0, min(1.0, self._first / span))
        top = pad + frac * travel
        bottom = top + thumb_h
        self._thumb_top, self._thumb_bottom = top, bottom
        hover = max(0.0, min(1.0, self._hover))
        thumb_w = 4.0 + 4.0 * hover
        if hover > 0.01:
            track_w = 10.0 * hover
            track_x1 = (width - track_w) / 2.0
            _canvas_round_rect(
                self, track_x1, max(1.0, top - 2), track_x1 + track_w,
                min(height - 1.0, bottom + 2), track_w / 2.0, "#FFFFFF"
            )
        x1 = (width - thumb_w) / 2.0
        x2 = x1 + thumb_w
        color = _blend_hex(self._thumb_normal, self._thumb_hover, hover)
        _canvas_round_rect(self, x1, top, x2, bottom, thumb_w / 2.0, color)


class PillProgressbar(tk.Canvas):
    """Canvas-painted rounded progress bar with determinate and indeterminate modes."""

    def __init__(self, master, mode="determinate", length=380, maximum=100,
                 value=0, theme=None, thickness=10, bg=None, **kwargs):
        self._theme = theme or LIGHT
        self._mode = str(mode or "determinate")
        self._maximum = float(maximum or 100)
        try:
            self._value = max(0.0, min(self._maximum, float(value)))
        except (TypeError, ValueError):
            self._value = 0.0
        self._length = int(length)
        self._thickness = int(thickness)
        try:
            self._bg = bg or master.cget("bg")
        except Exception:
            self._bg = self._theme["bg"]
        self._running = False
        self._anim_after = None
        self._tick_ms = 24
        self._phase = 0.0
        self._last_tick_time = None
        kwargs.setdefault("highlightthickness", 0)
        kwargs.setdefault("bd", 0)
        kwargs.setdefault("width", self._length)
        kwargs.setdefault("height", self._thickness)
        super().__init__(master, bg=self._bg, **kwargs)
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._draw()

    def _alive(self):
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def __getitem__(self, key):
        if key in ("value", "maximum", "mode", "length"):
            return self.cget(key)
        return super().__getitem__(key)

    def cget(self, key):
        if key == "value":
            return self._value
        if key == "maximum":
            return self._maximum
        if key == "mode":
            return self._mode
        if key == "length":
            return self._length
        return super().cget(key)

    def __setitem__(self, key, val):
        if key == "value":
            try:
                self._value = max(0.0, min(self._maximum, float(val)))
            except (TypeError, ValueError):
                self._value = 0.0
            self._draw()
            return
        if key == "maximum":
            try:
                self._maximum = max(1.0, float(val))
            except (TypeError, ValueError):
                self._maximum = 100.0
            self._value = max(0.0, min(self._maximum, self._value))
            self._draw()
            return
        if key == "mode":
            self._mode = str(val)
            self._draw()
            return
        if key == "length":
            self._length = int(val)
            try:
                super().configure(width=self._length)
            except tk.TclError:
                pass
            self._draw()
            return
        super().__setitem__(key, val)

    def configure(self, cnf=None, **kw):
        if isinstance(cnf, dict):
            kw = {**cnf, **kw}
            cnf = None
        handled = False
        for key in ("value", "maximum", "mode", "length"):
            if key in kw:
                self[key] = kw.pop(key)
                handled = True
        result = None
        if cnf is not None or kw:
            result = super().configure(cnf, **kw) if cnf is not None else super().configure(**kw)
        if handled:
            self._draw()
        return result

    config = configure

    def start(self, interval=None):
        self._running = True
        try:
            self._tick_ms = max(16, int(interval)) if interval else 24
        except (TypeError, ValueError):
            self._tick_ms = 24
        self._last_tick_time = time.monotonic()
        if self._anim_after is not None:
            try:
                self.after_cancel(self._anim_after)
            except tk.TclError:
                pass
            self._anim_after = None
        self._schedule()

    def stop(self):
        self._running = False
        self._last_tick_time = None
        if self._anim_after is not None:
            try:
                self.after_cancel(self._anim_after)
            except tk.TclError:
                pass
            self._anim_after = None

    def _schedule(self):
        if not self._running or not self._alive():
            return
        try:
            self._anim_after = self.after(self._tick_ms, self._tick)
        except tk.TclError:
            self._anim_after = None

    def _tick(self):
        self._anim_after = None
        if not self._running or not self._alive():
            return
        now = time.monotonic()
        if self._last_tick_time is None:
            elapsed = self._tick_ms / 1000.0
        else:
            elapsed = max(0.0, now - self._last_tick_time)
        self._last_tick_time = now
        # Time-based motion stays at the same speed if Tk's event loop has
        # to spend a frame processing detection/log updates.
        self._phase = (self._phase + elapsed / 1.8) % 1.0
        self._draw()
        self._schedule()

    def _on_destroy(self, event=None):
        if event is not None and getattr(event, "widget", None) is not self:
            return
        self._running = False
        if self._anim_after is not None:
            try:
                self.after_cancel(self._anim_after)
            except tk.TclError:
                pass
            self._anim_after = None

    def _indeterminate_span(self, x1, x2):
        """Linear oscillation with grow / wider-center / shrink thirds."""
        width = max(1.0, x2 - x1)
        base_seg = min(width, max(16.0, width * 0.30))
        p = self._phase % 1.0
        dot_length = min(2.0, width)
        forward = p < 0.5
        q = p * 2.0 if forward else (p - 0.5) * 2.0
        peak_seg = min(width, base_seg * 1.16)

        # First third: grow from the departure edge. Middle third: travel
        # linearly and swell slightly. Final third: pin the leading tip to the
        # destination edge and shorten only the trailing end.
        if q < 1.0 / 3.0:
            fraction = q * 3.0
            length = dot_length + (base_seg - dot_length) * fraction
            if forward:
                left, right = x1, x1 + length
            else:
                left, right = x2 - length, x2
        elif q < 2.0 / 3.0:
            fraction = (q - 1.0 / 3.0) * 3.0
            center_swell = 1.0 - abs(2.0 * fraction - 1.0)
            length = base_seg + (peak_seg - base_seg) * center_swell
            tip = (
                x1 + base_seg + (width - base_seg) * fraction
                + (length - base_seg) / 2.0
                if forward else
                x2 - base_seg - (width - base_seg) * fraction
                - (length - base_seg) / 2.0
            )
            if forward:
                left, right = tip - length, tip
            else:
                left, right = tip, tip + length
        else:
            fraction = (q - 2.0 / 3.0) * 3.0
            length = base_seg - (base_seg - dot_length) * fraction
            if forward:
                left, right = x2 - length, x2
            else:
                left, right = x1, x1 + length
        fade = 0.45 + 0.55 * min(1.0, length / max(1.0, peak_seg))
        return left, right, fade

    def _draw(self):
        if not self._alive():
            return
        try:
            width = self.winfo_width()
            height = self.winfo_height()
        except tk.TclError:
            return
        if width <= 1:
            width = int(self.cget("width"))
        if height <= 1:
            height = int(self.cget("height"))
        width = max(4, int(width))
        height = max(4, int(height))
        t = self._theme
        self.delete("all")
        pad = 1.0
        x1, y1 = pad, pad
        x2, y2 = width - pad, height - pad
        radius = (y2 - y1) / 2.0
        track = t["secondary_bg"]
        _canvas_round_rect(self, x1, y1, x2, y2, radius, track)
        fill = t["accent"]
        if self._mode == "indeterminate":
            l, r, fade = self._indeterminate_span(x1, x2)
            length = max(0.0, r - l)
            seg_h = max(1.0, y2 - y1)
            cy = (y1 + y2) / 2.0
            fill = _blend_hex(track, fill, fade)
            if length > 0.5:
                seg_h = min(seg_h, max(1.5, length))
                _canvas_round_rect(
                    self, l, cy - seg_h / 2.0, r, cy + seg_h / 2.0,
                    seg_h / 2.0, fill,
                )
            return
        ratio = 0.0
        if self._maximum > 0:
            ratio = max(0.0, min(1.0, self._value / self._maximum))
        if ratio > 0.0:
            fill_w = ratio * (x2 - x1)
            if fill_w >= 0.5:
                _canvas_round_rect(self, x1, y1, x1 + fill_w, y2, radius, fill)


class PillDropdown(tk.Canvas):
    """Canvas-painted popup selector with a custom rounded menu."""

    def __init__(self, master, variable, values, command=None, theme=None, font=None,
                 width=None, height=30, min_width=120, max_width=None, bg=None, **kwargs):
        self._theme = theme or LIGHT
        self._variable = variable
        self._values = [str(v) for v in values]
        self._command = command
        self._font = font or (UI_FONT, 11)
        try:
            self._bg = bg or master.cget("bg")
        except Exception:
            self._bg = self._theme["card"]
        self._height = int(height)
        try:
            self._measure = tkfont.Font(root=master, font=self._font)
        except Exception:
            self._measure = None
        needed = max([self._text_width(str(v)) for v in self._values] or [0]) + 14 + 24 + 14
        natural = max(int(min_width), int(needed))
        if width is not None:
            natural = int(width)
        if max_width is not None:
            natural = min(natural, int(max_width))
        self._width = natural
        kwargs.setdefault("highlightthickness", 0)
        kwargs.setdefault("bd", 0)
        kwargs.setdefault("takefocus", 1)
        super().__init__(master, width=self._width, height=self._height, bg=self._bg,
                         cursor="hand2", **kwargs)
        self._hover = False
        self._focused = False
        self._popup = None
        self._popup_canvas = None
        self._popup_scroll = None
        self._popup_open = False
        self._popup_state = None
        self._trace_id = None
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<FocusIn>", self._on_focus_in)
        self.bind("<FocusOut>", self._on_focus_out)
        self.bind("<Configure>", self._on_configure)
        self.bind("<Return>", self._on_open_key)
        self.bind("<space>", self._on_open_key)
        self.bind("<Down>", self._on_down_key)
        self.bind("<Up>", self._on_up_key)
        self.bind("<Escape>", self._on_escape_key)
        self.bind("<Destroy>", self._on_destroy, add="+")
        try:
            self._trace_id = self._variable.trace_add("write", self._on_variable)
        except Exception:
            try:
                self._trace_id = self._variable.trace("w", self._on_variable)
            except Exception:
                self._trace_id = None
        self._draw()

    def _alive(self):
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def _text_width(self, text):
        if self._measure is not None:
            return self._measure.measure(text)
        return max(1, len(text)) * 7

    def _fit_text(self, text, max_width):
        if max_width <= 8:
            return ""
        if self._text_width(text) <= max_width:
            return text
        cut = text
        while cut and self._text_width(cut + "…") > max_width:
            cut = cut[:-1]
        return (cut + "…") if cut else "…"

    def _get_var_value(self):
        try:
            return str(self._variable.get())
        except Exception:
            return ""

    def _on_configure(self, event):
        try:
            self._width = max(1, int(event.width))
        except Exception:
            pass
        self._draw()

    def _on_variable(self, *_args):
        if self._alive():
            self._draw()

    def _draw(self):
        if not self._alive():
            return
        try:
            width = self.winfo_width()
        except tk.TclError:
            return
        if width <= 1:
            width = self._width
        width = max(20, int(width))
        height = self._height
        t = self._theme
        self.delete("all")
        active = self._hover or self._focused or self._popup_open
        fill = t.get("secondary_hover", t["line"]) if active else t["secondary_bg"]
        _canvas_round_rect(self, 0, 0, width, height, 8, fill)
        value = self._fit_text(self._get_var_value(), width - 12 - 24)
        self.create_text(12, height / 2.0, text=value, fill=t["text"],
                         font=self._font, anchor="w")
        cx = width - 17.0
        cy = height / 2.0
        chevron = (t["text"] if active else t["muted"])
        if self._popup_open:
            pts = (cx - 4, cy + 2, cx, cy - 2, cx + 4, cy + 2)
        else:
            pts = (cx - 4, cy - 2, cx, cy + 2, cx + 4, cy - 2)
        self.create_line(*pts, fill=chevron, width=1.8, capstyle="round", joinstyle="round")

    def _on_enter(self, _event=None):
        self._hover = True
        self._draw()

    def _on_leave(self, _event=None):
        self._hover = False
        self._draw()

    def _on_focus_in(self, _event=None):
        self._focused = True
        self._draw()

    def _on_focus_out(self, _event=None):
        self._focused = False
        self._draw()

    def _on_click(self, _event=None):
        try:
            self.focus_set()
        except tk.TclError:
            pass
        if self._popup_open:
            self._close_popup()
        else:
            self._open_popup()
        return "break"

    def _on_open_key(self, _event=None):
        if not self._popup_open:
            self._open_popup()
        return "break"

    def _on_escape_key(self, _event=None):
        if self._popup_open:
            self._close_popup()
        return "break"

    def _step_value(self, delta):
        if not self._values:
            return "break"
        current = self._get_var_value()
        try:
            index = self._values.index(current)
        except ValueError:
            index = -1 if delta > 0 else len(self._values)
        new_index = max(0, min(len(self._values) - 1, index + delta))
        if new_index != index:
            value = self._values[new_index]
            try:
                self._variable.set(value)
            except tk.TclError:
                pass
            self._draw()
            if self._command:
                try:
                    self._command(value)
                except Exception:
                    pass
        return "break"

    def _on_down_key(self, _event=None):
        if self._popup_open:
            return "break"
        return self._step_value(1)

    def _on_up_key(self, _event=None):
        if self._popup_open:
            return "break"
        return self._step_value(-1)

    def _on_destroy(self, event=None):
        if event is not None and getattr(event, "widget", None) is not self:
            return
        trace_id = getattr(self, "_trace_id", None)
        if trace_id:
            try:
                self._variable.trace_remove("write", trace_id)
            except Exception:
                try:
                    self._variable.trace_remove("w", trace_id)
                except Exception:
                    pass
        self._trace_id = None
        popup = getattr(self, "_popup", None)
        self._popup_open = False
        self._popup = None
        self._popup_canvas = None
        self._popup_scroll = None
        self._popup_state = None
        if popup is not None:
            try:
                popup.grab_release()
            except Exception:
                pass
            try:
                popup.destroy()
            except Exception:
                pass

    # ---------- popup menu ----------

    def _open_popup(self):
        if self._popup_open or not self._values or not self._alive():
            return
        try:
            self.update_idletasks()
        except tk.TclError:
            return
        t = self._theme
        values = list(self._values)
        current = self._get_var_value()
        try:
            sel = values.index(current)
        except ValueError:
            sel = 0
        total = len(values)
        row_h = 26
        pad = 5
        max_visible = 8
        visible = min(total, max_visible)
        width = max(self.winfo_width(), self._width)
        height = visible * row_h + pad * 2
        try:
            rootx, rooty = self.winfo_rootx(), self.winfo_rooty()
            x = rootx
            y = rooty + max(1, self.winfo_height()) + 3
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            if x + width > sw - 8:
                x = max(8, sw - width - 8)
            if y + height > sh - 10:
                y = max(10, rooty - height - 3)
        except Exception:
            x, y = 0, 0
        try:
            popup = tk.Toplevel(self)
            popup.withdraw()
            popup.overrideredirect(True)
            try:
                popup.attributes("-topmost", True)
            except Exception:
                pass
            popup.configure(bg=t["card"])
            popup.geometry(f"{width}x{height}+{x}+{y}")
            content_w = width
            canvas = tk.Canvas(popup, width=content_w, height=height, bg=t["card"],
                               highlightthickness=0, bd=0)
            canvas.pack(side="left", fill="both", expand=True)
        except tk.TclError:
            return
        first = max(0, min(sel - visible // 2, total - visible))
        state = {
            "values": values, "visible": visible, "first": first, "row_h": row_h,
            "pad": pad, "sel": sel, "hover": None, "total": total,
            "w": content_w, "pad_x": 5,
        }
        self._popup = popup
        self._popup_canvas = canvas
        self._popup_open = True
        self._popup_state = state
        popup.bind("<Button-1>", self._on_popup_outside_click)
        popup.bind("<Return>", self._on_popup_accept)
        popup.bind("<space>", self._on_popup_accept)
        popup.bind("<Escape>", self._on_popup_cancel)
        popup.bind("<FocusOut>", self._on_popup_focus_out)
        popup.bind("<Up>", lambda _e: self._move_popup(-1))
        popup.bind("<Down>", lambda _e: self._move_popup(1))
        popup.bind("<Tab>", self._on_popup_cancel)
        canvas.bind("<Button-1>", self._on_popup_click)
        canvas.bind("<Motion>", self._on_popup_motion)
        canvas.bind("<Leave>", self._on_popup_leave)
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            canvas.bind(seq, self._on_popup_wheel)
            popup.bind(seq, self._on_popup_wheel)
        try:
            popup.deiconify()
            popup.update_idletasks()
            popup.lift()
            popup.grab_set()
            popup.focus_force()
        except tk.TclError:
            pass
        self._draw_popup()
        self._sync_popup_scroll()
        self._draw()

    def _sync_popup_scroll(self):
        scroll = self._popup_scroll
        state = self._popup_state
        if scroll is None or not state:
            return
        total = max(1, state["total"])
        first = state["first"]
        visible = state["visible"]
        try:
            scroll.set(first / float(total), min(1.0, (first + visible) / float(total)))
        except tk.TclError:
            pass

    def _draw_popup(self):
        canvas = self._popup_canvas
        state = self._popup_state
        if canvas is None or not state:
            return
        try:
            if not canvas.winfo_exists():
                return
        except tk.TclError:
            return
        t = self._theme
        pad = state["pad"]
        row_h = state["row_h"]
        visible = state["visible"]
        total = state["total"]
        first = state["first"]
        width = state["w"]
        height = pad * 2 + visible * row_h
        canvas.delete("all")
        _canvas_round_rect(canvas, 0, 0, width, height, 9, t["line"])
        _canvas_round_rect(canvas, 1, 1, width - 1, height - 1, 8, t["card"])
        pad_x = state["pad_x"]
        text_w = max(20, width - 2 * (pad_x + 9))
        for row in range(visible):
            idx = first + row
            if idx >= total:
                break
            y1 = pad + row * row_h
            y2 = y1 + row_h
            if idx == state["sel"]:
                _canvas_round_rect(canvas, pad_x, y1 + 1, width - pad_x, y2 - 1, 6, t["accent"])
                fg = t["accent_text"]
            elif idx == state["hover"]:
                _canvas_round_rect(canvas, pad_x, y1 + 1, width - pad_x, y2 - 1, 6, t["secondary_bg"])
                fg = t["text"]
            else:
                fg = t["text"]
            text = self._fit_text(state["values"][idx], text_w)
            canvas.create_text(pad_x + 9, (y1 + y2) / 2.0, text=text, fill=fg,
                               font=self._font, anchor="w")

    def _popup_row_at(self, y):
        state = self._popup_state
        if not state:
            return None
        row = int((y - state["pad"]) // state["row_h"])
        if 0 <= row < state["visible"]:
            idx = state["first"] + row
            if idx < state["total"]:
                return idx
        return None

    def _on_popup_click(self, event):
        idx = self._popup_row_at(event.y)
        if idx is not None:
            self._select_popup(idx)
        return "break"

    def _on_popup_outside_click(self, event):
        if event.widget is self._popup:
            self._close_popup()
        return "break"

    def _on_popup_motion(self, event):
        if not self._popup_state:
            return "break"
        idx = self._popup_row_at(event.y)
        if idx != self._popup_state["hover"]:
            self._popup_state["hover"] = idx
            self._draw_popup()
        return "break"

    def _on_popup_leave(self, _event=None):
        if self._popup_state and self._popup_state["hover"] is not None:
            self._popup_state["hover"] = None
            self._draw_popup()
        return "break"

    def _on_popup_wheel(self, event):
        state = self._popup_state
        if not self._popup_open or not state:
            return "break"
        num = getattr(event, "num", None)
        if num == 4:
            amount = -1
        elif num == 5:
            amount = 1
        else:
            delta = getattr(event, "delta", 0)
            if not delta:
                return "break"
            amount = -1 if delta > 0 else 1
        max_first = max(0, state["total"] - state["visible"])
        new_first = max(0, min(max_first, state["first"] + amount))
        if new_first != state["first"]:
            state["first"] = new_first
            self._draw_popup()
            self._sync_popup_scroll()
        return "break"

    def _move_popup(self, delta):
        state = self._popup_state
        if not self._popup_open or not state:
            return "break"
        new_sel = max(0, min(state["total"] - 1, state["sel"] + delta))
        if new_sel != state["sel"]:
            state["sel"] = new_sel
            if new_sel < state["first"]:
                state["first"] = new_sel
            elif new_sel >= state["first"] + state["visible"]:
                state["first"] = new_sel - state["visible"] + 1
            max_first = max(0, state["total"] - state["visible"])
            state["first"] = max(0, min(max_first, state["first"]))
            self._draw_popup()
            self._sync_popup_scroll()
        return "break"

    def _on_popup_accept(self, _event=None):
        state = self._popup_state
        if state:
            self._select_popup(state["sel"])
        return "break"

    def _on_popup_cancel(self, _event=None):
        self._close_popup()
        return "break"

    def _on_popup_focus_out(self, _event=None):
        if not self._popup_open:
            return
        def check():
            if not self._popup_open:
                return
            try:
                focused = self.focus_get()
            except Exception:
                focused = None
            widget = focused
            if widget is None:
                # On some window managers an override-redirect popup cannot
                # hold keyboard focus. Only dismiss it when the pointer has
                # actually left the popup area.
                try:
                    px, py = self.winfo_pointerxy()
                    rootx = self._popup.winfo_rootx()
                    rooty = self._popup.winfo_rooty()
                    pw = self._popup.winfo_width()
                    ph = self._popup.winfo_height()
                    if rootx <= px < rootx + pw and rooty <= py < rooty + ph:
                        return
                except Exception:
                    return
            while widget is not None:
                if widget is self._popup:
                    return
                widget = getattr(widget, "master", None)
            self._close_popup()
        try:
            self.after(80, check)
        except tk.TclError:
            pass

    def _select_popup(self, index):
        state = self._popup_state
        if not state:
            return
        index = max(0, min(len(state["values"]) - 1, int(index)))
        value = state["values"][index]
        self._close_popup()
        try:
            self._variable.set(value)
        except tk.TclError:
            pass
        self._draw()
        if self._command:
            try:
                self._command(value)
            except Exception:
                pass

    def _close_popup(self):
        if not self._popup_open and self._popup is None:
            return
        popup = self._popup
        self._popup_open = False
        self._popup = None
        self._popup_canvas = None
        self._popup_scroll = None
        self._popup_state = None
        if popup is not None:
            try:
                popup.grab_release()
            except Exception:
                pass
            try:
                popup.destroy()
            except Exception:
                pass
        if self._alive():
            self._draw()


class SetupApp:
    def __init__(self):
        _prepare_bundled_fonts()
        self.root = tk.Tk()
        _apply_typography(self.root)
        self.root.title("Asistente macOS")
        self.root.minsize(WINDOW_WIDTH, WINDOW_HEIGHT)
        self.root.maxsize(WINDOW_WIDTH, WINDOW_HEIGHT)
        self.root.resizable(False, False)
        self.root.update_idletasks()
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        start_x = max(0, (screen_width - WINDOW_WIDTH) // 2)
        start_y = max(0, (screen_height - WINDOW_HEIGHT) // 2)
        self.root.geometry(f"{WINDOW_GEOMETRY}+{start_x}+{start_y}")
        self.custom_chrome = platform.system() in ("Windows", "Linux")
        if self.custom_chrome:
            # Tk draws the complete frame on Windows/Linux. macOS keeps its
            # native titlebar and traffic-light controls.
            self.root.overrideredirect(True)

        self.theme = DARK if system_is_dark() else LIGHT
        self.root._ui_theme_name = "dark" if self.theme is DARK else "light"
        self.root._ui_app = self
        self._window_transparent_key = "#010203"
        self.root.configure(bg=self.theme["bg"])
        if self.custom_chrome and platform.system() == "Windows":
            try:
                self.root.configure(bg=self._window_transparent_key)
                self.root.attributes("-transparentcolor", self._window_transparent_key)
            except tk.TclError:
                self.root.configure(bg=self.theme["bg"])

        self.backend = Backend(self._log)
        self.queue = queue.Queue()
        self.busy = False

        # state
        self.lang = tk.StringVar(value=self._default_language())
        self.language_selected = False
        global UI_LANGUAGE
        UI_LANGUAGE = self.lang.get()
        self.accepted = tk.BooleanVar(value=False)
        self.status_text = tk.StringVar(value="")
        self.report_path = None
        self.hw_report = None
        self._compat_info = {}
        self.prepare_info = None
        self.result_dir = None
        self.detect_complete = False
        self.detect_started = False
        self.current_step = 0
        self._wrap_labels = []  # (widget, padding) for responsive wrap
        self.usb_snapshot = None
        self.usb_selection_vars = {}
        self.usb_type_vars = {}
        self.usb_seen_ports = set()
        self.usb_mapping_enabled = False
        self.usb_force_skip = False
        self.usb_scan_started = False
        self.usb_warning_shown = False
        self._transition_serial = 0

        self.steps = [
            ("Idioma", self._page_language),
            ("Bienvenida", self._page_welcome),
            ("Términos", self._page_terms),
            ("Detección", self._page_detect_intro),
            ("Compatibilidad", self._page_compatibility),
            ("Configuración", self._page_config),
            ("Mapa USB", self._page_usb_mapping),
            ("Generar EFI", self._page_build),
            ("Finalizado", self._page_done),
        ]

        self._build_shell()
        self._show_step(0)
        self.root.after(100, self._drain_queue)
        self.root.bind("<Configure>", self._on_resize)
        if self.custom_chrome:
            self.root.bind("<Map>", self._on_custom_window_map, add="+")
            self.root.bind("<Configure>", self._draw_custom_window_surface, add="+")

    # ---------- shell ----------

    def _build_shell(self):
        t = self.theme
        if self.custom_chrome:
            self.chrome_bg = tk.Canvas(
                self.root, bg=self.root.cget("bg"), highlightthickness=0, bd=0
            )
            self.chrome_bg.place(x=0, y=0, relwidth=1, relheight=1)
            self._draw_custom_window_surface()
            self.window_surface = tk.Frame(self.root, bg=t["bg"], bd=0, highlightthickness=0)
            self.window_surface.place(x=20, y=20, relwidth=1, relheight=1, width=-40, height=-40)
            shell_parent = self.window_surface
            self.window_bar = tk.Frame(self.window_surface, bg=t["bg"], height=30)
            self.window_bar.pack(side="top", fill="x")
            self.window_bar.pack_propagate(False)
            self._window_controls = []
            self._window_controls_hover_serial = 0
            self.window_bar.bind("<ButtonPress-1>", self._start_window_drag)
            self.window_bar.bind("<B1-Motion>", self._drag_custom_window)
            self._make_window_control(self.window_bar, "close").pack(side="right", padx=(0, 1))
            self._make_window_control(self.window_bar, "minimize").pack(side="right", padx=(0, 2))
            drag_area = tk.Frame(self.window_bar, bg=t["bg"], cursor="fleur")
            drag_area.pack(side="left", fill="both", expand=True)
            drag_area.bind("<ButtonPress-1>", self._start_window_drag)
            drag_area.bind("<B1-Motion>", self._drag_custom_window)
        else:
            shell_parent = self.root

        self.shell = tk.Frame(shell_parent, bg=t["bg"])
        self.shell.pack(fill="both", expand=True)

        # top progress dots
        self.top = tk.Frame(self.shell, bg=t["bg"])
        self.top.pack(fill="x", padx=WINDOW_PADX, pady=(8, 0))

        self.step_label = tk.Label(self.top, text="", bg=t["bg"], fg=t["muted"], font=(UI_FONT, 11))
        self.step_label.pack(side="left")

        self.dots = tk.Frame(self.top, bg=t["bg"])
        self.dots.pack(side="right")

        # content area and bottom nav are packed explicitly below
        self.content = tk.Frame(self.shell, bg=t["bg"])
        self.content.bind("<Configure>", self._on_content_configure)

        # bottom nav (packed before content so fixed-size pages can never push
        # the navigation buttons below the bottom edge of the window)
        self.bottom = tk.Frame(self.shell, bg=t["bg"])
        self.bottom.pack(side="bottom", fill="x", padx=(WINDOW_PADX, 10), pady=(0, 6))

        # Real macOS order: Back sits immediately to the left of Continue, both on the right.
        self.nav = tk.Frame(self.bottom, bg=t["bg"])
        self.nav.pack(side="right")

        self.back_btn = self._make_button(
            self.nav, "Atrás", secondary=True, command=self.go_back,
            font_size=10, compact=True
        )
        self.back_btn.pack(side="left", padx=(0, 8))

        self.next_btn = self._make_button(
            self.nav, "Continuar", secondary=False, command=self.go_next,
            font_size=10, compact=True
        )
        self.next_btn.pack(side="left")

        self.status_lbl = tk.Label(self.bottom, textvariable=self.status_text, bg=t["bg"], fg=t["muted"], font=(UI_FONT, 11))
        self.status_lbl.pack(side="right", padx=(0, 14))

        self.content.pack(fill="both", expand=True, padx=WINDOW_PADX, pady=10)

        self._render_dots()

    def _rounded_points(self, x1, y1, x2, y2, radius):
        points = []
        for cx, cy, start in (
            (x2 - radius, y1 + radius, -90),
            (x2 - radius, y2 - radius, 0),
            (x1 + radius, y2 - radius, 90),
            (x1 + radius, y1 + radius, 180),
        ):
            for n in range(7):
                angle = math.radians(start + n * 15)
                points.extend((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
        return points

    def _draw_custom_window_surface(self, _event=None):
        canvas = getattr(self, "chrome_bg", None)
        if not canvas:
            return
        try:
            if not canvas.winfo_exists():
                return
            width = max(WINDOW_WIDTH, self.root.winfo_width())
            height = max(WINDOW_HEIGHT, self.root.winfo_height())
            canvas.delete("chrome")
            points = self._rounded_points(8, 8, width - 8, height - 8, 22)
            canvas.create_polygon(
                *points, fill=self.theme["bg"], outline=self.theme["line"], width=1, tags="chrome"
            )
        except tk.TclError:
            pass

    def _make_window_control(self, parent, kind):
        bg = self.theme["bg"]
        c = tk.Canvas(parent, width=23, height=23, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        color = "#FF5F57" if kind == "close" else "#FEBC2E"
        edge = _blend_hex(color, "#000000", 0.24)
        c.create_oval(4, 4, 19, 19, fill=color, outline=edge, width=1.0, tags="button")
        if kind == "close":
            glyph_a = c.create_line(
                8.8, 8.8, 14.2, 14.2, fill="#76251F", width=1.4,
                capstyle="round", state="hidden", tags="glyph"
            )
            glyph_b = c.create_line(
                14.2, 8.8, 8.8, 14.2, fill="#76251F", width=1.4,
                capstyle="round", state="hidden", tags="glyph"
            )
            c.bind("<Button-1>", lambda _e: self.root.destroy())
        else:
            c.create_line(
                8.8, 11.5, 14.2, 11.5, fill="#704D00", width=1.5,
                capstyle="round", state="hidden", tags="glyph"
            )
            c.bind("<Button-1>", lambda _e: self._minimize_custom_window())
        self._window_controls.append(c)
        c.bind("<Enter>", self._show_window_control_glyphs)
        c.bind("<Leave>", self._schedule_hide_window_control_glyphs)
        return c

    def _show_window_control_glyphs(self, _event=None):
        self._window_controls_hover_serial += 1
        for control in self._window_controls:
            try:
                if control.winfo_exists():
                    control.itemconfigure("glyph", state="normal")
            except tk.TclError:
                pass

    def _schedule_hide_window_control_glyphs(self, _event=None):
        self._window_controls_hover_serial += 1
        serial = self._window_controls_hover_serial

        def hide_if_outside():
            if serial != self._window_controls_hover_serial:
                return
            try:
                x, y = self.root.winfo_pointerxy()
                hovered = self.root.winfo_containing(x, y)
                if hovered in self._window_controls:
                    return
            except tk.TclError:
                pass
            for control in self._window_controls:
                try:
                    if control.winfo_exists():
                        control.itemconfigure("glyph", state="hidden")
                except tk.TclError:
                    pass

        self.root.after(45, hide_if_outside)

    def _start_window_drag(self, event):
        self._window_drag = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y())

    def _drag_custom_window(self, event):
        drag = getattr(self, "_window_drag", None)
        if not drag:
            return
        px, py, wx, wy = drag
        self.root.geometry(f"+{wx + event.x_root - px}+{wy + event.y_root - py}")

    def _minimize_custom_window(self):
        try:
            self.root.overrideredirect(False)
            self.root.iconify()
        except tk.TclError:
            pass

    def _on_custom_window_map(self, _event=None):
        try:
            if self.root.state() == "normal":
                self.root.after_idle(lambda: self.root.overrideredirect(True))
        except tk.TclError:
            pass

    def _render_dots(self):
        for w in self.dots.winfo_children():
            w.destroy()
        for i in range(len(self.steps)):
            active = i == self.current_step
            size = 14 if active else 7
            color = self.theme["accent"] if active else self.theme["line"]
            c = tk.Canvas(self.dots, width=size, height=size, bg=self.theme["bg"], highlightthickness=0)
            c.pack(side="left", padx=3)
            dot = c.create_oval(1, 1, size-1, size-1, fill=color, outline=color)
            if active:
                c._active_dot = dot
                self._pulse_step_dot(c, i, 0)

    def _pulse_step_dot(self, canvas, step, phase):
        try:
            if not canvas.winfo_exists() or self.current_step != step:
                return
            cycle = (self.theme["accent"], self.theme["accent_hover"], self.theme["accent"], self.theme["line"])
            color = cycle[phase % len(cycle)]
            canvas.itemconfigure(canvas._active_dot, fill=color, outline=color)
            self.root.after(420, lambda: self._pulse_step_dot(canvas, step, phase + 1))
        except tk.TclError:
            return

    def _make_button(
        self, parent, text, secondary=False, command=None,
        font_size=11, compact=False, width=None,
    ):
        t = self.theme
        text = self.tr(text)
        bg = t["secondary_bg"] if secondary else t["accent"]
        fg = t["text"] if secondary else t["accent_text"]
        hover = (t.get("secondary_hover", t["line"]) if secondary else t["accent_hover"])
        radius = 5 if compact else 8
        padx, pady = (11, 3) if compact else (12, 4)
        min_w, min_h = (98, 30) if compact else (100, 32)
        if width is not None:
            min_w = max(min_w, int(width))
        btn_font = (UI_FONT, font_size)

        # measure text
        tmp = _original_tk_label(parent, text=text, font=btn_font)
        tmp.update_idletasks()
        w = max(tmp.winfo_reqwidth() + padx * 2, min_w)
        h = max(tmp.winfo_reqheight() + pady * 2, min_h)
        tmp.destroy()

        c = tk.Canvas(parent, width=w, height=h, bg=t["bg"], highlightthickness=0, bd=0, cursor="hand2")
        native_configure = c.configure
        native_config = c.config
        def _rr(x1,y1,x2,y2,r,fill):
            # rounded rect (capsules are drawn with true semicircular caps)
            return _canvas_round_rect(c, x1, y1, x2, y2, r, fill)
        shadow_shapes = []
        shadow_color = _blend_hex(t["bg"], "#000000", 0.20)
        if compact:
            shadow_shapes = _rr(1, 2, w-1, h, radius, shadow_color)
        shapes = []
        base_shapes = []
        gradient_bands = []

        def rebuild_fill(color, width, height):
            base_shapes[:] = _rr(1, 1, width-1, height-(2 if compact else 1), radius, color)
            gradient_bands.clear()
            shapes[:] = base_shapes
            if compact:
                top, bottom = 1.0, float(height - 2)
                gradient_target = _blend_hex(color, "#000000", 0.10)
                band_count = 20
                for index in range(band_count):
                    y1 = top + (bottom - top) * index / band_count
                    y2 = top + (bottom - top) * (index + 1) / band_count
                    inset = 0.0
                    for edge_y in (y1, y2):
                        if edge_y < top + radius:
                            dy = edge_y - (top + radius)
                            inset = max(
                                inset,
                                radius - math.sqrt(max(0.0, radius * radius - dy * dy)),
                            )
                        if edge_y > bottom - radius:
                            dy = edge_y - (bottom - radius)
                            inset = max(
                                inset,
                                radius - math.sqrt(max(0.0, radius * radius - dy * dy)),
                            )
                    frac = (index + 0.5) / band_count
                    band_color = _blend_hex(color, gradient_target, frac)
                    band = c.create_rectangle(
                        1 + inset, y1, width - 1 - inset, y2,
                        fill=band_color, outline=band_color,
                    )
                    gradient_bands.append((band, frac))
                    shapes.append(band)

        rebuild_fill(bg, w, h)
        txt = c.create_text(
            w//2, (h-1)//2 if compact else h//2, text=text, fill=fg, font=btn_font
        )

        def set_bg(color):
            c._current_bg = color
            for s in base_shapes:
                c.itemconfigure(s, fill=color, outline=color)
            gradient_target = _blend_hex(color, "#000000", 0.10)
            for s, frac in gradient_bands:
                band_color = _blend_hex(color, gradient_target, frac)
                c.itemconfigure(s, fill=band_color, outline=band_color)
        def animate_bg(target, steps=6):
            start = getattr(c, "_current_bg", getattr(c, "_normal_bg", bg))
            if start == target:
                return
            serial = getattr(c, "_bg_serial", 0) + 1
            c._bg_serial = serial
            def step(i):
                try:
                    if serial != c._bg_serial or not c.winfo_exists():
                        return
                except tk.TclError:
                    return
                set_bg(_blend_hex(start, target, i / steps))
                if i < steps:
                    c.after(16, lambda: step(i + 1))
            step(1)
        def on_click(e=None):
            if getattr(c, '_disabled', False):
                return
            if command:
                command()
        def on_enter(e=None):
            if not getattr(c, '_disabled', False):
                animate_bg(hover)
        def on_leave(e=None):
            if not getattr(c, '_disabled', False):
                animate_bg(getattr(c, '_normal_bg', bg))

        def _config(**kwargs):
            if 'text' in kwargs:
                c.itemconfigure(txt, text=kwargs['text'])
                # Resize the native canvas itself so the full label is visible.
                tmp2 = _original_tk_label(parent, text=kwargs['text'], font=btn_font)
                tmp2.update_idletasks()
                nw = max(tmp2.winfo_reqwidth() + padx * 2, min_w)
                nh = max(tmp2.winfo_reqheight() + pady * 2, min_h)
                tmp2.destroy()
                native_config(width=nw, height=nh)
                c.coords(txt, nw//2, (nh-1)//2 if compact else nh//2)
                c._bg_serial = getattr(c, "_bg_serial", 0) + 1
                for s in shapes:
                    c.delete(s)
                for s in shadow_shapes:
                    c.delete(s)
                fill = t["line"] if getattr(c,'_disabled',False) else getattr(c,'_normal_bg',bg)
                if compact:
                    shadow_shapes[:] = _rr(1, 2, nw-1, nh, radius, shadow_color)
                rebuild_fill(fill, nw, nh)
                c._current_bg = fill
                for s in shapes:
                    c.tag_lower(s)
                for s in shadow_shapes:
                    c.tag_lower(s)
            native_options = {k: v for k, v in kwargs.items() if k not in ('text', 'state')}
            if native_options:
                native_config(**native_options)
            if 'state' in kwargs:
                # handled via _set_button_enabled
                pass
        c.configure = _config
        c.config = _config

        c.bind("<Button-1>", on_click)
        c.bind("<Enter>", on_enter)
        c.bind("<Leave>", on_leave)
        c._is_secondary = secondary
        c._normal_bg = bg
        c._hover_bg = hover
        c._fg_normal = fg
        c._text_item = txt
        c._shapes = shapes
        c._set_fill = set_bg
        c._disabled = False
        c._current_bg = bg
        c._bg_serial = 0
        return c

    def _set_button_enabled(self, btn, enabled):
        # supports rounded-canvas buttons and legacy labels
        if isinstance(btn, tk.Canvas):
            btn._disabled = not enabled
            btn._bg_serial = getattr(btn, "_bg_serial", 0) + 1
            t = self.theme
            fill = t["line"] if not enabled else btn._normal_bg
            if hasattr(btn, "_set_fill"):
                btn._set_fill(fill)
            else:
                btn._current_bg = fill
                for s in btn._shapes:
                    btn.itemconfigure(s, fill=fill, outline=fill)
            if enabled:
                btn.itemconfigure(btn._text_item, fill=(t["text"] if btn._is_secondary else t["accent_text"]))
                btn.config(cursor="hand2")
            else:
                btn.itemconfigure(btn._text_item, fill=t["muted"])
                btn.config(cursor="arrow")
            return
        btn.config(state="normal" if enabled else "disabled")
        if enabled:
            btn.config(bg=btn._normal_bg, fg=(self.theme["text"] if btn._is_secondary else self.theme["accent_text"]))
        else:
            btn.config(bg=self.theme["line"], fg=self.theme["muted"])

    def _clear_content(self):
        for w in self.content.winfo_children():
            w.destroy()
        self._wrap_labels = []

    def _card(self, parent, width=None):
        t = self.theme
        # Rounded card using a canvas-backed container
        outer = tk.Frame(parent, bg=t["bg"])
        canvas_opts = {"bg": t["bg"], "highlightthickness": 0, "bd": 0}
        if width is not None:
            # Compact natural-width card instead of Tk's default canvas width.
            canvas_opts["width"] = int(width) + 12
        canvas = tk.Canvas(outer, **canvas_opts)
        inner = tk.Frame(canvas, bg=t["card"])
        win = canvas.create_window((1,1), window=inner, anchor="nw")
        def draw(_e=None):
            w = canvas.winfo_width()
            pad = 6
            h = inner.winfo_reqheight() + pad*2
            if w < 10: w = outer.winfo_width()
            if w < 10: w = 300
            canvas.config(height=h)
            canvas.coords(win, pad, pad)
            canvas.itemconfigure(win, width=w-(pad*2))
            canvas.delete("bg")
            # Slightly rounded corners, like the lists in the macOS Setup Assistant.
            r=6; x1,y1,x2,y2=1,1,w-1,h-1
            fill=t["card"]; outline=t["line"]
            canvas.create_arc(x1,y1,x1+2*r,y1+2*r, start=90, extent=90, fill=fill, outline=outline, tags="bg")
            canvas.create_arc(x2-2*r,y1,x2,y1+2*r, start=0, extent=90, fill=fill, outline=outline, tags="bg")
            canvas.create_arc(x2-2*r,y2-2*r,x2,y2, start=270, extent=90, fill=fill, outline=outline, tags="bg")
            canvas.create_arc(x1,y2-2*r,x1+2*r,y2, start=180, extent=90, fill=fill, outline=outline, tags="bg")
            canvas.create_rectangle(x1+r,y1,x2-r,y2, fill=fill, outline=fill, tags="bg")
            canvas.create_rectangle(x1,y1+r,x2,y2-r, fill=fill, outline=fill, tags="bg")
            canvas.tag_lower("bg")
        inner.bind("<Configure>", draw)
        canvas.bind("<Configure>", draw)
        canvas.pack(fill="both", expand=True)
        # Make returned inner behave as the packable widget (delegates to outer)
        _orig_pack = inner.pack
        _orig_grid = inner.grid
        _orig_place = inner.place
        def _pack(**kw): outer.pack(**kw)
        def _grid(**kw): outer.grid(**kw)
        def _place(**kw): outer.place(**kw)
        def _pack_forget(): outer.pack_forget()
        def _grid_forget(): outer.grid_forget()
        def _place_forget(): outer.place_forget()
        inner.pack = _pack
        inner.grid = _grid
        inner.place = _place
        inner.pack_forget = _pack_forget
        inner.grid_forget = _grid_forget
        inner.place_forget = _place_forget
        inner._outer = outer
        inner._canvas = canvas
        return inner

    def _rounded_text_box(self, parent, height=8, width=74, with_scrollbar=False,
                          font=None, fg=None, radius=12):
        """Text box framed by a canvas-painted rounded border."""
        t = self.theme
        outer = tk.Frame(parent, bg=t["bg"])
        canvas = tk.Canvas(outer, bg=t["bg"], highlightthickness=0, bd=0)
        canvas.place(x=0, y=0, relwidth=1, relheight=1)
        content = tk.Frame(outer, bg=t["card"])
        content.pack(fill="both", expand=True, padx=10, pady=8)
        box = tk.Text(content, height=height, width=width, wrap="word", bg=t["card"],
                      fg=fg or t["muted"], font=font or (MONO_FONT, 10),
                      bd=0, relief="flat", highlightthickness=0, padx=2, pady=2)
        scroll = None
        if with_scrollbar:
            scroll = PillScrollbar(content, orient="vertical", command=box.yview, theme=t)
            box.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y", padx=(6, 0))
        box.pack(side="left", fill="both", expand=True)

        def draw(_e=None):
            w = canvas.winfo_width()
            h = canvas.winfo_height()
            if w < 4 or h < 4:
                return
            r = min(radius, w // 2, h // 2)
            x1, y1, x2, y2 = 1, 1, w - 1, h - 1
            fill, outline = t["card"], t["line"]
            canvas.delete("bg")
            canvas.create_arc(x1, y1, x1 + 2*r, y1 + 2*r, start=90, extent=90,
                              fill=fill, outline=outline, tags="bg")
            canvas.create_arc(x2 - 2*r, y1, x2, y1 + 2*r, start=0, extent=90,
                              fill=fill, outline=outline, tags="bg")
            canvas.create_arc(x2 - 2*r, y2 - 2*r, x2, y2, start=270, extent=90,
                              fill=fill, outline=outline, tags="bg")
            canvas.create_arc(x1, y2 - 2*r, x1 + 2*r, y2, start=180, extent=90,
                              fill=fill, outline=outline, tags="bg")
            canvas.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline=fill, tags="bg")
            canvas.create_rectangle(x1, y1 + r, x2, y2 - r, fill=fill, outline=fill, tags="bg")
            canvas.tag_lower("bg")

        canvas.bind("<Configure>", draw)
        outer._rounded_canvas = canvas
        outer._rounded_text = box
        outer._rounded_scroll = scroll
        return outer, box

    def _title(self, parent, text):
        lbl = tk.Label(parent, text=text, bg=self.theme["bg"], fg=self.theme["text"],
                        font=(UI_DISPLAY_FONT, 26, "bold"))
        self._wrap_labels.append((lbl, 120))
        return lbl

    def _subtitle(self, parent, text, wrap=700, justify="center"):
        lbl = tk.Label(parent, text=text, bg=self.theme["bg"], fg=self.theme["muted"],
                        font=(UI_FONT, 14), wraplength=wrap, justify=justify)
        self._wrap_labels.append((lbl, 140))
        return lbl

    def _body(self, parent, text, wrap=700, justify="left", bg=None, fg=None):
        lbl = tk.Label(parent, text=text, bg=bg or self.theme["bg"], fg=fg or self.theme["text"],
                        font=(UI_FONT, 13), wraplength=wrap, justify=justify)
        pad = 160 if (bg == self.theme.get("card")) else 140
        self._wrap_labels.append((lbl, pad))
        return lbl

    # ---------- navigation ----------

    def _show_step(self, idx):
        self.current_step = idx
        self._clear_content()
        self._render_dots()
        step_name = self.tr(self.steps[idx][0])
        progress = f"Step {idx + 1} of {len(self.steps)}" if self.lang.get() == "English" else f"Paso {idx + 1} de {len(self.steps)}"
        self.step_label.config(text=f"{step_name}  ·  {progress}")
        self.status_text.set("")
        self._set_button_enabled(self.back_btn, idx > 0 and not self.busy)
        self._set_button_enabled(self.next_btn, not self.busy)
        self.back_btn.config(text=self.tr("Atrás"))
        self.next_btn.config(text=self.tr("Continuar"))
        self.steps[idx][1]()
        self._update_nav()
        self._animate_transition()

    def _animate_transition(self):
        # Short fade + gentle slide-up. Window managers without alpha still get the slide.
        self._transition_serial += 1
        serial = self._transition_serial
        levels = (0.88, 0.93, 0.97, 1.0)
        steps = len(levels)
        base_pad = 10

        def apply(index):
            if serial != self._transition_serial:
                return
            frac = index / (steps - 1)
            try:
                self.root.attributes("-alpha", levels[index])
            except (tk.TclError, AttributeError):
                pass
            padx = WINDOW_PADX
            offset = round((1.0 - frac) * 8)
            try:
                self.content.pack_configure(
                    padx=padx, pady=(base_pad + offset, max(0, base_pad - offset))
                )
            except tk.TclError:
                pass
            if index + 1 < steps:
                self.root.after(28, lambda: apply(index + 1))
            else:
                try:
                    self.content.pack_configure(pady=base_pad)
                except tk.TclError:
                    pass

        apply(0)

    def _update_nav(self):
        idx = self.current_step
        can_back = idx > 0 and not self.busy and idx != 8
        can_next = not self.busy
        # step-specific rules
        if idx == 2:
            can_next = can_next and self.accepted.get()
        if idx == 3:
            can_next = can_next and self.detect_complete and self._has_hw_report()
        if idx == 7:
            self.next_btn.config(text=self.tr("Generar EFI"))
        if idx == 8:
            self.next_btn.config(text=self.tr("Finalizar"))
            can_back = True
        self._set_button_enabled(self.back_btn, can_back)
        self._set_button_enabled(self.next_btn, can_next)

    def _on_resize(self, event=None):
        # only react to root size changes
        if event is not None and getattr(event, "widget", None) is not self.root:
            return
        w = self.root.winfo_width()
        # update wraplengths for registered labels
        for lbl, pad in getattr(self, "_wrap_labels", []):
            try:
                if lbl.winfo_exists():
                    lbl.config(wraplength=max(280, w - pad))
            except Exception:
                pass
        # Keep the same generous 900x640-style gutters at the fixed size.
        padx = WINDOW_PADX
        try:
            self.top.pack_configure(padx=padx)
            self.content.pack_configure(padx=padx)
            self.bottom.pack_configure(padx=(padx, 10), pady=(0, 6))
        except Exception:
            pass
        if self.current_step == 7 and getattr(self, "_build_log_expanded", False):
            self.root.after_idle(self._fit_build_log_height)

    def _on_content_configure(self, event=None):
        if self.current_step == 7 and getattr(self, "_build_log_expanded", False):
            self._fit_build_log_height()

    def _scrollable_page(self):
        """Create a page that fills the fixed window but scrolls only if its content is taller.

        When the content fits, the inner frame is stretched to the viewport height so
        pages using ``fill='both', expand=True`` keep exactly the same layout as before.
        """
        t = self.theme
        host = tk.Frame(self.content, bg=t["bg"])
        host.pack(fill="both", expand=True)
        scroller = tk.Canvas(host, bg=t["bg"], highlightthickness=0, bd=0)
        vbar = PillScrollbar(host, orient="vertical", command=scroller.yview, theme=t)
        scroller.configure(yscrollcommand=vbar.set)
        scroller.pack(side="left", fill="both", expand=True)
        outer = tk.Frame(scroller, bg=t["bg"])
        win = scroller.create_window((0, 0), window=outer, anchor="nw")
        page_step = self.current_step
        state = {"w": 0, "h": 0, "bar": False}

        def layout(_e=None):
            try:
                if not scroller.winfo_exists() or not outer.winfo_exists():
                    return
                cw = scroller.winfo_width()
                ch = scroller.winfo_height()
                if cw < 20 or ch < 20:
                    return
                if state["w"] != cw:
                    state["w"] = cw
                    scroller.itemconfigure(win, width=cw)
                    self.root.after_idle(layout)
                    return
                ph = outer.winfo_reqheight()
                need = ph > ch + 1
                if need != state["bar"]:
                    state["bar"] = need
                    if need:
                        vbar.pack(side="right", fill="y")
                    else:
                        vbar.pack_forget()
                    self.root.after_idle(layout)
                    return
                target_h = max(ch, ph)
                if state["h"] != target_h:
                    state["h"] = target_h
                    scroller.itemconfigure(win, height=target_h)
                scroller.configure(scrollregion=(0, 0, cw, target_h))
            except tk.TclError:
                return

        def wheel(event):
            try:
                if self.current_step != page_step or not scroller.winfo_exists():
                    return
                if outer.winfo_reqheight() <= scroller.winfo_height():
                    return
                num = getattr(event, "num", None)
                if num == 4:
                    step = -1
                elif num == 5:
                    step = 1
                else:
                    delta = getattr(event, "delta", 0)
                    if not delta:
                        return
                    step = -1 if delta > 0 else 1
                    if abs(delta) >= 120:
                        step *= max(1, abs(delta) // 120)
                scroller.yview_scroll(step * 2, "units")
            except tk.TclError:
                pass

        scroller.bind("<Configure>", layout)
        outer.bind("<Configure>", layout)
        self.root.bind_all("<MouseWheel>", wheel)
        self.root.bind_all("<Button-4>", wheel)
        self.root.bind_all("<Button-5>", wheel)
        self.root.after_idle(layout)
        return outer, layout

    def go_back(self):
        if self.busy:
            return
        if self.current_step == 8:
            self._show_step(0)
            return
        if self.current_step > 0:
            self._show_step(self.current_step - 1)

    def go_next(self):
        if self.busy:
            return
        idx = self.current_step
        if idx == 0:
            self._show_step(1)
            return
        if idx == 2 and not self.accepted.get():
            return
        if idx == 3:
            if self.detect_complete and self._has_hw_report():
                self._start_compat_check()
            return
        if idx == 4:
            self._start_finalize_config()
            return
        if idx == 5:
            self.usb_mapping_enabled = False
            self.usb_force_skip = False
            self._show_step(6)
            return
        if idx == 6:
            selected = self._collect_usb_selections()
            if self.usb_force_skip:
                self.usb_mapping_enabled = False
            elif selected and self.backend.usb_session:
                self.usb_mapping_enabled = True
            else:
                if not messagebox.askyesno(
                    "Continuar sin mapa USB",
                    "No hay puertos USB seleccionados/detectados. Se usará la configuración automática predeterminada, "
                    "que puede no ser óptima y puede superar el límite de puertos de macOS. ¿Continuar sin el mapa personalizado?"
                ):
                    return
                self.usb_mapping_enabled = False
            self._show_step(7)
            return
        if idx == 7:
            self._start_build()
            return
        if idx == 8:
            self.root.destroy()
            return
        if idx < len(self.steps) - 1:
            self._show_step(idx + 1)

    # ---------- helpers ----------

    def _default_language(self):
        try:
            loc = (locale.getlocale()[0] or "en_US").lower()
        except (TypeError, ValueError):
            loc = "en_us"
        if loc.startswith("es"):
            return "Español"
        return "English"

    def tr(self, text):
        return translate_ui(text)

    def _select_language(self, language):
        global UI_LANGUAGE
        self.lang.set(language)
        UI_LANGUAGE = language if language in UI_LANGUAGES else "Español"
        self.language_selected = True
        self.root.title(self.tr("Asistente macOS"))
        if self.current_step == 0:
            step_word = "Step" if UI_LANGUAGE == "English" else (
                "Paso" if UI_LANGUAGE == "Español" else self.tr("Detección")
            )
            of_word = "of" if UI_LANGUAGE == "English" else (
                "de" if UI_LANGUAGE == "Español" else "/"
            )
            self.step_label.config(
                text=f"{self.tr('Idioma')}  ·  "
                     f"{step_word} 1 {of_word} {len(self.steps)}"
            )
            for attr, text in (
                ("_language_heading", "Idioma"),
                ("_language_subtitle", "Selecciona el idioma de la interfaz."),
            ):
                label = getattr(self, attr, None)
                if label and label.winfo_exists():
                    label.config(text=self.tr(text))
            self.back_btn.config(text=self.tr("Atrás"))
            self.next_btn.config(text=self.tr("Continuar"))
            self._update_nav()
        # Update the existing selector in place; rebuilding the page would
        # replay its entrance transition and feel like a UI reset.
        t = self.theme
        for row, label, row_language, hovered in getattr(self, "_language_rows", []):
            selected = row_language == language
            bg = t["accent"] if selected else (
                t["secondary_bg"] if hovered.get("hovered", False) else t["card"]
            )
            fg = t["accent_text"] if selected else t["text"]
            row.config(bg=bg)
            label.config(bg=bg, fg=fg)
        self._animate_language_outline()

    def _draw_language_outline(self, scale=1.0, progress=1.0):
        canvas = getattr(self, "_language_outline", None)
        if not canvas or not canvas.winfo_exists():
            return
        if not self.language_selected:
            return
        import math
        width = max(1, canvas.winfo_reqwidth())
        height = max(1, canvas.winfo_reqheight())
        cx, cy = width / 2.0, height / 2.0
        half_w, half_h = (width - 5) * scale / 2.0, (height - 5) * scale / 2.0
        x1, y1, x2, y2 = cx - half_w, cy - half_h, cx + half_w, cy + half_h
        radius = min(12.0, half_w / 3.0, half_h / 3.0)
        points = []
        # Explicit quarter-circle samples make the blue outline reliably
        # rounded across Tk versions (Canvas polygon smoothing varies).
        for center_x, center_y, start_angle in (
            (x2 - radius, y1 + radius, -90),
            (x2 - radius, y2 - radius, 0),
            (x1 + radius, y2 - radius, 90),
            (x1 + radius, y1 + radius, 180),
        ):
            for n in range(7):
                angle = math.radians(start_angle + n * 15)
                points.extend((
                    center_x + radius * math.cos(angle),
                    center_y + radius * math.sin(angle),
                ))
        points.extend(points[:2])
        color = _blend_hex(self.theme["line"], "#379EDB", progress * 0.72)
        item = getattr(self, "_language_outline_item", None)
        try:
            if item and canvas.type(item):
                canvas.coords(item, *points)
                canvas.itemconfigure(
                    item,
                    fill=color,
                    width=1.0 + 4.0 * progress if self.language_selected else 1.0,
                )
                return
        except tk.TclError:
            pass
        self._language_outline_item = canvas.create_line(
            *points, fill=color,
            width=1.0 + 4.0 * progress if self.language_selected else 1.0,
            capstyle="round", joinstyle="round",
        )

    def _animate_language_outline(self):
        self._language_outline_active = True
        if getattr(self, "_language_outline_animated", False):
            pending = getattr(self, "_language_outline_after", None)
            if pending:
                try:
                    self.root.after_cancel(pending)
                except tk.TclError:
                    pass
                self._language_outline_after = None
            self._draw_language_outline(1.0, 1.0)
            return
        self._language_outline_animated = True
        if getattr(self, "_language_outline_after", None):
            try:
                self.root.after_cancel(self._language_outline_after)
            except tk.TclError:
                pass
        # Fade/strengthen the cyan as the outline scales down to its resting size.
        frames = ((1.07, 0.18), (1.05, 0.38), (1.03, 0.68), (1.01, 0.88), (1.0, 1.0))

        def frame(index=0):
            if not getattr(self, "_language_outline_active", False):
                return
            scale, progress = frames[index]
            self._draw_language_outline(scale, progress)
            if index + 1 < len(frames):
                self._language_outline_after = self.root.after(24, lambda: frame(index + 1))
            else:
                self._language_outline_after = None

        frame()

    def _open_folder(self, path):
        try:
            if platform.system() == "Darwin":
                subprocess.run(["open", path])
            elif platform.system() == "Windows":
                os.startfile(path)
            else:
                subprocess.run(["xdg-open", path])
        except Exception as e:
            messagebox.showerror("Error", str(e))

    def _log(self, msg):
        self.queue.put(("log", sanitize_visible_text(msg)))

    def _drain_queue(self):
        pending_logs = []

        def flush_logs():
            if not pending_logs:
                return
            batches = pending_logs[:]
            pending_logs.clear()
            if not (hasattr(self, "log_box") and self.log_box):
                return
            try:
                text = "".join(sanitize_visible_text(self.tr(line)) + "\n" for line in batches)
                self.log_box.configure(state="normal")
                self.log_box.insert("end", text)
                self.log_box.see("end")
                self.log_box.configure(state="disabled")
            except Exception:
                pass

        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "log":
                    pending_logs.append(payload)
                    continue
                flush_logs()
                if kind == "detect_done":
                    report = self._coerce_hardware_report(payload)
                    if not report:
                        self.hw_report = None
                        self.detect_complete = False
                        self.detect_started = False
                        self.busy = False
                        self.status_text.set(self.tr("Ocurrió un error."))
                        if self.current_step == 3:
                            self.detect_bar.stop()
                            self.detect_status.configure(text=self.tr("Ocurrió un error."))
                            self._set_detect_details_expanded(True)
                            pending_logs.append("No se pudo leer el informe de hardware.")
                            flush_logs()
                        messagebox.showerror("Error", self.tr("No se pudo leer el informe de hardware."))
                        if self.current_step != 3:
                            self._update_nav()
                        continue
                    self.hw_report = report
                    self.backend.hardware_report = report
                    self.detect_complete = True
                    self.detect_started = True
                    self.busy = False
                    if self.current_step == 3:
                        self._clear_detect_page()
                        self._page_detect_intro()
                        self._update_nav()
                    else:
                        self._show_step(3)
                elif kind == "compat_done":
                    self._compat_info = payload
                    self._show_step(4)
                elif kind == "prepare_done":
                    self.prepare_info = payload
                    self._show_step(5)
                elif kind in ("usb_map_done", "usb_refresh_done"):
                    self._accept_usb_snapshot(payload)
                    self.busy = False
                    if self.current_step == 6:
                        self._render_usb_ports()
                    self.status_text.set(self.tr("Detección USB actualizada."))
                    self._update_nav()
                elif kind == "build_progress":
                    msg, val, *rest = payload
                    self._handle_build_progress(msg, val, rest[0] if rest else None)
                elif kind == "build_done":
                    self._build_done_pending = True
                    self._build_done_payload = payload
                    if getattr(self, "_build_reset_requested", False) and not getattr(self, "_build_reset_done", False):
                        self._build_recovery_target = 100.0
                    self._maybe_show_build_done()
                elif kind == "error":
                    self.busy = False
                    self.status_text.set(self.tr("Ocurrió un error."))
                    detection_error = self.current_step == 3
                    if detection_error:
                        self.detect_bar.stop()
                        self.detect_status.configure(text=self.tr("Ocurrió un error."))
                        self._set_detect_details_expanded(True)
                        pending_logs.append(str(payload))
                        flush_logs()
                    messagebox.showerror("Error", sanitize_visible_text(payload))
                    # Return to a safe screen
                    if self.current_step == 4:
                        self._show_step(4)
                    elif self.current_step == 6:
                        self._show_step(6)
                    elif self.current_step == 7:
                        self._show_step(7)
                    else:
                        self._update_nav()
        except queue.Empty:
            pass
        flush_logs()
        self.root.after(100, self._drain_queue)

    def _run_async(self, fn, done_kind):
        def worker():
            try:
                res = fn()
                self.queue.put((done_kind, res))
            except Exception:
                self.queue.put(("error", traceback.format_exc()))
            finally:
                self.busy = False
        self.busy = True
        self._update_nav()
        threading.Thread(target=worker, daemon=True).start()

    # ---------- Pages ----------

    def _apple_mark(self, parent, size=92):
        """Show the supplied static apple logo image, recolored for the active theme."""
        t = self.theme
        size = max(1, int(round(size)))
        canvas = tk.Canvas(parent, width=size, height=size, bg=t["bg"], highlightthickness=0)
        theme_key = "dark" if t.get("bg") == DARK.get("bg") else "light"
        sizes = APPLE_LOGO_PNG.get(theme_key, {})
        chosen = None
        if sizes:
            chosen = size if size in sizes else min(sizes, key=lambda s: abs(s - size))
        photo = None
        if chosen is not None:
            try:
                cache = getattr(self, "_logo_photo_cache", None)
                if cache is None:
                    cache = {}
                    self._logo_photo_cache = cache
                cache_key = (theme_key, chosen)
                photo = cache.get(cache_key)
                if photo is None:
                    photo = tk.PhotoImage(master=self.root, data=sizes[chosen], format="png")
                    cache[cache_key] = photo
                shown = photo
                if chosen != size:
                    # Defensive scaling if an unlisted size is requested later.
                    if chosen > size:
                        shown = photo.subsample(max(1, round(chosen / size)))
                    else:
                        shown = photo.zoom(max(1, round(size / chosen)))
                canvas._logo_photo = shown
                canvas._logo_source_photo = photo
                canvas.create_image(size / 2, size / 2, image=shown, anchor="center")
            except Exception:
                photo = None
                try:
                    for item in canvas.find_all():
                        canvas.delete(item)
                except Exception:
                    pass
        if photo is None:
            # Vector fallback for Tk builds without PNG support.
            scale = size / 92
            y_off = 6
            body = [47, 31, 41, 27, 35, 25, 28, 27, 22, 32, 18, 40, 17, 49, 19, 59, 23, 68, 29, 77, 36, 80, 43, 77, 48, 74, 54, 77, 61, 79, 68, 73, 74, 64, 78, 55, 78, 49, 75, 43, 70, 39, 64, 38, 58, 40, 52, 43, 47, 39]
            leaf = [48, 25, 49, 18, 55, 11, 64, 7, 68, 7, 67, 14, 63, 20, 57, 24, 51, 27]
            body_coords = []
            for i, value in enumerate(body):
                body_coords.append(value * scale + (y_off if i % 2 else 0))
            leaf_coords = []
            for i, value in enumerate(leaf):
                leaf_coords.append(value * scale + (y_off if i % 2 else 0))
            canvas.create_polygon(*body_coords, smooth=True, splinesteps=36,
                                  fill=t["text"], outline=t["text"])
            canvas.create_polygon(*leaf_coords, smooth=True, splinesteps=24,
                                  fill=t["accent"], outline=t["accent"])
            bite = 14 * scale
            canvas.create_oval(70 * scale, 38 * scale + y_off, (70 + bite) * scale, (38 + bite) * scale + y_off,
                               fill=t["bg"], outline=t["bg"])
        return canvas

    def _globe_mark(self, parent, size=78):
        """Show the static language globe icon in the same blue as the UI."""
        t = self.theme
        size = max(1, int(round(size)))
        canvas = tk.Canvas(parent, width=size, height=size, bg=t["bg"],
                           highlightthickness=0, bd=0, relief="flat")
        theme_key = "dark" if t.get("bg") == DARK.get("bg") else "light"
        sizes = GLOBE_ICON_PNG.get(theme_key, {})
        chosen = min(sizes, key=lambda s: abs(s - size)) if sizes else None
        photo = None
        if chosen is not None and chosen == size:
            try:
                cache = getattr(self, "_globe_photo_cache", None)
                if cache is None:
                    cache = {}
                    self._globe_photo_cache = cache
                cache_key = (theme_key, chosen)
                photo = cache.get(cache_key)
                if photo is None:
                    photo = tk.PhotoImage(master=self.root, data=sizes[chosen], format="png")
                    cache[cache_key] = photo
                canvas._globe_photo = photo
                canvas._globe_source_photo = photo
                canvas.create_image(size / 2, size / 2, image=photo, anchor="center")
            except Exception:
                photo = None
                try:
                    for item in canvas.find_all():
                        canvas.delete(item)
                except Exception:
                    pass
        if photo is None:
            # Vector fallback if Tk cannot load the embedded PNG.
            c = t["accent"]
            lw = max(1, round(size / 26))
            m = max(2.5, size * 0.1) + lw
            x1, y1, x2, y2 = m, m, size - m, size - m
            cx, cy = size / 2, size / 2
            radius = max(1, (x2 - x1) / 2)
            canvas.create_oval(x1, y1, x2, y2, outline=c, width=lw)
            canvas.create_oval(cx - radius * 0.45, y1, cx + radius * 0.45, y2, outline=c, width=lw)
            canvas.create_line(x1, cy, x2, cy, fill=c, width=lw)
            canvas.create_line(cx, y1, cx, y2, fill=c, width=lw)
        return canvas

    def _hand_mark(self, parent, size=60):
        """Show the static terms raised-hand icon in the same blue as the UI."""
        t = self.theme
        size = max(1, int(round(size)))
        canvas = tk.Canvas(parent, width=size, height=size, bg=t["bg"],
                           highlightthickness=0, bd=0, relief="flat")
        theme_key = "dark" if t.get("bg") == DARK.get("bg") else "light"
        sizes = HAND_ICON_PNG.get(theme_key, {})
        chosen = min(sizes, key=lambda s: abs(s - size)) if sizes else None
        photo = None
        if chosen is not None:
            try:
                cache = getattr(self, "_hand_photo_cache", None)
                if cache is None:
                    cache = {}
                    self._hand_photo_cache = cache
                cache_key = (theme_key, chosen)
                photo = cache.get(cache_key)
                if photo is None:
                    photo = tk.PhotoImage(master=self.root, data=sizes[chosen], format="png")
                    cache[cache_key] = photo
                shown = photo
                if chosen != size:
                    if chosen > size:
                        shown = photo.subsample(max(1, round(chosen / size)))
                    else:
                        shown = photo.zoom(max(1, round(size / chosen)))
                canvas._hand_photo = shown
                canvas._hand_source_photo = photo
                canvas.create_image(size / 2, size / 2, image=shown, anchor="center")
            except Exception:
                photo = None
                try:
                    for item in canvas.find_all():
                        canvas.delete(item)
                except Exception:
                    pass
        if photo is None:
            # Simplified vector fallback if Tk cannot load the embedded PNG.
            c = t["accent"]
            s = size / 60.0
            canvas.create_oval(9 * s, 24 * s, 42 * s, 58 * s, fill=c, outline=c)
            for x, top, bottom in ((13.5, 10, 35), (21.8, 3, 35), (30.0, 2.5, 35), (38.2, 5, 35)):
                canvas.create_oval((x - 3.1) * s, top * s, (x + 3.1) * s, bottom * s,
                                   fill=c, outline=c)
            thumb = [39, 44, 45, 32, 50, 27, 54, 28, 54, 34, 51, 39, 43, 49]
            canvas.create_polygon(*[v * s for v in thumb], smooth=True, splinesteps=24,
                                  fill=c, outline=c)
        return canvas

    def _cpu_mark(self, parent, size=64):
        """Show the static hardware CPU chip icon in the same blue as the UI."""
        t = self.theme
        size = max(1, int(round(size)))
        canvas = tk.Canvas(parent, width=size, height=size, bg=t["bg"],
                           highlightthickness=0, bd=0, relief="flat")
        theme_key = "dark" if t.get("bg") == DARK.get("bg") else "light"
        sizes = CPU_ICON_PNG.get(theme_key, {})
        chosen = min(sizes, key=lambda s: abs(s - size)) if sizes else None
        photo = None
        if chosen is not None and chosen == size:
            try:
                cache = getattr(self, "_cpu_photo_cache", None)
                if cache is None:
                    cache = {}
                    self._cpu_photo_cache = cache
                cache_key = (theme_key, chosen)
                photo = cache.get(cache_key)
                if photo is None:
                    photo = tk.PhotoImage(master=self.root, data=sizes[chosen], format="png")
                    cache[cache_key] = photo
                canvas._cpu_photo = photo
                canvas._cpu_source_photo = photo
                canvas.create_image(size / 2, size / 2, image=photo, anchor="center")
            except Exception:
                photo = None
                try:
                    for item in canvas.find_all():
                        canvas.delete(item)
                except Exception:
                    pass
        if photo is None:
            # Simplified vector fallback if Tk cannot load the embedded PNG.
            # Uses filled rectangles only so every item stays inside the canvas.
            c = t["accent"]
            s = size / 64.0
            r = max(2, round(3.2 * s))
            def box(x1, y1, x2, y2, color):
                canvas.create_rectangle(x1 * s, y1 * s, x2 * s, y2 * s,
                                        fill=color, outline=color)
            # Chip body: outer frame and inner core, both drawn as rings.
            box(12, 12, 52, 52, c)
            if 40 * s > 2 * r + 1:
                box(12 + r / s, 12 + r / s, 52 - r / s, 52 - r / s, t["bg"])
                box(23, 23, 41, 41, c)
                if 18 * s > 2 * r + 1:
                    box(23 + r / s, 23 + r / s, 41 - r / s, 41 - r / s, t["bg"])
            # Pins on all four sides.
            for p in (22, 32, 42):
                box(p - r / (2 * s), 5, p + r / (2 * s), 13, c)
                box(p - r / (2 * s), 51, p + r / (2 * s), 59, c)
                box(5, p - r / (2 * s), 13, p + r / (2 * s), c)
                box(51, p - r / (2 * s), 59, p + r / (2 * s), c)
        return canvas

    def _page_welcome(self):
        t = self.theme
        frame = tk.Frame(self.content, bg=t["bg"])
        frame.place(relx=0.5, rely=0.5, anchor="center")

        logo = self._apple_mark(frame, 88)
        logo.pack()

        tk.Label(frame, text="Asistente macOS", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 30, "bold")).pack(pady=(8, 6))
        tk.Label(frame, text="Bienvenido.", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 20, "bold")).pack(pady=(0, 16))
        tk.Label(frame,
                 text="Este asistente te guiará para detectar tu hardware y generar una EFI de arranque\nlista para usar, con una configuración automática y segura.",
                 bg=t["bg"], fg=t["muted"], font=(UI_FONT, 14), justify="center", wraplength=560).pack(pady=(0, 8))

        tk.Label(frame, text="Pulsa Continuar para empezar.", bg=t["bg"], fg=t["muted"],
                 font=(UI_FONT, 13)).pack(pady=(12, 0))

    def _page_language(self):
        import math
        t = self.theme
        frame = tk.Frame(self.content, bg=t["bg"])
        frame.place(relx=0.5, rely=0.5, anchor="center")

        self._globe_mark(frame, 96).pack(pady=(0, 2))
        self._language_heading = tk.Label(
            frame, text=self.tr("Idioma"), bg=t["bg"], fg=t["text"],
            font=(UI_DISPLAY_FONT, 24, "bold")
        )
        self._language_heading.pack(pady=(0, 2))
        self._language_subtitle = tk.Label(
            frame, text=self.tr("Selecciona el idioma de la interfaz."),
            bg=t["bg"], fg=t["muted"], font=(UI_FONT, 13)
        )
        self._language_subtitle.pack(pady=(0, 4))

        # Scrollable single-column language list with compact lettering.
        visible_rows = 8
        row_height = 24
        list_height = visible_rows * row_height
        outline_host = tk.Frame(
            frame, bg=t["bg"], width=286, height=list_height + 26
        )
        outline_host.pack_propagate(False)
        outline_host.pack()
        # One canvas paints both outlines: the blue one is drawn last, above
        # the gray panel edge, so the two borders touch cleanly.
        panel = tk.Canvas(
            outline_host, bg=t["bg"], highlightthickness=0, bd=0,
            width=268, height=list_height + 16
        )
        panel.place(x=9, y=5, width=268, height=list_height + 16)
        self._language_outline = panel
        self._language_outline_item = None
        self._language_outline_active = self.language_selected
        panel_points = []
        panel_radius = 9.0
        for center_x, center_y, start_angle in (
            (268 - 5.5 - panel_radius, 5.5 + panel_radius, -90),
            (268 - 5.5 - panel_radius, list_height + 16 - 5.5 - panel_radius, 0),
            (5.5 + panel_radius, list_height + 16 - 5.5 - panel_radius, 90),
            (5.5 + panel_radius, 5.5 + panel_radius, 180),
        ):
            for n in range(7):
                angle = math.radians(start_angle + n * 15)
                panel_points.extend((
                    center_x + panel_radius * math.cos(angle),
                    center_y + panel_radius * math.sin(angle),
                ))
        panel.create_polygon(
            *panel_points, fill=t["card"], outline=t["line"], width=1,
        )
        self._draw_language_outline(1.0 if self.language_selected else 0.0)

        card = tk.Frame(outline_host, bg=t["card"], bd=0, highlightthickness=0)
        card.place(x=17, y=13, width=252, height=list_height)
        list_canvas = tk.Canvas(card, bg=t["card"], highlightthickness=0, bd=0,
                                width=238, height=list_height,
                                yscrollincrement=row_height)
        list_scroll = PillScrollbar(
            card, orient="vertical", command=list_canvas.yview, theme=t, bg=t["card"]
        )
        list_scroll.place(x=238, y=0, width=14, height=list_height)
        list_canvas.place(x=0, y=0, width=238, height=list_height)
        rows_inner = tk.Frame(list_canvas, bg=t["card"])
        rows_win = list_canvas.create_window((0, 0), window=rows_inner, anchor="nw")
        list_canvas.configure(yscrollcommand=list_scroll.set)

        def sync_scroll(_e=None):
            list_canvas.configure(scrollregion=list_canvas.bbox("all"))
        def fit_width(e):
            list_canvas.itemconfigure(rows_win, width=e.width)
        rows_inner.bind("<Configure>", sync_scroll)
        list_canvas.bind("<Configure>", fit_width)

        def scroll_list(event):
            num = getattr(event, "num", None)
            if num == 4:
                step = -1
            elif num == 5:
                step = 1
            else:
                delta = getattr(event, "delta", 0)
                if not delta:
                    return
                step = -1 if delta > 0 else 1
                if abs(delta) >= 120:
                    step *= max(1, abs(delta) // 120)
            list_canvas.yview_scroll(step, "units")

        selected_index = 0
        self._language_rows = []
        for i, lang in enumerate(UI_LANGUAGES):
            def make_cmd(l=lang):
                return lambda e=None: self._select_language(l)
            is_sel = self.lang.get() == lang
            if is_sel:
                selected_index = i
            row_bg = t["accent"] if is_sel else t["card"]
            fg = t["accent_text"] if is_sel else t["text"]
            row = tk.Frame(rows_inner, bg=row_bg, height=row_height)
            row.pack_propagate(False)
            row.pack(fill="x")
            lbl = tk.Label(row, text=lang, bg=row_bg, fg=fg,
                           font=(UI_FONT, 10), anchor="center", cursor="hand2")
            lbl.pack(fill="both", expand=True)
            row_state = {"hovered": False}
            self._language_rows.append((row, lbl, lang, row_state))
            for widget in (row, lbl):
                widget.bind("<Button-1>", make_cmd())
                widget.bind("<MouseWheel>", scroll_list)
                widget.bind("<Button-4>", scroll_list)
                widget.bind("<Button-5>", scroll_list)
            def hover_on(e, r=row, w=lbl, l=lang, state=row_state):
                state["hovered"] = True
                if self.lang.get() != l:
                    r.config(bg=t["secondary_bg"])
                    w.config(bg=t["secondary_bg"])
            def hover_off(e, r=row, w=lbl, l=lang, state=row_state):
                state["hovered"] = False
                if self.lang.get() != l:
                    r.config(bg=t["card"])
                    w.config(bg=t["card"])
            for widget in (row, lbl):
                widget.bind("<Enter>", hover_on)
                widget.bind("<Leave>", hover_off)
        for widget in (list_canvas, rows_inner):
            widget.bind("<MouseWheel>", scroll_list)
            widget.bind("<Button-4>", scroll_list)
            widget.bind("<Button-5>", scroll_list)

        # Keep the selected language visible when returning to this page.
        if selected_index >= visible_rows:
            def show_selected():
                if list_canvas.winfo_exists():
                    list_canvas.yview_moveto(1.0)
            self.root.after_idle(show_selected)

    def _page_terms(self):
        t = self.theme
        outer = tk.Frame(self.content, bg=t["bg"])
        outer.pack(fill="both", expand=True)

        self._hand_mark(outer, 60).pack(pady=(2, 0))
        tk.Label(outer, text="Términos y avisos importantes", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 24, "bold")).pack(pady=(2, 4))
        tk.Label(outer, text="Lee esto antes de continuar.", bg=t["bg"], fg=t["muted"],
                 font=(UI_FONT, 13)).pack(pady=(0, 10))

        card = self._card(outer)
        # smaller card; don't eat the whole screen
        card.pack(fill="x", padx=60, pady=(0, 8))

        if self.lang.get() == "English":
            text = (
                "• This assistant generates and configures a bootable EFI for macOS.\n\n"
                "• Compatibility is not guaranteed, and the system may not boot on the first attempt.\n\n"
                "• Results depend on the actual hardware and system configuration (BIOS/UEFI, devices, and more).\n\n"
                "• Review generated files before using them. You are responsible for how you use the EFI.\n\n"
                "• Follow applicable Apple and third-party component licenses and terms.\n\n"
                "• This tool does not install macOS or modify partitions; it only generates the EFI."
            )
        else:
            text = (
                "• Este asistente sirve para generar y configurar una EFI de arranque para macOS.\n\n"
                "• No garantiza que todos los equipos sean compatibles ni que el sistema arranque a la primera.\n\n"
                "• Los resultados dependen del hardware real y de la configuración del equipo (BIOS/UEFI, dispositivos, etc.).\n\n"
                "• Debes revisar los archivos generados antes de usarlos. Eres responsable del uso que hagas de la EFI.\n\n"
                "• Respeta las licencias y condiciones aplicables de Apple y de los componentes de terceros utilizados.\n\n"
                "• Esta herramienta no instala macOS ni modifica particiones; solo genera la EFI."
            )

        text_wrap = tk.Frame(card, bg=t["card"])
        text_wrap.pack(fill="x", padx=14, pady=10)
        txt = tk.Text(text_wrap, height=8, wrap="word", bg=t["card"], fg=t["text"],
                      font=(UI_FONT, 12), bd=0, highlightthickness=0,
                      padx=6, pady=6)
        scrollbar = PillScrollbar(text_wrap, orient="vertical", command=txt.yview, theme=t)
        txt.configure(yscrollcommand=scrollbar.set)
        txt.insert("1.0", text)
        txt.configure(state="disabled")
        txt.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        agree_row = tk.Frame(outer, bg=t["bg"])
        agree_row.pack(pady=(8, 0))
        cb = RoundedCheckBox(agree_row, text="He leído y acepto continuar bajo mi responsabilidad.",
                             variable=self.accepted, command=self._update_nav, theme=t,
                             bg=t["bg"], fg=t["text"], font=(UI_FONT, 12))
        cb.pack()

    def _clear_detect_page(self):
        self._clear_content()

    def _has_hw_report(self):
        return isinstance(self.hw_report, dict) and bool(self.hw_report)

    def _coerce_hardware_report(self, payload):
        """Return a parsed hardware report dict from a worker result.

        Windows detection historically returned the Report.json path instead
        of the report itself; accept a dict, a backend report, a path, or a
        JSON string without letting a non-dict reach the summary page.
        """
        def valid(value):
            return isinstance(value, dict) and bool(value)

        if valid(payload):
            return payload
        backend_report = getattr(self.backend, "hardware_report", None)
        if valid(backend_report):
            return backend_report
        candidates = []
        if isinstance(payload, str):
            candidates.append(payload)
        backend_path = getattr(self.backend, "hardware_report_path", None)
        if isinstance(backend_path, str):
            candidates.append(backend_path)
        for candidate in candidates:
            text = candidate.strip()
            if not text:
                continue
            if os.path.isfile(text):
                try:
                    with open(text, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                    if valid(data):
                        return data
                except Exception:
                    pass
            try:
                data = json.loads(text)
                if valid(data):
                    return data
            except Exception:
                pass
        return None

    def _begin_inline_detection(self, work=None):
        if self.busy:
            return
        self.detect_complete = False
        self.detect_started = True
        self.hw_report = None
        self._clear_detect_page()
        self._page_detecting()
        self._update_nav()
        if work is None:
            self._start_detection()
        else:
            self._run_async(work, "detect_done")

    def _click_detect(self):
        self._begin_inline_detection()

    def _click_export_windows(self):
        def work():
            self.queue.put(("log", "Generando informe completo del hardware..."))
            report_path = self.backend.export_report_windows()
            self.queue.put(("log", "Informe completo del hardware cargado."))
            return self.backend.hardware_report or report_path
        self._begin_inline_detection(work)

    def _click_load_report(self):
        path = filedialog.askopenfilename(title=self.tr("Seleccionar Report.json"), filetypes=[(self.tr("JSON"), "*.json"), (self.tr("Todos"), "*.*")])
        if not path:
            return
        def work():
            self.queue.put(("log", "Cargando Report.json..."))
            report = self.backend.load_report(path)
            self.queue.put(("log", "Reporte cargado correctamente."))
            return report
        self._begin_inline_detection(work)

    def _render_inline_hardware_summary(self):
        t = self.theme
        outer = tk.Frame(self.content, bg=t["bg"])
        outer.pack(fill="both", expand=True)

        self._cpu_mark(outer, 56).pack(pady=(2, 0))
        tk.Label(outer, text="Resumen del hardware", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 24, "bold")).pack(pady=(0, 1))
        tk.Label(outer, text="Hardware detectado correctamente.", bg=t["bg"], fg=t["muted"],
                 font=(UI_FONT, 12)).pack(pady=(0, 7))

        card = self._card(outer)
        card.pack(fill="both", expand=True, padx=20, pady=(0, 4))
        canvas = tk.Canvas(card, bg=t["card"], highlightthickness=0, height=270)
        scroll = PillScrollbar(card, orient="vertical", command=canvas.yview, theme=t)
        inner = tk.Frame(canvas, bg=t["card"])
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        canvas.pack(side="left", fill="both", expand=True, padx=8, pady=8)
        scroll.pack(side="right", fill="y")

        report = self.hw_report if isinstance(self.hw_report, dict) else {}
        rows = self._summary_rows(report)
        for i, (label, value) in enumerate(rows):
            row = tk.Frame(inner, bg=t["card"])
            row.pack(fill="x", padx=10, pady=5)
            tk.Label(row, text=label, bg=t["card"], fg=t["muted"],
                     font=(UI_FONT, 11, "bold"), width=18, anchor="w").pack(side="left")
            val = tk.Label(row, text=value, bg=t["card"], fg=t["text"],
                           font=(UI_FONT, 11), anchor="w", justify="left", wraplength=560)
            val.pack(side="left", fill="x", expand=True)
            self._wrap_labels.append((val, 260))
            if i < len(rows) - 1:
                tk.Frame(inner, bg=t["line"], height=1).pack(fill="x", padx=10)

    def _page_detect_intro(self):
        t = self.theme

        if self.detect_complete and self._has_hw_report():
            self._clear_detect_page()
            self._render_inline_hardware_summary()
            self._update_nav()
            return

        if self.detect_started and self.busy:
            self._clear_detect_page()
            self._page_detecting()
            self._update_nav()
            return

        frame = tk.Frame(self.content, bg=t["bg"])
        frame.place(relx=0.5, rely=0.44, anchor="center")

        self._cpu_mark(frame, 64).pack(pady=(0, 2))

        tk.Label(frame, text="Detectar tu hardware", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 26, "bold")).pack(pady=(4, 6))
        tk.Label(frame,
                 text="Este asistente analizará este equipo para identificar la CPU, GPU, red, audio, almacenamiento y otros componentes.",
                 bg=t["bg"], fg=t["muted"], font=(UI_FONT, 14), justify="center", wraplength=580).pack(pady=(0, 14))

        # Main centered blue button; it disappears while and after detection.
        self._make_button(frame, "Detectar hardware", secondary=False, command=self._click_detect).pack(pady=(10, 8))

        # Optional import/export links remain secondary.
        links = tk.Frame(frame, bg=t["bg"])
        links.pack(pady=(0, 4))
        if platform.system() == "Windows":
            lbl = tk.Label(links, text="Crear informe completo del hardware", bg=t["bg"], fg=t["muted"],
                           font=(UI_FONT, 11, "underline"), cursor="hand2")
            lbl.pack(side="left", padx=10)
            lbl.bind("<Button-1>", lambda e: self._click_export_windows())
        lbl = tk.Label(links, text="Cargar un reporte de hardware (Report.json)", bg=t["bg"], fg=t["muted"],
                       font=(UI_FONT, 11, "underline"), cursor="hand2")
        lbl.pack(side="left", padx=10)
        lbl.bind("<Button-1>", lambda e: self._click_load_report())

    def _page_detecting(self):
        t = self.theme
        frame = tk.Frame(self.content, bg=t["bg"])
        frame.place(relx=0.5, rely=0.47, anchor="center")

        self._cpu_mark(frame, 48).pack(pady=(0, 2))
        tk.Label(frame, text="Analizando el hardware", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 24, "bold")).pack(pady=(0, 10))
        tk.Label(frame, text="Esto puede tardar unos segundos. No cierres la ventana.",
                 bg=t["bg"], fg=t["muted"], font=(UI_FONT, 14)).pack(pady=(0, 20))

        self.detect_bar = PillProgressbar(frame, mode="indeterminate", length=380,
                                          theme=t, bg=t["bg"])
        self.detect_bar.pack(pady=10)
        self.detect_bar.start(14)

        self.detect_status = tk.Label(frame, text="Iniciando detección...", bg=t["bg"], fg=t["muted"],
                                      font=(UI_FONT, 12))
        self.detect_status.pack(pady=(10, 0))
        self._animate_detecting_status(0)

        details_toggle = tk.Label(
            frame, text=self.tr("Ver detalles"), bg=t["bg"], fg=t["muted"],
            font=(UI_FONT, 10), cursor="hand2",
        )
        details_toggle.pack(pady=(8, 0))
        details_toggle.bind("<Button-1>", lambda _event: self._toggle_detect_details())
        self._detect_details_toggle = details_toggle
        self._detect_details_open = False
        self._detect_details_after = None
        self._detect_log_panel = tk.Frame(frame, bg=t["bg"], height=0)
        self._detect_log_panel.pack(fill="x", pady=(5, 0))
        self._detect_log_panel.pack_propagate(False)

        # Keep the complete live Text widget mounted even when clipped closed.
        self.detect_log_wrap, self.log_box = self._rounded_text_box(
            self._detect_log_panel, height=6, width=74
        )
        self.detect_log_wrap.pack(fill="both", expand=True)
        self.log_box.insert("end", self.tr("Preparando...\n"))
        self.log_box.configure(state="disabled")

    def _toggle_detect_details(self):
        self._set_detect_details_expanded(
            not getattr(self, "_detect_details_open", False)
        )

    def _set_detect_details_expanded(self, expanded):
        panel = getattr(self, "_detect_log_panel", None)
        toggle = getattr(self, "_detect_details_toggle", None)
        if panel is None or toggle is None:
            return
        try:
            if not panel.winfo_exists() or not toggle.winfo_exists():
                return
        except tk.TclError:
            return

        expanded = bool(expanded)
        self._detect_details_open = expanded
        toggle.configure(
            text=self.tr("Ocultar detalles" if expanded else "Ver detalles")
        )
        if expanded:
            try:
                self.log_box.see("end")
                target = max(110, min(190, self.detect_log_wrap._outer.winfo_reqheight()))
            except (tk.TclError, AttributeError):
                target = 140
        else:
            target = 0

        pending = getattr(self, "_detect_details_after", None)
        if pending is not None:
            try:
                self.root.after_cancel(pending)
            except tk.TclError:
                pass
            self._detect_details_after = None
        try:
            start = max(0, panel.winfo_height())
        except tk.TclError:
            start = 0
        steps = 10

        def animate(index=0):
            try:
                if not panel.winfo_exists():
                    return
                fraction = min(1.0, index / float(steps))
                # Brief ease-out keeps the panel responsive without affecting
                # the running detection worker or its log stream.
                eased = 1.0 - (1.0 - fraction) ** 2
                height = round(start + (target - start) * eased)
                panel.configure(height=max(0, height))
                if index < steps:
                    self._detect_details_after = self.root.after(
                        16, lambda: animate(index + 1)
                    )
                else:
                    self._detect_details_after = None
                    panel.configure(height=target)
            except tk.TclError:
                self._detect_details_after = None

        animate()

    def _animate_detecting_status(self, phase):
        try:
            if not getattr(self, "detect_status", None) or not self.detect_status.winfo_exists():
                return
            base = self.tr("Iniciando detección")
            self.detect_status.config(text=base + "." * (phase % 4))
            self.root.after(360, lambda: self._animate_detecting_status(phase + 1))
        except tk.TclError:
            return

    def _start_detection(self):
        def work():
            self.queue.put(("log", "Detectando componentes..."))
            report = self.backend.detect_hardware()
            self.queue.put(("log", "Detección completada."))
            return report
        self._run_async(work, "detect_done")

    def _page_summary(self):
        t = self.theme
        outer = tk.Frame(self.content, bg=t["bg"])
        outer.pack(fill="both", expand=True)

        tk.Label(outer, text="Resumen del hardware", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 24, "bold")).pack(pady=(6, 4))
        tk.Label(outer, text="Revisa la información detectada. Se usará para configurar la EFI automáticamente.",
                 bg=t["bg"], fg=t["muted"], font=(UI_FONT, 13)).pack(pady=(0, 14))

        card = self._card(outer)
        card.pack(fill="both", expand=True, padx=20, pady=(0, 8))

        # Scrollable area
        canvas = tk.Canvas(card, bg=t["card"], highlightthickness=0)
        scroll = PillScrollbar(card, orient="vertical", command=canvas.yview, theme=t)
        inner = tk.Frame(canvas, bg=t["card"])
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True, padx=10, pady=10)
        scroll.pack(side="right", fill="y")

        report = self.hw_report if isinstance(self.hw_report, dict) else {}
        rows = self._summary_rows(report)
        for i, (label, value) in enumerate(rows):
            row = tk.Frame(inner, bg=t["card"])
            row.pack(fill="x", padx=10, pady=6)
            tk.Label(row, text=label, bg=t["card"], fg=t["muted"], font=(UI_FONT, 12, "bold"),
                     width=18, anchor="w").pack(side="left")
            val_lbl = tk.Label(row, text=value, bg=t["card"], fg=t["text"], font=(UI_FONT, 12),
                     anchor="w", justify="left", wraplength=600)
            val_lbl.pack(side="left", fill="x", expand=True)
            self._wrap_labels.append((val_lbl, 260))
            if i < len(rows) - 1:
                tk.Frame(inner, bg=t["line"], height=1).pack(fill="x", padx=10)

    def _summary_rows(self, report):
        rows = []
        report = report if isinstance(report, dict) else {}
        english = self.lang.get() == "English"
        mb = _as_dict(report.get("Motherboard"))
        rows.append(("Motherboard" if english else "Placa base",
                     f"{mb.get('Name', '-')}  ({mb.get('Platform', '-')}, {mb.get('Chipset', '-')})"))
        cpu = _as_dict(report.get("CPU"))
        core_word = "cores" if english else "núcleos"
        rows.append(("CPU", f"{cpu.get('Processor Name', '-')}  ({cpu.get('Core Count', '?')} {core_word}, {cpu.get('Codename', '-')})"))
        gpus = _as_dict(report.get("GPU"))
        if gpus:
            rows.append(("GPU", "; ".join(str(name) for name in gpus.keys())))
        else:
            rows.append(("GPU", "Not detected" if english else "No detectada"))
        mem = report.get("Memory") or report.get("RAM") or {}
        if isinstance(mem, dict) and mem:
            rows.append(("Memory" if english else "Memoria", ", ".join(str(v) for v in mem.values())[:120]))
        # storage
        sc = _as_dict(report.get("Storage Controllers"))
        disks = []
        for controller in sc.values():
            if not isinstance(controller, dict):
                continue
            drives = controller.get("Disk Drives", [])
            if isinstance(drives, (list, tuple)):
                disks.extend(str(d) for d in drives)
            elif drives:
                disks.append(str(drives))
        rows.append(("Storage" if english else "Almacenamiento",
                     ", ".join(disks) if disks else ("None detected" if english else "No detectado")))
        net = _as_dict(report.get("Network"))
        rows.append(("Network" if english else "Red",
                     ", ".join(str(name) for name in net.keys()) if net else ("None detected" if english else "No detectada")))
        snd = _as_dict(report.get("Sound"))
        rows.append(("Audio", ", ".join(str(name) for name in snd.keys()) if snd else ("None detected" if english else "No detectado")))
        usb = _as_dict(report.get("USB Controllers"))
        rows.append(("USB", ", ".join(str(name) for name in usb.keys()) if usb else ("None detected" if english else "No detectado")))
        bt = _as_dict(report.get("Bluetooth"))
        rows.append(("Bluetooth", ", ".join(str(name) for name in bt.keys()) if bt else ("None detected" if english else "No detectado")))
        bios = _as_dict(report.get("BIOS"))
        rows.append(("Firmware", f"{bios.get('Firmware Type', '-')}  ·  Secure Boot: {bios.get('Secure Boot', '-')}"))
        return rows


    def _configuration_warnings(self, report=None):
        report = report or self.backend.hardware_report or self.hw_report or {}
        warnings = []
        if not report:
            return warnings

        compat_info = getattr(self, '_compat_info', None) or {}
        native = compat_info.get('native')
        oclp = compat_info.get('oclp')
        if compat_info and native is None and oclp is None:
            warnings.append({
                "title": "No hay versión de macOS compatible detectada",
                "detail": "Este hardware no tiene una versión de macOS soportada según la comprobación actual. Puedes continuar, pero la EFI podría no arrancar correctamente.",
            })
        if self.backend.needs_oclp:
            warnings.append({
                "title": "Se necesitan parches posteriores a la instalación",
                "detail": "Algunos componentes (gráficos/red/Wi‑Fi) necesitan parches posteriores a la instalación para funcionar con la versión de macOS elegida.",
            })

        cpu = report.get("CPU", {})
        if cpu and not cpu.get("Compatibility"):
            warnings.append({
                "title": "Compatibilidad de CPU no confirmada",
                "detail": f"No se pudo confirmar compatibilidad para: {cpu.get('Processor Name','CPU')}. Verifica manualmente antes de instalar.",
            })

        for name, props in report.get("GPU", {}).items():
            if not props.get("Compatibility"):
                warnings.append({
                    "title": "GPU sin soporte confirmado",
                    "detail": f"'{name}' no aparece como compatible. macOS podría arrancar sin aceleración gráfica o no arrancar.",
                })

        for name, props in report.get("Storage Controllers", {}).items():
            compat = props.get("Compatibility")
            if isinstance(compat, (list, tuple)) and len(compat) > 0 and compat[0] is None:
                warnings.append({
                    "title": "Controlador de almacenamiento incompatible",
                    "detail": f"'{name}' está marcado como incompatible. macOS no podrá instalarse en discos conectados a este controlador.",
                })

        bios = report.get("BIOS", {})
        firmware_type = (bios.get("Firmware Type") or "").strip().lower()
        if firmware_type and "uefi" not in firmware_type:
            warnings.append({
                "title": "El firmware no parece UEFI",
                "detail": f"Tipo de firmware detectado: {bios.get('Firmware Type')}. El arranque funciona mejor en sistemas UEFI. Revisa la configuración de tu BIOS/UEFI.",
            })

        secure_boot = bios.get("Secure Boot")
        if isinstance(secure_boot, str) and secure_boot.lower() in ("enabled", "on", "true"):
            warnings.append({
                "title": "Secure Boot puede estar activado",
                "detail": "Secure Boot está activado según el reporte. Para arrancar desde la EFI normalmente debe estar desactivado en BIOS/UEFI.",
            })

        disks = []
        for c in report.get("Storage Controllers", {}).values():
            for d in c.get("Disk Drives", []):
                disks.append(d)
        if report.get("Storage Controllers") and not disks:
            warnings.append({
                "title": "No se detectaron discos",
                "detail": "No se detectaron unidades de almacenamiento. Necesitas un disco compatible para instalar macOS.",
            })

        return warnings

    def _usb_format_warning(self, target):
        """Return (level, title, detail) if USB/target format looks problematic, else None."""
        try:
            target = os.path.abspath(target)
            if platform.system() == "Darwin":
                r = subprocess.run(["diskutil", "info", target], capture_output=True, text=True)
                out = r.stdout or ""
                fs = ""
                for line in out.splitlines():
                    if ":" in line:
                        k, v = line.split(":", 1)
                        k = k.strip().lower()
                        v = v.strip()
                        if k in ("file system personality", "type (bundle)"):
                            fs = fs or v
                fs_l = fs.lower()
                good = any(x in fs_l for x in ["ms-dos", "fat32", "fat16", "exfat", "efi"])
                bad = any(x in fs_l for x in ["apfs", "hfs", "ntfs", "ext"])
                if bad and not good:
                    return ("danger", "¡Alto! La memoria no está correctamente formateada para alojar macOS",
                            "El destino detectado usa '" + (fs or 'un formato no compatible') + "'. "
                            "Para un USB de arranque de macOS, formatea la unidad como MS-DOS (FAT32) con esquema GUID (GPT) "
                            "usando Utilidad de Discos (macOS): Selecciona la unidad > Borrar > MS-DOS (FAT) / GUID. "
                            "Luego vuelve a copiar la EFI.")
                if "exfat" in fs_l:
                    return ("warn", "Aviso sobre el formato del USB",
                            "El destino usa '" + fs + "'. ExFAT puede funcionar para copiar archivos, pero para arranque UEFI lo más compatible es FAT32 (MS-DOS/FAT). "
                            "Si tu equipo no arranca desde este USB, formatealo como MS-DOS (FAT32) con esquema GUID.")
            elif platform.system() == "Windows":
                import re
                m = re.match(r"^([A-Za-z]:)", target)
                if m:
                    drive = m.group(1)
                    r = subprocess.run(["cmd", "/c", "wmic logicaldisk where \"DeviceID='" + drive + "'\" get FileSystem"], capture_output=True, text=True)
                    out_l = ((r.stdout or "") + "\n" + (r.stderr or "")).lower()
                    if "ntfs" in out_l:
                        return ("danger", "¡Alto! La memoria no está correctamente formateada para alojar macOS",
                                "El destino (" + drive + ") parece estar en NTFS. "
                                "Para arrancar desde la EFI en la mayoría de equipos, la partición EFI/USB debe estar en FAT32. "
                                "Formateala como FAT32 (por ejemplo con Rufus o DiskPart) y usa esquema GPT. Después copia la EFI de nuevo.")
                    if "exfat" in out_l:
                        return ("warn", "Aviso sobre el formato del USB",
                                "El destino (" + drive + ") está en exFAT. Puede funcionar para copiar archivos, pero el arranque UEFI más compatible es FAT32. "
                                "Si no arranca, formatealo como FAT32.")
            else:
                r = subprocess.run(["findmnt", "-no", "FSTYPE", "--target", target], capture_output=True, text=True)
                fs = (r.stdout or "").strip().lower()
                if fs in ("ntfs", "ext4", "ext3", "ext2", "btrfs", "xfs", "apfs", "hfsplus"):
                    return ("danger", "¡Alto! La memoria no está correctamente formateada para alojar macOS",
                            "El destino usa '" + fs + "'. Para un USB/EFI arrancable por UEFI usa FAT32 (vfat). "
                            "Formatealo como FAT32 (por ejemplo con GParted o `mkfs.vfat -F 32`) y esquema GPT, luego copia la EFI.")
        except Exception:
            return None
        return None
    def _macos_version_display(self, darwin_version):
        if not darwin_version:
            return None
        raw = str(darwin_version)
        try:
            name = os_data.get_macos_name_by_darwin(raw)
        except Exception:
            name = None
        if name:
            return name[len("macOS "):] if name.startswith("macOS ") else name
        return f"Darwin {raw.split('.', 1)[0]}"

    def _compat_rows(self, report):
        rows = []
        english = self.lang.get() == "English"
        unsupported_text = "Unsupported / no support" if english else "No compatible / sin soporte"

        def support_range(start, end):
            return f"Supported: {start} to {end}" if english else f"Soportado: {start} a {end}"

        def add(status, name, detail=""):
            rows.append((status, name, detail))

        def explicit_unsupported(compat):
            return (isinstance(compat, (tuple, list)) and len(compat) >= 2
                    and compat[0] is None)

        # CPU
        cpu = report.get("CPU", {}) or {}
        name = cpu.get("Processor Name", "CPU")
        compat = _valid_compat_range(cpu.get("Compatibility"))
        if compat:
            add("ok", name, support_range(compat[0], compat[1]))
        else:
            add("warn", name, "Compatibilidad no determinada")

        # GPU
        for gpu_name, gpu_props in (report.get("GPU", {}) or {}).items():
            if not isinstance(gpu_props, dict):
                continue
            compat = _valid_compat_range(gpu_props.get("Compatibility"))
            oclp = _valid_compat_range(gpu_props.get("OCLP Compatibility"))
            if compat:
                if oclp and compat[0] != oclp[0]:
                    add("warn", gpu_name, (f"Native support: {compat[0]}–{compat[1]} / With legacy patches: {oclp[0]}–{oclp[1]}" if english else f"Soporte nativo: {compat[0]}–{compat[1]} / Con parches heredados: {oclp[0]}–{oclp[1]}"))
                else:
                    add("ok", gpu_name, support_range(compat[0], compat[1]))
            elif oclp:
                add("warn", gpu_name, (f"With legacy patches: {oclp[0]}–{oclp[1]}" if english else f"Con parches heredados: {oclp[0]}–{oclp[1]}"))
            else:
                add("bad", gpu_name, unsupported_text)
            # monitor note
            monitor = gpu_props.get("Monitor")
            if monitor and monitor != "N/A":
                rows.append(("info", "  Monitor conectado", str(monitor)))

        # Sound
        for name, props in (report.get("Sound", {}) or {}).items():
            if not isinstance(props, dict):
                continue
            compat = _valid_compat_range(props.get("Compatibility"))
            endpoints = props.get("Audio Endpoints")
            if compat:
                detail = support_range(compat[0], compat[1])
                status = "ok"
            elif explicit_unsupported(props.get("Compatibility")):
                detail = unsupported_text
                status = "bad"
            else:
                detail = "No compatibility information" if english else "Sin información de compatibilidad"
                status = "warn"
            if endpoints:
                try:
                    detail += f" | Endpoints: {', '.join(str(e) for e in endpoints)}"
                except TypeError:
                    pass
            add(status, name, detail)

        # Network
        for name, props in (report.get("Network", {}) or {}).items():
            if not isinstance(props, dict):
                continue
            compat = _valid_compat_range(props.get("Compatibility"))
            oclp = _valid_compat_range(props.get("OCLP Compatibility"))
            if compat:
                if oclp and compat[0] != oclp[0]:
                    add("warn", name, (f"Native support: {compat[0]}–{compat[1]} / With legacy patches: {oclp[0]}–{oclp[1]}" if english else f"Soporte nativo: {compat[0]}–{compat[1]} / Con parches heredados: {oclp[0]}–{oclp[1]}"))
                else:
                    add("ok", name, support_range(compat[0], compat[1]))
            elif oclp:
                add("warn", name, (f"With legacy patches: {oclp[0]}–{oclp[1]}" if english else f"Con parches heredados: {oclp[0]}–{oclp[1]}"))
            else:
                # Unknown/incompatible network adapters are never shown as supported.
                add("bad", name, unsupported_text)

        # Storage
        for name, props in (report.get("Storage Controllers", {}) or {}).items():
            if not isinstance(props, dict):
                continue
            compat = _valid_compat_range(props.get("Compatibility"))
            if compat:
                add("ok", name, support_range(compat[0], compat[1]))
            elif explicit_unsupported(props.get("Compatibility")):
                add("bad", name, "No soportado (controlador incompatible)")
            else:
                add("warn", name, "Compatibilidad no determinada")

        # Bluetooth
        for name, props in (report.get("Bluetooth", {}) or {}).items():
            if not isinstance(props, dict):
                continue
            compat = _valid_compat_range(props.get("Compatibility"))
            if compat:
                add("ok", name, support_range(compat[0], compat[1]))
            elif explicit_unsupported(props.get("Compatibility")):
                add("bad", name, unsupported_text)
            else:
                add("warn", name, "Compatibilidad no determinada")

        # SD
        for name, props in (report.get("SD Controller", {}) or {}).items():
            if not isinstance(props, dict):
                continue
            compat = _valid_compat_range(props.get("Compatibility"))
            if compat:
                add("ok", name, support_range(compat[0], compat[1]))
            elif explicit_unsupported(props.get("Compatibility")):
                add("bad", name, unsupported_text)
            else:
                add("warn", name, "Sin datos")

        if not rows:
            rows.append(("warn", "Sin datos", "No se pudo determinar la compatibilidad."))
        return rows

    def _page_compatibility(self):
        t = self.theme
        outer, _layout_compat = self._scrollable_page()

        tk.Label(outer, text="Compatibilidad", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 24, "bold")).pack(pady=(6, 2))
        english = self.lang.get() == "English"
        compat_info = getattr(self, "_compat_info", None) or {}
        native = (compat_info.get("native")
                  or getattr(self.backend, "native_macos_version", None))
        start_version = self._macos_version_display(native[0]) if native and len(native) >= 2 else None
        end_version = self._macos_version_display(native[1]) if native and len(native) >= 2 else None
        if start_version and end_version:
            support_text = (f"Supports from macOS {start_version}, up to macOS {end_version}" if english
                            else f"Soporta desde macOS {start_version}, hasta macOS {end_version}")
            support_lbl = tk.Label(outer, text=support_text, bg=t["bg"], fg=t["accent"],
                                   font=(UI_FONT, 13, "bold"), wraplength=620, justify="center")
            support_lbl.pack(pady=(2, 2))
            self._wrap_labels.append((support_lbl, 80))
        suggested = compat_info.get("macos_name") or self.backend.macos_name or "-"
        compatibility_text = (f"Hardware compatibility results. Recommended macOS: {suggested}." if english
                              else f"Esto es compatible (y lo que no) con tu hardware. macOS recomendado: {suggested}.")
        tk.Label(outer, text=compatibility_text,
                 bg=t["bg"], fg=t["muted"], font=(UI_FONT, 12), wraplength=620, justify="center").pack(pady=(0, 10))

        card = self._card(outer)
        card.pack(fill="both", expand=True, padx=20, pady=(0, 8))

        # Scrollable list inside card
        wrap = tk.Frame(card, bg=t["card"])
        wrap.pack(fill="both", expand=True, padx=10, pady=8)
        canvas = tk.Canvas(wrap, bg=t["card"], highlightthickness=0, height=260)
        scroll = PillScrollbar(wrap, orient="vertical", command=canvas.yview, theme=t)
        inner = tk.Frame(canvas, bg=t["card"])
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        def _on_canvas_w(e):
            canvas.itemconfigure(win, width=e.width)
        canvas.bind("<Configure>", _on_canvas_w)

        report = self.backend.hardware_report or self.hw_report or {}
        rows = self._compat_rows(report)

        colors = {
            "ok": t["success"],
            "warn": "#F5A623",
            "bad": t["danger"],
            "info": t["muted"],
        }
        icons = {"ok": "●", "warn": "●", "bad": "●", "info": "•"}

        for i, (status, name, detail) in enumerate(rows):
            row = tk.Frame(inner, bg=t["card"])
            row.pack(fill="x", padx=6, pady=5)
            icon = tk.Label(row, text=icons.get(status, "•"), bg=t["card"], fg=colors.get(status, t["muted"]),
                            font=(UI_FONT, 12), width=2, anchor="w")
            icon.pack(side="left")
            txt = tk.Frame(row, bg=t["card"])
            txt.pack(side="left", fill="x", expand=True)
            tk.Label(txt, text=name, bg=t["card"], fg=t["text"], font=(UI_FONT, 12, "bold"),
                     anchor="w", justify="left", wraplength=560).pack(fill="x")
            if detail:
                d = tk.Label(txt, text=detail, bg=t["card"], fg=t["muted"], font=(UI_FONT, 11),
                             anchor="w", justify="left", wraplength=560)
                d.pack(fill="x")
                self._wrap_labels.append((d, 260))
            if i < len(rows) - 1:
                tk.Frame(inner, bg=t["line"], height=1).pack(fill="x", padx=8)

        # legend
        legend = tk.Frame(outer, bg=t["bg"])
        legend.pack(pady=(2, 0))
        for key, label in [("ok", "Compatible"), ("warn", "Limitado con parches"), ("bad", "No compatible")]:
            tk.Label(legend, text=f" {icons[key]} {label}  ", bg=t["bg"], fg=colors[key], font=(UI_FONT, 10)).pack(side="left")

        # Warnings block ("¡Alto!")
        warnings = self._configuration_warnings(self.backend.hardware_report or self.hw_report or {})
        if warnings:
            warn_wrap = tk.Frame(outer, bg=t["bg"])
            warn_wrap.pack(fill="x", padx=20, pady=(8, 0))
            wcard = self._card(warn_wrap)
            wcard.pack(fill="x")
            hdr = tk.Frame(wcard, bg=t["card"])
            hdr.pack(fill="x", padx=12, pady=(10, 4))
            tk.Label(hdr, text="¡Alto!", bg=t["card"], fg=t["danger"], font=(UI_FONT, 14, "bold")).pack(side="left")
            tk.Label(hdr, text="  Revisa estas advertencias antes de continuar", bg=t["card"], fg=t["muted"], font=(UI_FONT, 11)).pack(side="left")
            for w in warnings[:6]:
                row = tk.Frame(wcard, bg=t["card"])
                row.pack(fill="x", padx=12, pady=4)
                tk.Label(row, text="⚠", bg=t["card"], fg="#F5A623", font=(UI_FONT, 12)).pack(side="left", anchor="n")
                txt = tk.Frame(row, bg=t["card"])
                txt.pack(side="left", fill="x", expand=True, padx=(6,0))
                tk.Label(txt, text=w.get("title","Advertencia"), bg=t["card"], fg=t["text"], font=(UI_FONT, 11, "bold"), anchor="w", justify="left", wraplength=560).pack(fill="x")
                d = tk.Label(txt, text=w.get("detail",""), bg=t["card"], fg=t["muted"], font=(UI_FONT, 10), anchor="w", justify="left", wraplength=560)
                d.pack(fill="x")
                self._wrap_labels.append((d, 260))

    def _page_config(self):
        t = self.theme
        outer, _layout_config = self._scrollable_page()

        tk.Label(outer, text="Configuración", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 24, "bold")).pack(pady=(6, 4))
        tk.Label(outer, text="Ajusta la versión de macOS si lo necesitas. El resto se configura automáticamente.",
                 bg=t["bg"], fg=t["muted"], font=(UI_FONT, 13), justify="center",
                 wraplength=580).pack(pady=(0, 16))

        card = self._card(outer)
        card.pack(fill="x", padx=36, pady=(0, 10))

        info = self.prepare_info or {}

        # macOS version selector
        row = tk.Frame(card, bg=t["card"])
        row.pack(fill="x", padx=20, pady=10)
        tk.Label(row, text="Versión de macOS", bg=t["card"], fg=t["muted"], font=(UI_FONT, 12, "bold"), width=22, anchor="w").pack(side="left")
        versions = []
        try:
            from Scripts.datasets import os_data
            for v in os_data.macos_versions:
                versions.append(f"{v.name} {v.macos_version} (darwin {v.darwin_version})")
        except Exception:
            versions = [f"{info.get('macos_name','macOS')} ({info.get('macos_version','-')})"]
        self.macos_choice = tk.StringVar()
        suggested = info.get('macos_version')
        default_label = versions[-1] if versions else ""
        for lbl in versions:
            if suggested and f"(darwin {str(suggested).split('.')[0]})" in lbl:
                default_label = lbl
                break
        if not hasattr(self, '_macos_choice_value') or not self._macos_choice_value:
            self._macos_choice_value = default_label
        self.macos_choice.set(self._macos_choice_value)
        opt = PillDropdown(row, self.macos_choice, versions,
                           command=lambda v: setattr(self, '_macos_choice_value', v),
                           theme=t, font=(UI_FONT, 11), height=30,
                           min_width=220, max_width=400, bg=t["card"])
        opt.pack(side="left")

        tk.Frame(card, bg=t["line"], height=1).pack(fill="x", padx=16)

        # SMBIOS
        row = tk.Frame(card, bg=t["card"])
        row.pack(fill="x", padx=20, pady=10)
        tk.Label(row, text="Modelo SMBIOS", bg=t["card"], fg=t["muted"], font=(UI_FONT, 12, "bold"), width=22, anchor="w").pack(side="left")
        tk.Label(row, text=info.get('smbios_model','-'), bg=t["card"], fg=t["text"], font=(UI_FONT, 12), anchor="w").pack(side="left")

        tk.Frame(card, bg=t["line"], height=1).pack(fill="x", padx=16)

        # OCLP
        row = tk.Frame(card, bg=t["card"])
        row.pack(fill="x", padx=20, pady=10)
        tk.Label(row, text="Parches posteriores a la instalación", bg=t["card"], fg=t["muted"], font=(UI_FONT, 12, "bold"), width=28, anchor="w").pack(side="left")
        tk.Label(row, text=("Necesarios tras instalar macOS" if info.get('needs_oclp') else "No necesarios"), bg=t["card"], fg=t["text"], font=(UI_FONT, 12), anchor="w").pack(side="left")

        tk.Frame(card, bg=t["line"], height=1).pack(fill="x", padx=16)

        # Download macOS checkbox
        row = tk.Frame(card, bg=t["card"])
        row.pack(fill="x", padx=20, pady=10)
        tk.Label(row, text="Descargar macOS", bg=t["card"], fg=t["muted"], font=(UI_FONT, 12, "bold"), width=22, anchor="w").pack(side="left")
        if not hasattr(self, 'download_macos'):
            self.download_macos = tk.BooleanVar(value=False)
        cb = RoundedCheckBox(row, text="Descargar recuperación de macOS (com.apple.recovery.boot) automáticamente",
                             variable=self.download_macos, theme=t, font=(UI_FONT, 12),
                             bg=t["card"], fg=t["text"])
        cb.pack(side="left")
        tk.Label(card, text="Se descargará la carpeta com.apple.recovery.boot junto a la EFI (requiere internet). No instala macOS.",
                 bg=t["card"], fg=t["muted"], font=(UI_FONT, 11), anchor="w", justify="left", wraplength=580).pack(fill="x", padx=20, pady=(0, 12))

        # Disabled devices
        disabled = (self.prepare_info or {}).get("disabled_devices", [])
        if disabled:
            dcard = self._card(outer)
            dcard.pack(fill="x", padx=36, pady=(10, 0))
            tk.Label(dcard, text="Dispositivos deshabilitados por incompatibilidad", bg=t["card"], fg=t["muted"],
                     font=(UI_FONT, 12, "bold"), anchor="w").pack(fill="x", padx=20, pady=(12, 4))
            tk.Label(dcard, text="\n".join(f"• {d}" for d in disabled), bg=t["card"], fg=t["text"],
                     font=(UI_FONT, 11), justify="left", anchor="w", wraplength=600).pack(fill="x", padx=20, pady=(0, 12))

    def _start_compat_check(self):
        self.status_text.set(self.tr("Comprobando compatibilidad..."))
        self._set_button_enabled(self.next_btn, False)
        self._set_button_enabled(self.back_btn, False)
        def work():
            return self.backend.check_compatibility()
        self._run_async(work, "compat_done")

    def _start_finalize_config(self):
        self.status_text.set(self.tr("Preparando configuración..."))
        self._set_button_enabled(self.next_btn, False)
        self._set_button_enabled(self.back_btn, False)
        def work():
            return self.backend.finalize_config()
        self._run_async(work, "prepare_done")

    def _usb_type_choices(self):
        choices = [
            ("Elegir tipo…", None),
            ("USB 2 Type A", 0),
            ("USB mini-AB", 1),
            ("ExpressCard", 2),
            ("USB 3 Type A", 3),
            ("USB 3 Type B", 4),
            ("USB 3 Micro-B", 5),
            ("USB 3 Micro-AB", 6),
            ("USB 3 Power-B", 7),
            ("USB-C (solo USB 2)", 8),
            ("USB-C con interruptor", 9),
            ("USB-C sin interruptor", 10),
            ("Interno", 255),
        ]
        return [(self.tr(label), value) for label, value in choices]

    def _usb_type_label(self, value):
        for label, number in self._usb_type_choices():
            if number == value:
                return label
        return "Elegir tipo…"

    def _accept_usb_snapshot(self, snapshot):
        self.usb_snapshot = snapshot or {"controllers": [], "supported": False, "warnings": []}
        warnings = self.usb_snapshot.get("warnings", [])
        if warnings and not self.usb_warning_shown:
            self.usb_warning_shown = True
            messagebox.showwarning("Detección USB parcial", "\n\n".join(warnings))
        for controller in self.usb_snapshot.get("controllers", []):
            for port in controller.get("ports", []):
                key = port["key"]
                if key not in self.usb_selection_vars:
                    self.usb_selection_vars[key] = tk.BooleanVar(value=bool(port.get("populated")))
                    value = port.get("type")
                    if value is None:
                        value = port.get("guessed")
                    self.usb_type_vars[key] = tk.StringVar(value=self._usb_type_label(value))
                elif port.get("populated") and key not in self.usb_seen_ports:
                    # Automatically include a port the first time a device is observed there.
                    self.usb_selection_vars[key].set(True)
                if port.get("populated"):
                    self.usb_seen_ports.add(key)

    def _collect_usb_selections(self):
        choices = {label: number for label, number in self._usb_type_choices()}
        return {
            key: (bool(var.get()), choices.get(self.usb_type_vars[key].get()))
            for key, var in self.usb_selection_vars.items()
            if var.get()
        }

    def _refresh_usb_count(self):
        if not hasattr(self, "usb_count_text"):
            return
        selected = sum(var.get() for var in self.usb_selection_vars.values())
        controllers = (self.usb_snapshot or {}).get("controllers", [])
        ports = [port for controller in controllers for port in controller.get("ports", [])]
        observed = sum(bool(port.get("populated")) for port in ports)
        if self.lang.get() == "English":
            self.usb_count_text.set(f"Detected/tested ports: {observed}/{len(ports)} · Selected: {selected}. Check every physical port and stay within 15 ports per XHCI controller.")
        else:
            self.usb_count_text.set(f"Puertos detectados/probados: {observed}/{len(ports)} · Seleccionados: {selected}. Revisa que hayas recorrido los puertos físicos y no superes 15 por controlador XHCI.")

    def _start_usb_mapping(self):
        if self.busy:
            return
        self.usb_scan_started = True
        self.status_text.set(self.tr("Detectando controladores USB..."))
        self._run_async(self.backend.start_usb_mapping, "usb_map_done")

    def _refresh_usb_mapping(self):
        if self.busy:
            return
        self.status_text.set(self.tr("Actualizando puertos USB..."))
        self._run_async(self.backend.refresh_usb_mapping, "usb_refresh_done")

    def _skip_usb_mapping(self):
        if messagebox.askyesno(
            "Usar configuración automática",
            "Se conservará la configuración USB predeterminada. Puede no ser óptima; "
            "no se añadirá un mapa personalizado. ¿Continuar con esa opción?"
        ):
            self.usb_force_skip = True
            self.usb_mapping_enabled = False
            self.status_text.set(self.tr("Se usará la configuración USB automática predeterminada."))

    def _page_usb_mapping(self):
        t = self.theme
        outer = tk.Frame(self.content, bg=t["bg"])
        outer.pack(fill="both", expand=True)

        tk.Label(outer, text="Mapeo de puertos USB", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 23, "bold")).pack(pady=(2, 3))
        tk.Label(
            outer,
            text="Conecta un dispositivo USB y pruébalo en cada puerto físico, uno por uno. Pulsa Actualizar después de moverlo; el asistente irá marcando los puertos detectados.",
            bg=t["bg"], fg=t["muted"], font=(UI_FONT, 11), wraplength=640, justify="center"
        ).pack(pady=(0, 5))
        note = "En Windows, la detección puede vincular los puertos USB 2/3 compañeros. En macOS prueba también un dispositivo USB 2 y otro USB 3 en cada puerto USB 3; la detección puede ser más limitada."
        if platform.system() == "Linux":
            note = "La detección nativa de puertos no está disponible en Linux. Puedes continuar con el mapa automático o hacer este paso desde Windows/macOS en el equipo que vas a configurar."
        tk.Label(outer, text=note, bg=t["bg"], fg=t["muted"], font=(UI_FONT, 10),
                 wraplength=600, justify="center").pack(pady=(0, 5))

        toolbar = tk.Frame(outer, bg=t["bg"])
        toolbar.pack(pady=(0, 4))
        supported_os = platform.system() in ("Windows", "Darwin")
        # 10 pt keeps the three actions in one balanced row with 900x640-style margins.
        detect_btn = self._make_button(toolbar, "Detectar controladores USB", secondary=False, command=self._start_usb_mapping, font_size=10)
        detect_btn.pack(side="left", padx=5)
        refresh_btn = self._make_button(toolbar, "Actualizar tras mover el USB", secondary=True, command=self._refresh_usb_mapping, font_size=10)
        refresh_btn.pack(side="left", padx=5)
        if not supported_os:
            self._set_button_enabled(detect_btn, False)
            self._set_button_enabled(refresh_btn, False)
        self._make_button(toolbar, "Usar configuración automática", secondary=True, command=self._skip_usb_mapping, font_size=10).pack(side="left", padx=5)

        card = self._card(outer)
        card.pack(fill="both", expand=True, padx=16, pady=(2, 4))
        wrap = tk.Frame(card, bg=t["card"])
        wrap.pack(fill="both", expand=True, padx=8, pady=6)
        canvas = tk.Canvas(wrap, bg=t["card"], highlightthickness=0, height=168)
        scrollbar = PillScrollbar(wrap, orient="vertical", command=canvas.yview, theme=t)
        self.usb_ports_inner = tk.Frame(canvas, bg=t["card"])
        self.usb_ports_inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        window = canvas.create_window((0, 0), window=self.usb_ports_inner, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(window, width=e.width))
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.usb_count_text = tk.StringVar(value=self.tr("Todavía no se ha realizado el escaneo de USB."))
        tk.Label(outer, textvariable=self.usb_count_text, bg=t["bg"], fg=t["muted"],
                 font=(UI_FONT, 10)).pack(pady=(1, 0))
        if self.usb_snapshot:
            self._render_usb_ports()
        else:
            tk.Label(self.usb_ports_inner, text="Preparando el escaneo…", bg=t["card"], fg=t["muted"],
                     font=(UI_FONT, 11)).pack(padx=10, pady=18)

        if supported_os and not self.usb_scan_started:
            self.root.after(250, self._start_usb_mapping)
        elif not supported_os:
            self.usb_count_text.set(self.tr("Detección nativa de puertos no disponible en esta plataforma; puedes omitir este paso."))

    def _render_usb_ports(self):
        if not hasattr(self, "usb_ports_inner") or not self.usb_ports_inner.winfo_exists():
            return
        for child in self.usb_ports_inner.winfo_children():
            child.destroy()
        controllers = (self.usb_snapshot or {}).get("controllers", [])
        if not controllers:
            label = "No se detectaron controladores/puertos USB. Comprueba permisos y vuelve a escanear."
            tk.Label(self.usb_ports_inner, text=label, bg=self.theme["card"], fg=self.theme["muted"],
                     font=(UI_FONT, 11), wraplength=600, justify="left").pack(fill="x", padx=10, pady=16)
            self.usb_count_text.set(self.tr("Sin puertos detectados."))
            return

        for controller in controllers:
            cframe = tk.Frame(self.usb_ports_inner, bg=self.theme["card"])
            cframe.pack(fill="x", padx=8, pady=(5, 2))
            selected_count = sum(
                self.usb_selection_vars[port["key"]].get()
                for port in controller.get("ports", [])
                if port["key"] in self.usb_selection_vars
            )
            selected_word = "selected" if self.lang.get() == "English" else "seleccionados"
            title = f"{controller['name']} · {controller['type']} · {selected_count}/{len(controller['ports'])} {selected_word}"
            tk.Label(cframe, text=title, bg=self.theme["card"], fg=self.theme["text"],
                     font=(UI_FONT, 11, "bold"), anchor="w").pack(fill="x", pady=(2, 3))
            for port in controller.get("ports", []):
                row = tk.Frame(self.usb_ports_inner, bg=self.theme["card"])
                row.pack(fill="x", padx=12, pady=2)
                key = port["key"]
                variable = self.usb_selection_vars[key]
                description = f"Puerto {port['index']} · {port['name']} · {port['speed']}"
                cb = RoundedCheckBox(
                    row, text=description, variable=variable, theme=self.theme,
                    bg=self.theme["card"], fg=self.theme["text"], font=(UI_FONT, 10),
                    command=self._refresh_usb_count
                )
                cb.pack(side="left", fill="x", expand=True, anchor="w")
                choices = [label for label, _value in self._usb_type_choices()]
                menu = PillDropdown(
                    row, self.usb_type_vars[key], choices, theme=self.theme,
                    font=(UI_FONT, 9), height=26, min_width=168, max_width=210,
                    bg=self.theme["card"],
                )
                menu.pack(side="right", padx=(4, 0))
                if port["devices"]:
                    detail = "Detectado: " + ", ".join(port["devices"])
                else:
                    detail = "Aún no observado; mueve el dispositivo de prueba aquí y pulsa Actualizar."
                if port.get("guessed_name"):
                    detail += " · Tipo sugerido: " + port["guessed_name"]
                tk.Label(self.usb_ports_inner, text=detail, bg=self.theme["card"], fg=self.theme["muted"],
                         font=(UI_FONT, 9), anchor="w", justify="left", wraplength=620).pack(fill="x", padx=42, pady=(0, 3))
            tk.Frame(self.usb_ports_inner, bg=self.theme["line"], height=1).pack(fill="x", padx=8, pady=4)
        self._refresh_usb_count()

    def _page_build(self):
        t = self.theme
        frame = tk.Frame(self.content, bg=t["bg"])
        self._build_page_frame = frame
        frame.place(relx=0.5, rely=0.5, anchor="center")

        self._apple_mark(frame, 58).pack(pady=(0, 2))
        tk.Label(frame, text="Generar EFI", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 24, "bold")).pack(pady=(0, 8))
        tk.Label(frame, text="Se descargarán los recursos necesarios y se construirá tu EFI automáticamente.",
                 bg=t["bg"], fg=t["muted"], font=(UI_FONT, 14), wraplength=620, justify="center").pack(pady=(0, 14))

        self._build_progress_serial = getattr(self, "_build_progress_serial", 0) + 1
        self._build_fill_running = False
        self._build_reversing = False
        self._build_reset_requested = False
        self._build_reset_done = False
        self._build_recovery_target = 0.0
        self._build_done_pending = False
        self._build_done_payload = None
        self.build_bar = PillProgressbar(frame, mode="determinate", length=420, maximum=100,
                                         theme=t, bg=t["bg"])
        self.build_bar.pack(pady=8)
        self.build_bar["value"] = 0

        # Process details are collapsed by default behind a small gray expander.
        self._build_log_expanded = False
        self._build_log_toggle = tk.Label(
            frame, text="Ver detalles", bg=t["bg"], fg=t["muted"],
            font=(UI_FONT, 10), cursor="hand2", padx=6, pady=4,
        )
        self._build_log_toggle.pack(pady=(10, 2))
        self._build_log_toggle.bind(
            "<Button-1>", lambda _event: self._toggle_build_log()
        )
        self._build_log_panel = tk.Frame(frame, bg=t["bg"], height=0)
        self._build_log_panel.pack(fill="x")
        self._build_log_panel.pack_propagate(False)

        self._build_log_wrap, self.log_box = self._rounded_text_box(
            self._build_log_panel, height=8, width=74, with_scrollbar=True)
        self._build_log_wrap.pack(fill="both", expand=True, pady=(2, 0))
        self.log_box.insert("end", self.tr("Listo para generar.\n"))
        self.log_box.configure(state="disabled")

        self._build_note_label = tk.Label(
            frame, text="Nota: la descarga de kexts requiere conexión a internet.",
            bg=t["bg"], fg=t["muted"], font=(UI_FONT, 11),
        )
        self._build_note_label.pack(pady=(10, 0))

    def _toggle_build_log(self, event=None):
        panel = getattr(self, "_build_log_panel", None)
        toggle = getattr(self, "_build_log_toggle", None)
        if panel is None or toggle is None:
            return
        try:
            if not panel.winfo_exists() or not toggle.winfo_exists():
                return
        except tk.TclError:
            return
        self._build_log_expanded = not getattr(self, "_build_log_expanded", False)
        if self._build_log_expanded:
            if not panel.winfo_manager():
                panel.pack(fill="x", before=getattr(self, "_build_note_label", None))
            toggle.config(text=self.tr("Ocultar detalles"))
            self._fit_build_log_height()
            try:
                self.log_box.see("end")
            except tk.TclError:
                pass
            try:
                target = max(100, min(190, self._build_log_wrap._outer.winfo_reqheight()))
            except (tk.TclError, AttributeError):
                target = 150
        else:
            target = 0
            toggle.config(text=self.tr("Ver detalles"))

        pending = getattr(self, "_build_log_animation_after", None)
        if pending is not None:
            try:
                self.root.after_cancel(pending)
            except tk.TclError:
                pass
            self._build_log_animation_after = None
        try:
            start = max(0, panel.winfo_height())
        except tk.TclError:
            start = 0
        steps = 10

        def animate(index=0):
            try:
                if not panel.winfo_exists():
                    return
                fraction = min(1.0, index / float(steps))
                eased = 1.0 - (1.0 - fraction) ** 2
                panel.configure(height=max(0, round(start + (target - start) * eased)))
                if index < steps:
                    self._build_log_animation_after = self.root.after(
                        16, lambda: animate(index + 1)
                    )
                else:
                    self._build_log_animation_after = None
                    panel.configure(height=target)
                    if not self._build_log_expanded:
                        panel.pack_forget()
                    page = getattr(self, "_build_page_frame", None)
                    if page is not None and page.winfo_exists():
                        page.update_idletasks()
                        page.place_configure(relx=0.5, rely=0.5, anchor="center")
            except tk.TclError:
                self._build_log_animation_after = None

        animate()

    def _fit_build_log_height(self):
        """Keep the expanded details inside the window on small screens."""
        if not getattr(self, "_build_log_expanded", False):
            return
        log_box = getattr(self, "log_box", None)
        content = getattr(self, "content", None)
        if log_box is None or content is None:
            return
        try:
            if not log_box.winfo_exists() or not content.winfo_exists():
                return
            available = content.winfo_height()
        except tk.TclError:
            return
        if available < 120:
            return
        lines = max(4, min(8, int((available - 345) / 16)))
        try:
            log_box.configure(height=lines)
        except tk.TclError:
            pass

    def _build_bar_alive(self):
        try:
            return (self.current_step == 7 and getattr(self, "build_bar", None) is not None
                    and self.build_bar.winfo_exists())
        except Exception:
            return False

    def _build_bar_set(self, value):
        try:
            if getattr(self, "build_bar", None) is not None and self.build_bar.winfo_exists():
                self.build_bar["value"] = max(0.0, min(100.0, float(value)))
        except Exception:
            pass

    def _build_bar_value(self):
        try:
            if getattr(self, "build_bar", None) is not None and self.build_bar.winfo_exists():
                return float(self.build_bar["value"])
        except Exception:
            pass
        return 0.0

    def _handle_build_progress(self, msg, value, phase=None):
        if msg:
            self.status_text.set(sanitize_visible_text(self.tr(msg)))
        try:
            value = max(0.0, min(100.0, float(value)))
        except (TypeError, ValueError):
            value = 0.0
        if phase is None:
            # Compatibility with plain (message, value) updates.
            phase = "efi" if value <= 55 else "recovery"
        if phase == "efi":
            self._animate_build_progress(value)
        elif phase == "recovery":
            self._build_reset_requested = True
            self._build_recovery_target = value
            if getattr(self, "_build_reset_done", False):
                self._animate_build_progress(value)
            else:
                self._maybe_start_build_reverse()
        elif phase == "finalize":
            if getattr(self, "_build_reset_requested", False):
                # Finalization after (or while finishing) recovery ends at 100%.
                self._build_recovery_target = 100.0
                if getattr(self, "_build_reset_done", False):
                    self._animate_build_progress(100.0)
                else:
                    self._maybe_start_build_reverse()
            else:
                self._animate_build_progress(100.0)

    def _animate_build_progress(self, target):
        if not self._build_bar_alive():
            return
        try:
            target = max(0.0, min(100.0, float(target)))
        except (TypeError, ValueError):
            return
        start = self._build_bar_value()
        delta = target - start
        self._build_progress_serial = getattr(self, "_build_progress_serial", 0) + 1
        serial = self._build_progress_serial
        if abs(delta) < 0.05:
            self._build_bar_set(target)
            self._build_fill_running = False
            self._after_build_fill_complete()
            return
        self._build_fill_running = True
        steps = max(8, min(22, int(abs(delta) / 4.0) + 4))

        def step(i):
            if serial != getattr(self, "_build_progress_serial", 0):
                return
            if not self._build_bar_alive():
                return
            t = i / steps
            eased = 1.0 - (1.0 - t) ** 3  # ease-out
            self._build_bar_set(start + delta * eased)
            if i < steps:
                self.root.after(18, lambda: step(i + 1))
            else:
                self._build_bar_set(target)
                self._build_fill_running = False
                self._after_build_fill_complete()

        step(1)

    def _after_build_fill_complete(self):
        if getattr(self, "_build_reset_requested", False) and not getattr(self, "_build_reset_done", False):
            self._maybe_start_build_reverse()
        elif getattr(self, "_build_done_pending", False):
            self._maybe_show_build_done()

    def _maybe_start_build_reverse(self):
        if not getattr(self, "_build_reset_requested", False):
            return
        if getattr(self, "_build_reset_done", False) or getattr(self, "_build_reversing", False):
            return
        if getattr(self, "_build_fill_running", False):
            return
        if not self._build_bar_alive():
            return
        # The rewind only starts after the EFI phase visibly reaches 100%.
        if self._build_bar_value() < 99.5:
            return
        self._begin_build_reverse()

    def _begin_build_reverse(self):
        """Animate the progress bar backwards from 100% to 0% before recovery."""
        self._build_reversing = True
        self._build_fill_running = False
        self._build_progress_serial = getattr(self, "_build_progress_serial", 0) + 1
        serial = self._build_progress_serial
        start = self._build_bar_value()
        steps = 24
        interval = 24  # ~0.6 s rewind

        def finish():
            if serial != getattr(self, "_build_progress_serial", 0):
                return
            self._build_bar_set(0.0)
            self._build_reversing = False
            self._build_reset_done = True
            # Refill toward the newest recovery target collected during the rewind.
            target = max(0.0, min(100.0, getattr(self, "_build_recovery_target", 0.0)))
            if target > 0.0:
                self._animate_build_progress(target)
            else:
                self._after_build_fill_complete()

        def step(i):
            if serial != getattr(self, "_build_progress_serial", 0):
                return
            if not self._build_bar_alive():
                return
            t = i / steps
            eased = t * t * (3.0 - 2.0 * t)  # smooth ease-in-out
            self._build_bar_set(start * (1.0 - eased))
            if i < steps:
                self.root.after(interval, lambda: step(i + 1))
            else:
                finish()

        step(1)

    def _maybe_show_build_done(self):
        if not getattr(self, "_build_done_pending", False):
            return
        if not self._build_bar_alive():
            payload = self._build_done_payload
            self._build_done_pending = False
            self._build_done_payload = None
            self.result_dir = payload
            self._show_step(8)
            return
        if getattr(self, "_build_reversing", False) or getattr(self, "_build_fill_running", False):
            return
        if getattr(self, "_build_reset_requested", False) and not getattr(self, "_build_reset_done", False):
            self._maybe_start_build_reverse()
            if not getattr(self, "_build_reversing", False) and not getattr(self, "_build_fill_running", False):
                if self._build_bar_value() < 99.5:
                    # Ensure the EFI phase visibly finishes before rewinding.
                    self._animate_build_progress(100.0)
                else:
                    self.root.after(40, self._maybe_show_build_done)
            return
        if self._build_bar_value() < 99.5:
            self._animate_build_progress(100.0)
            return
        self._build_bar_set(100.0)
        payload = self._build_done_payload
        self._build_done_pending = False
        self._build_done_payload = None
        self.result_dir = payload
        self._show_step(8)

    def _start_build(self):
        # apply selected macOS version before build
        selected = getattr(self, 'macos_choice', None)
        if selected:
            label = selected.get()
            # parse darwin major
            import re as _re
            m = _re.search(r"darwin\s+(\d+)", label)
            if m:
                try:
                    from Scripts.datasets import os_data
                    major = int(m.group(1))
                    # map to full darwin version used by backend (x.99.99 style for selection)
                    dv = f"{major}.99.99"
                    if dv != str(self.backend.macos_version):
                        self.backend.macos_version = dv
                        self.backend.macos_name = os_data.get_macos_name_by_darwin(dv)
                        # re-apply SMBIOS/patches for selected version
                        self.backend.customized_hardware, self.backend.disabled_devices, self.backend.needs_oclp = self.backend.ocpe.h.hardware_customization(self.backend.hardware_report, self.backend.macos_version)
                        self.backend.smbios_model = self.backend.ocpe.s.select_smbios_model(self.backend.customized_hardware, self.backend.macos_version)
                        try:
                            self.backend.ocpe.ac.select_acpi_patches(self.backend.customized_hardware, self.backend.disabled_devices)
                            self.backend.needs_oclp = self.backend.ocpe.k.select_required_kexts(self.backend.customized_hardware, self.backend.macos_version, self.backend.needs_oclp, self.backend.ocpe.ac.patches)
                            self.backend.ocpe.s.smbios_specific_options(self.backend.customized_hardware, self.backend.smbios_model, self.backend.macos_version, self.backend.ocpe.ac.patches, self.backend.ocpe.k)
                        except Exception:
                            pass
                except Exception:
                    pass
        download_macos = bool(getattr(self, 'download_macos', None) and self.download_macos.get())
        usb_selections = self._collect_usb_selections() if self.usb_mapping_enabled else None
        def progress_cb(msg, val, phase=None):
            self.queue.put(("build_progress", (msg, val, phase)))
        def work():
            return self.backend.build(progress_cb=progress_cb, download_macos=download_macos, usb_selections=usb_selections)
        self.status_text.set(self.tr("Generando EFI..."))
        self._run_async(work, "build_done")

    def _pulse_done_icon(self, phase):
        try:
            canvas = getattr(self, "_done_icon_canvas", None)
            if not canvas or not canvas.winfo_exists():
                return
            base = self.theme["success"]
            glow = _blend_hex(base, "#FFFFFF", 0.25)
            color = base if phase % 2 == 0 else glow
            canvas.itemconfigure(self._done_icon_oval, fill=color, outline=color)
            self.root.after(520, lambda: self._pulse_done_icon(phase + 1))
        except tk.TclError:
            return

    def _page_done(self):
        t = self.theme
        outer = tk.Frame(self.content, bg=t["bg"])
        outer.pack(fill="both", expand=True)

        # The final page can be taller than the window on small screens. Keep it
        # in a centered, scrollable canvas so the acknowledgements stay reachable.
        scroller = tk.Canvas(outer, bg=t["bg"], highlightthickness=0, bd=0)
        vbar = PillScrollbar(outer, orient="vertical", command=scroller.yview, theme=t)
        scroller.configure(yscrollcommand=vbar.set)
        vbar.pack(side="right", fill="y")
        scroller.pack(side="left", fill="both", expand=True)

        frame = tk.Frame(scroller, bg=t["bg"])
        win = scroller.create_window((0, 0), window=frame, anchor="nw")
        done_labels = []
        state = {"width": 0}

        def layout_done(_event=None):
            try:
                if not scroller.winfo_exists() or not frame.winfo_exists():
                    return
                cw = scroller.winfo_width()
                ch = scroller.winfo_height()
                if cw < 20:
                    return
                target_w = max(300, min(cw - 48, 760))
                if target_w != state["width"]:
                    state["width"] = target_w
                    scroller.itemconfigure(win, width=target_w)
                    wrap = max(240, target_w - 46)
                    for lbl in done_labels:
                        try:
                            lbl.configure(wraplength=wrap)
                        except tk.TclError:
                            pass
                fh = frame.winfo_reqheight()
                scroller.configure(scrollregion=(0, 0, cw, max(ch, fh)))
                scroller.coords(win, max(0, (cw - target_w) // 2), max(0, (ch - fh) // 2))
            except tk.TclError:
                return

        frame.bind("<Configure>", layout_done)
        scroller.bind("<Configure>", layout_done)

        def _wheel(event):
            try:
                if not scroller.winfo_exists():
                    return
                if frame.winfo_reqheight() <= scroller.winfo_height():
                    return
                num = getattr(event, "num", None)
                if num == 4:
                    step = -1
                elif num == 5:
                    step = 1
                else:
                    delta = getattr(event, "delta", 0)
                    if not delta:
                        return
                    step = -1 if delta > 0 else 1
                    if abs(delta) >= 120:
                        step *= max(1, abs(delta) // 120)
                scroller.yview_scroll(step * 2, "units")
            except tk.TclError:
                pass

        self.root.bind_all("<MouseWheel>", _wheel)
        self.root.bind_all("<Button-4>", _wheel)
        self.root.bind_all("<Button-5>", _wheel)

        icon = tk.Canvas(frame, width=58, height=58, bg=t["bg"], highlightthickness=0)
        icon.pack(pady=(4, 0))
        self._done_icon_canvas = icon
        self._done_icon_oval = icon.create_oval(4, 4, 54, 54, fill=t["success"], outline=t["success"])
        icon.create_text(29, 31, text="✓", fill="white", font=(UI_FONT, 27, "bold"))
        self._pulse_done_icon(0)

        tk.Label(frame, text="EFI generada correctamente", bg=t["bg"], fg=t["text"],
                 font=(UI_DISPLAY_FONT, 23, "bold")).pack(pady=(5, 3))
        tk.Label(frame, text="Tu EFI de arranque está lista.", bg=t["bg"], fg=t["muted"],
                 font=(UI_FONT, 13)).pack(pady=(0, 5))

        if self.result_dir:
            card = self._card(frame)
            card.pack(fill="x", padx=6, pady=(2, 4))
            path_lbl = tk.Label(card, text=self.result_dir, bg=t["card"], fg=t["text"],
                                font=(MONO_FONT, 9), padx=14, pady=6, wraplength=620, justify="center")
            path_lbl.pack(fill="x")
            done_labels.append(path_lbl)

        btnrow = tk.Frame(frame, bg=t["bg"])
        btnrow.pack(pady=(6, 4))
        self._make_button(btnrow, "Ver en carpeta", secondary=False, command=lambda: self._open_folder(self.result_dir)).pack(side="left", padx=5)
        self._make_button(btnrow, "Copiar al USB", secondary=True, command=self._copy_to_usb).pack(side="left", padx=5)
        self._make_button(btnrow, "Finalizar", secondary=True, command=self.root.destroy).pack(side="left", padx=5)

        usb_card = self._card(frame)
        usb_card.pack(fill="x", padx=6, pady=(4, 4))
        tk.Label(usb_card, text="Copiar al USB", bg=t["card"], fg=t["text"],
                 font=(UI_FONT, 11, "bold"), anchor="w").pack(fill="x", padx=14, pady=(7, 2))
        usb_note = tk.Label(
            usb_card,
            text="Se copiarán las carpetas EFI y com.apple.recovery.boot (si existe) a la unidad elegida. Se reemplazarán las carpetas EFI y com.apple.recovery.boot que ya existan. Selecciona la unidad correcta.",
            bg=t["card"], fg=t["muted"], font=(UI_FONT, 10), justify="left", anchor="w", wraplength=620,
        )
        usb_note.pack(fill="x", padx=14, pady=(0, 7))
        done_labels.append(usb_note)

        self.usb_status = tk.StringVar(value="")
        tk.Label(frame, textvariable=self.usb_status, bg=t["bg"], fg=t["muted"], font=(UI_FONT, 10)).pack(pady=(2, 2))

        # The only place where upstream projects and developers are named.
        thanks = self._card(frame)
        thanks.pack(fill="x", padx=6, pady=(4, 8))
        tk.Label(thanks, text="Agradecimientos", bg=t["card"], fg=t["text"],
                 font=(UI_FONT, 11, "bold"), anchor="w").pack(fill="x", padx=14, pady=(7, 3))
        thanks_lbl = tk.Label(
            thanks,
            text="Gracias a las personas que desarrollan y mantienen OpenCore Simplify, OpenCorePkg (Acidanthera), USBToolBox y OpenCore Legacy Patcher (Dortania), así como a quienes contribuyen con pruebas, documentación y soporte.",
            bg=t["card"], fg=t["muted"], font=(UI_FONT, 9), justify="left", anchor="w", wraplength=620,
        )
        thanks_lbl.pack(fill="x", padx=14, pady=(0, 4))
        done_labels.append(thanks_lbl)
        legal_lbl = tk.Label(
            thanks,
            text="Este asistente es independiente y no está afiliado ni respaldado por Apple. Apple y macOS son marcas de Apple Inc.",
            bg=t["card"], fg=t["muted"], font=(UI_FONT, 8), justify="left", anchor="w", wraplength=620,
        )
        legal_lbl.pack(fill="x", padx=14, pady=(0, 7))
        done_labels.append(legal_lbl)

        self.root.after_idle(layout_done)
        self._done_layout = layout_done

    def _copy_to_usb(self):
        if not self.result_dir or not os.path.isdir(self.result_dir):
            messagebox.showerror("Error", "No se encontró la carpeta de resultados.")
            return
        target = filedialog.askdirectory(title=self.tr("Selecciona la raíz del USB / partición EFI destino"))
        if not target:
            return
        # Basic safety checks
        target = os.path.abspath(target)
        forbidden = [os.path.abspath(os.path.expanduser("~")), os.path.abspath("/"), os.path.abspath(SCRIPT_DIR)]
        if target in forbidden:
            messagebox.showerror("Destino no válido", "Selecciona una unidad USB/partición EFI, no una carpeta del sistema.")
            return
        # Format/optimality warning
        fmt_warn = self._usb_format_warning(target)
        if fmt_warn:
            level, title, detail = fmt_warn
            msgw = f"{title}\n\n{detail}\n\n¿Quieres continuar de todos modos?"
            if level == "danger":
                if not messagebox.askyesno("¡Alto! - Formato no recomendado", msgw):
                    return
            else:
                if not messagebox.askyesno("Aviso de formato", msgw):
                    return

        # Confirm wipe/copy
        msg = (
            f"Se copiará la EFI en:\n{target}\n\n"
            "AVISO: se eliminará cualquier carpeta 'EFI' y 'com.apple.recovery.boot' existentes en ese destino "
            "y se reemplazarán por las nuevas.\n\n"
            "Asegúrate de haber seleccionado el USB/partición EFI correcto. ¿Continuar?"
        )
        if not messagebox.askyesno("Confirmar copia a USB", msg):
            return

        def work():
            # Determine what to copy
            src_efi = os.path.join(self.result_dir, "EFI")
            src_recovery = os.path.join(self.result_dir, "com.apple.recovery.boot")
            if not os.path.isdir(src_efi):
                # sometimes result is the EFI dir itself
                if os.path.isdir(os.path.join(self.result_dir, "OC")):
                    src_efi = self.result_dir
                else:
                    raise RuntimeError("No se encontró la carpeta EFI en el resultado.")

            # Copy EFI
            dst_efi = os.path.join(target, "EFI")
            if os.path.exists(dst_efi):
                shutil.rmtree(dst_efi)
            shutil.copytree(src_efi, dst_efi)

            # Copy recovery if present
            if os.path.isdir(src_recovery):
                dst_rec = os.path.join(target, "com.apple.recovery.boot")
                if os.path.exists(dst_rec):
                    shutil.rmtree(dst_rec)
                shutil.copytree(src_recovery, dst_rec)

            return target

        self.usb_status.set(self.tr("Copiando..."))
        def on_done(res):
            self.usb_status.set(self.tr("Copiado correctamente."))
            messagebox.showinfo("USB listo", f"EFI copiada correctamente en:\n{res}")
        def worker():
            try:
                res = work()
                self.queue.put(("log", f"Copiado a USB: {res}"))
                self.root.after(0, lambda: on_done(res))
            except Exception:
                self.queue.put(("error", traceback.format_exc()))
            finally:
                self.busy = False
        self.busy = True
        threading.Thread(target=worker, daemon=True).start()

    def run(self):
        self.root.mainloop()


# ----------------------------- main -----------------------------

def _log_startup_error(exc_text):
    try:
        log_dir = APP_DIR if 'APP_DIR' in globals() else os.path.dirname(os.path.abspath(sys.argv[0]))
        log_path = os.path.join(log_dir, 'opcore-gui-error.log')
        with open(log_path, 'a', encoding='utf-8') as fh:
            fh.write('\n=== Startup error ===\n')
            fh.write(exc_text + '\n')
        return log_path
    except Exception:
        return None


def _enable_windows_dpi_awareness():
    """Make Tkinter geometry match physical pixels on scaled Windows displays.

    Without this, Windows DPI virtualization makes winfo_screenwidth() and
    geometry() use different coordinate spaces, so centered dialogs appear
    shifted down/right on 125%/150% displays.
    """
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def main():
    _enable_windows_dpi_awareness()
    # Ensure no terminal interaction in GUI mode
    utils.Utils.gui_mode = True
    utils.Utils.auto_mode = True
    install_console_filter()

    # Skip updater by default in GUI to avoid terminal prompts/restarts; pass --update to enable.
    # In frozen/packaged builds, updating source files is not supported.
    skip_update = ("--no-update" in sys.argv or "--update" not in sys.argv or getattr(sys, 'frozen', False))
    if not skip_update:
        try:
            status = updater.Updater().run_update()
            if status == "updated":
                os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as e:
            print(f"Advertencia updater: {e}")

    try:
        app = SetupApp()
        app.run()
    except Exception:
        exc_text = traceback.format_exc()
        log_path = _log_startup_error(exc_text)
        try:
            import tkinter as _tk
            from tkinter import messagebox as _mb
            _r = _tk.Tk()
            _r.withdraw()
            msg = "Ocurrio un error al iniciar OpCore Simplify."
            if log_path:
                msg += f"\n\nSe guardo un registro en:\n{log_path}"
            msg += f"\n\n{exc_text[-1500:]}"
            _mb.showerror("OpCore Simplify", msg)
            _r.destroy()
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
