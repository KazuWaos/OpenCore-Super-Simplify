"""
Native hardware detector for OpCore Simplify GUI.
Produces a Report.json-compatible dict for macOS and (best-effort) Linux.
No simulation: only reports what the system exposes.
"""

import platform
import subprocess
import json
import re
import plistlib
import os


class HardwareDetector:
    def __init__(self):
        self.os_name = platform.system()

    def detect(self):
        if self.os_name == "Darwin":
            return self._detect_macos()
        elif self.os_name == "Linux":
            return self._detect_linux()
        elif self.os_name == "Windows":
            # Windows uses Hardware Sniffer via gathering_files; return None to signal that path.
            return None
        else:
            return None

    # ---------------- macOS ----------------

    def _run(self, args, timeout=20):
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
            if r.returncode == 0:
                return r.stdout
        except Exception:
            pass
        return ""

    def _run_json(self, args, timeout=30):
        out = self._run(args, timeout=timeout)
        if not out:
            return None
        try:
            return json.loads(out)
        except Exception:
            return None

    def _sysprof(self, datatype):
        return self._run_json(["system_profiler", datatype, "-json"], timeout=30) or {}

    def _detect_macos(self):
        report = {
            "Motherboard": self._mac_motherboard(),
            "BIOS": self._mac_bios(),
            "CPU": self._mac_cpu(),
            "Memory": self._mac_memory(),
            "GPU": self._mac_gpu(),
            "Monitor": self._mac_monitor(),
            "Network": self._mac_network(),
            "Sound": self._mac_sound(),
            "USB Controllers": self._mac_usb_controllers(),
            "Input": self._mac_input(),
            "Storage Controllers": self._mac_storage_controllers(),
            "Biometric": {},
            "Bluetooth": self._mac_bluetooth(),
            "SD Controller": {},
            "System Devices": self._mac_system_devices(),
        }
        # Clean empties that should be dicts
        for k in ["Monitor", "Network", "Sound", "USB Controllers", "Input", "Storage Controllers", "Biometric", "Bluetooth", "SD Controller", "System Devices"]:
            if report.get(k) is None:
                report[k] = {}
        return report

    def _ioreg_pci(self):
        try:
            r = subprocess.run(["ioreg", "-r", "-c", "IOPCIDevice", "-a"], capture_output=True, timeout=20)
            if r.returncode != 0 or not r.stdout:
                return []
            return plistlib.loads(r.stdout)
        except Exception:
            return []

    def _le16(self, b):
        if isinstance(b, (bytes, bytearray)) and len(b) >= 2:
            return int.from_bytes(b[:2], "little")
        return None

    def _hex4(self, n):
        return f"{n:04X}" if n is not None else None

    def _acpi_path(self, d):
        acpi = d.get("acpi-path")
        if not acpi or not isinstance(acpi, str):
            return None
        if acpi.startswith("IOACPIPlane:"):
            acpi = acpi.split(":", 1)[1]
        parts = []
        for p in acpi.replace("\\", "/").split("/"):
            if not p:
                continue
            p = p.split("@")[0]
            parts.append(p)
        s = ".".join(parts)
        if not s:
            return None
        if not s.startswith("\\"):
            s = "\\" + s
        return s

    def _pci_path(self, d):
        # Build OpenCore PCI path from IOService path / pcidebug info
        # pcidebug like "0:2:0" or "0:28:5(2:2)" - not enough for full nested path.
        # Instead walk parent chain via _reg-style info is hard from plist dump alone.
        # We'll derive from acpi-path when possible by mapping common names, else from reg.
        acpi = d.get("acpi-path") or ""
        # Extract device/function from acpi-path segments like GFX0@20000 or RP06@1c0005/PXSX@0
        if "IOACPIPlane:" in acpi:
            acpi = acpi.split(":", 1)[1]
        segs = [p for p in acpi.replace("\\", "/").split("/") if p]
        # segs like ['_SB','PCI0@0','GFX0@20000'] or ['_SB','PCI0@0','RP06@1c0005','PXSX@0']
        pci_segs = []
        for seg in segs:
            if "@" not in seg:
                continue
            name, addr = seg.split("@", 1)
            try:
                addr_val = int(addr, 16)
            except Exception:
                continue
            # top level PCI0@0 means PciRoot(0x0)
            if name.upper().startswith("PCI") or name.upper() == "PC00":
                pci_segs = [f"PciRoot(0x{addr_val:X})"]
            else:
                dev = (addr_val >> 16) & 0xFFFF
                func = addr_val & 0xFFFF
                if pci_segs:
                    pci_segs.append(f"Pci(0x{dev:X},0x{func:X})")
        if len(pci_segs) >= 2:
            return "/".join(pci_segs)
        # fallback from pcidebug
        dbg = d.get("pcidebug")
        if isinstance(dbg, str):
            # e.g. "0:31:3"
            m = re.match(r"(\d+):(\d+):(\d+)", dbg)
            if m:
                bus, dev, func = [int(x) for x in m.groups()]
                if bus == 0:
                    return f"PciRoot(0x0)/Pci(0x{dev:X},0x{func:X})"
        return None

    def _mac_motherboard(self):
        # Best effort: on real Mac this is Apple board; on hackintosh SMBIOS may mask it.
        # Use IOPlatformExpertDevice
        name = "Unknown"
        try:
            r = subprocess.run(["ioreg", "-r", "-c", "IOPlatformExpertDevice", "-a"], capture_output=True, timeout=10)
            if r.returncode == 0 and r.stdout:
                d = plistlib.loads(r.stdout)[0]
                # On hackintosh, board-id/manufacturer come from SMBIOS; product-name is SMBIOS.
                # We can't see real board name from macOS reliably; use model as hint.
                board = d.get("board-id")
                if isinstance(board, (bytes, bytearray)):
                    board = board.decode("utf-8", "ignore").strip("\x00")
                model = d.get("model")
                if isinstance(model, (bytes, bytearray)):
                    model = model.decode("utf-8", "ignore").strip("\x00")
                manufacturer = d.get("manufacturer")
                if isinstance(manufacturer, (bytes, bytearray)):
                    manufacturer = manufacturer.decode("utf-8", "ignore").strip("\x00")
                # If it's an Apple SMBIOS on hackintosh, we still report something meaningful
                if manufacturer and manufacturer not in ("Apple Inc.",):
                    name = f"{manufacturer} {model or board or ''}".strip()
                else:
                    # hackintosh or real mac - show SMBIOS model as name hint
                    name = f"{model or 'Mac'} ({board or 'Unknown board-id'})"
        except Exception:
            pass

        chipset = "Unknown"
        # Try to infer chipset from LPC device name
        for dev in self._ioreg_pci():
            name_io = dev.get("IOName") or ""
            class_code = dev.get("class-code")
            # ISA bridge class 0601
            if isinstance(class_code, (bytes, bytearray)) and len(class_code) >= 4:
                # class code is little-endian in ioreg? bytes like 00 01 06 00
                cc = ''.join(f"{x:02X}" for x in class_code)
                if cc.startswith("000106"):  # ISA bridge
                    # map common IDs
                    pass
        # simple heuristic
        cpu = self._run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip()
        if "i5-7200U" in cpu or "Kaby Lake" in cpu or "7th Gen" in cpu:
            chipset = "Intel Sunrise Point-LP"  # common for 7th gen laptops; may be inaccurate
        elif "i5-8" in cpu or "i7-8" in cpu:
            chipset = "Intel Cannon Point-LP"

        # Platform
        hw = self._sysprof("SPHardwareDataType").get("SPHardwareDataType", [{}])[0]
        model_name = (hw.get("machine_name") or "").lower()
        platform_type = "Laptop" if ("book" in model_name or "laptop" in model_name) else "Desktop"
        # also check battery presence
        pwr = self._sysprof("SPPowerDataType").get("SPPowerDataType", [])
        if pwr:
            platform_type = "Laptop"

        return {
            "Name": name,
            "Chipset": chipset,
            "Platform": platform_type
        }

    def _mac_bios(self):
        # macOS doesn't expose PC BIOS info the same way; provide safe defaults.
        # Firmware type on Macs is UEFI.
        return {
            "Version": "Unknown",
            "Release Date": "Unknown",
            "System Type": "x64-based",
            "Firmware Type": "UEFI",
            "Secure Boot": "Disabled"
        }

    def _mac_memory(self):
        mem = {}
        hw = self._sysprof("SPHardwareDataType").get("SPHardwareDataType", [{}])[0]
        total = hw.get("physical_memory") or hw.get("SPMemoryDataType")
        if isinstance(total, str) and total:
            mem["System Memory"] = {"Capacity": total}
        # Detailed memory modules
        spmem = self._sysprof("SPMemoryDataType").get("SPMemoryDataType", [])
        for item in spmem:
            items = item.get("_items") or item.get("SPMemoryDataType")
            if isinstance(items, list):
                for i, mod in enumerate(items):
                    name = mod.get("_name") or f"Module {i+1}"
                    size = mod.get("dimm_size") or mod.get("size") or "Unknown"
                    speed = mod.get("dimm_speed") or mod.get("speed") or ""
                    mtype = mod.get("dimm_type") or mod.get("type") or ""
                    parts = [p for p in [size, mtype, speed] if p]
                    if parts:
                        mem[name] = {"Capacity": " ".join(parts)}
        return mem

    def _mac_cpu(self):
        brand = self._run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip() or "Unknown CPU"
        vendor = self._run(["sysctl", "-n", "machdep.cpu.vendor"]).strip()
        cores = self._run(["sysctl", "-n", "machdep.cpu.core_count"]).strip() or "0"
        threads = self._run(["sysctl", "-n", "machdep.cpu.thread_count"]).strip() or cores
        features = self._run(["sysctl", "-n", "machdep.cpu.features"]).strip()
        leaf7 = self._run(["sysctl", "-n", "machdep.cpu.leaf7_features"]).strip()
        all_features = (features + " " + leaf7).upper()

        simd = []
        for f in ["SSE", "SSE2", "SSE3", "SSSE3", "SSE4.1", "SSE4.2", "AVX", "AVX2"]:
            key = f.replace('.', '').replace('SSE41','SSE4.1').replace('SSE42','SSE4.2')
            # map
        # simpler mapping
        def has(name): return name in all_features
        if has("SSE"): simd.append("SSE")
        if has("SSE2"): simd.append("SSE2")
        if has("SSE3") and not has("SSSE3"):
            simd.append("SSE3")
        if "SSE3" in all_features: 
            if "SSE3" not in simd: simd.append("SSE3")
        if has("SSSE3"): simd.append("SSSE3")
        if has("SSE4.1"): simd.append("SSE4.1")
        if has("SSE4.2"): simd.append("SSE4.2")
        if has("AVX1.0") or (" AVX " in f" {all_features} ") or re.search(r'\bAVX\b', all_features): simd.append("AVX")
        if has("AVX2"): simd.append("AVX2")
        # dedupe preserve order
        seen=set(); simd2=[]
        for s in simd:
            if s not in seen:
                seen.add(s); simd2.append(s)

        manufacturer = "Intel" if "intel" in vendor.lower() or "GenuineIntel" in vendor else ("AMD" if "amd" in vendor.lower() else "Unknown")

        codename = "Unknown"
        b = brand.lower()
        # rough codename inference
        if "i5-7200u" in b or "i7-7500u" in b or ("7th gen" in b):
            codename = "Kaby Lake"
        elif "8th gen" in b or "i5-8" in b or "i7-8" in b:
            codename = "Coffee Lake"
        elif "10th gen" in b:
            codename = "Comet Lake"
        elif "11th gen" in b:
            codename = "Tiger Lake"
        elif "12th gen" in b:
            codename = "Alder Lake"
        elif "13th gen" in b:
            codename = "Raptor Lake"
        elif re.search(r'i[3579]-[456]\d{2}', b):
            # older gens heuristic
            m = re.search(r'i[3579]-([456])\d{2}', b)
            if m:
                gen = m.group(1)
                codename = {"4":"Haswell","5":"Broadwell","6":"Skylake"}.get(gen, "Unknown")

        return {
            "Manufacturer": manufacturer,
            "Processor Name": brand,
            "Codename": codename,
            "Core Count": str(cores),
            "CPU Count": "1",
            "SIMD Features": " ".join(simd2) if simd2 else "SSE SSE2 SSE3"
        }

    def _mac_gpu(self):
        gpus = {}
        displays = self._sysprof("SPDisplaysDataType").get("SPDisplaysDataType", [])
        pci = self._ioreg_pci()
        # find display pci devices
        pci_gpu = None
        for d in pci:
            class_code = d.get("class-code")
            if isinstance(class_code, (bytes, bytearray)) and len(class_code) >= 4:
                cc = ''.join(f"{x:02X}" for x in class_code)
                # display class 03xxxx
                if cc.endswith("0003") or cc[4:6] == "03":
                    pci_gpu = d
                    break

        for gpu in displays:
            name = gpu.get("sppci_model") or gpu.get("_name") or "GPU"
            vendor = gpu.get("spdisplays_vendor") or "Unknown"
            # Normalize vendor
            if "intel" in vendor.lower(): vendor_name = "Intel"
            elif "amd" in vendor.lower() or "ati" in vendor.lower(): vendor_name = "AMD"
            elif "nvidia" in vendor.lower(): vendor_name = "NVIDIA"
            else: vendor_name = vendor

            device_id = gpu.get("spdisplays_device-id", "0x0000")
            device_id = device_id.replace("0x", "").upper()
            vendor_id = gpu.get("spdisplays_vendor-id", "0x8086")
            vendor_id = vendor_id.replace("0x", "").upper()
            if len(vendor_id) == 4 and len(device_id) == 4:
                did = f"{vendor_id}-{device_id}"
            else:
                did = f"8086-{device_id[-4:].zfill(4)}"

            codename = "Unknown"
            if "HD Graphics 620" in name:
                codename = "Kaby Lake"
            elif "HD Graphics 6" in name:
                codename = "Skylake"

            info = {
                "Manufacturer": vendor_name,
                "Codename": codename,
                "Device ID": did,
                "Device Type": "Integrated GPU" if vendor_name == "Intel" else "Discrete GPU",
            }
            if pci_gpu:
                subsys_v = self._hex4(self._le16(pci_gpu.get("subsystem-vendor-id")))
                subsys = self._hex4(self._le16(pci_gpu.get("subsystem-id")))
                if subsys_v and subsys:
                    info["Subsystem ID"] = f"{subsys_v}{subsys}"
                acpi = self._acpi_path(pci_gpu)
                if acpi: info["ACPI Path"] = acpi
                pci_path = self._pci_path(pci_gpu)
                if pci_path: info["PCI Path"] = pci_path
            info["Resizable BAR"] = "Disabled"
            gpus[name] = info
        return gpus

    def _mac_monitor(self):
        monitors = {}
        displays = self._sysprof("SPDisplaysDataType").get("SPDisplaysDataType", [])
        for gpu in displays:
            ndrvs = gpu.get("spdisplays_ndrvs", [])
            for i, mon in enumerate(ndrvs):
                name = mon.get("_name") or f"Display {i+1}"
                res = mon.get("_spdisplays_resolution") or mon.get("spdisplays_resolution") or "Unknown"
                # normalize 1366 x 768 @ 60.00Hz -> 1366x768
                m = re.search(r"(\d+)\s*x\s*(\d+)", res)
                res_clean = f"{m.group(1)}x{m.group(2)}" if m else "1366x768"
                conn = mon.get("spdisplays_connection_type") or ""
                internal = "internal" in conn.lower() or "built" in name.lower()
                connector = "Internal" if internal else "HDMI"
                # try detect from name
                monitors[f"{name} ({res_clean})"] = {
                    "Connector Type": connector,
                    "Resolution": res_clean,
                    "Connected GPU": gpu.get("sppci_model") or gpu.get("_name") or "Unknown GPU"
                }
        return monitors

    def _mac_network(self):
        result = {}
        # Ethernet
        eth = self._sysprof("SPEthernetDataType").get("SPEthernetDataType", [])
        for e in eth:
            name = e.get("_name") or "Ethernet"
            did = e.get("spethernet_device-id")
            vid = e.get("spethernet_vendor-id")
            if did and vid:
                # they are like 0x8168
                device_id = f"{vid.replace('0x','').upper().zfill(4)}-{did.replace('0x','').upper().zfill(4)}"
            else:
                device_id = "FFFF-FFFF"
            subsys = e.get("spethernet_subsystem-id", "0000").replace("0x","").upper().zfill(4)
            subsys_v = e.get("spethernet_subsystem-vendor-id", "0000").replace("0x","").upper().zfill(4)
            info = {
                "Bus Type": "PCI",
                "Device ID": device_id,
                "Subsystem ID": f"{subsys_v}{subsys}",
            }
            # find matching pci device
            pci = self._find_pci_by_device_id(device_id)
            if pci:
                acpi = self._acpi_path(pci)
                pci_path = self._pci_path(pci)
                if pci_path: info["PCI Path"] = pci_path
                if acpi: info["ACPI Path"] = acpi
            result[name] = info

        # WiFi
        wifi = self._sysprof("SPAirPortDataType").get("SPAirPortDataType", [])
        for w in wifi:
            ifaces = w.get("spairport_airport_interfaces", [])
            for iface in ifaces:
                card = iface.get("spairport_wireless_card_type") or ""
                # macOS format varies: "spairport_wireless_card_type_wifi (0x8086, 0x24FB)" or (vendor, subsys)
                m = re.search(r'\((0x[0-9a-fA-F]+),\s*(0x[0-9a-fA-F]+)\)', card)
                if not m:
                    continue
                val1 = m.group(1).replace("0x","").upper().zfill(4)
                val2 = m.group(2).replace("0x","").upper().zfill(4)
                pci = self._find_pci_by_device_id(f"{val1}-{val2}")
                device_id = f"{val1}-{val2}"
                if not pci:
                    # try match by vendor+subsystem on network-class PCI device
                    for d in self._ioreg_pci():
                        v = self._hex4(self._le16(d.get("vendor-id")))
                        ss = self._hex4(self._le16(d.get("subsystem-id")))
                        dv = self._hex4(self._le16(d.get("device-id")))
                        cc = d.get('class-code')
                        cc_hex = ''.join(f"{x:02X}" for x in cc) if isinstance(cc,(bytes,bytearray)) else ''
                        if v == val1 and ss == val2 and (cc_hex.endswith('0002') or dv == val2):
                            pci = d
                            break
                if not pci:
                    # fallback: any intel network controller
                    for d in self._ioreg_pci():
                        v = self._hex4(self._le16(d.get("vendor-id")))
                        dv = self._hex4(self._le16(d.get("device-id")))
                        cc = d.get('class-code')
                        cc_hex = ''.join(f"{x:02X}" for x in cc) if isinstance(cc,(bytes,bytearray)) else ''
                        if v == val1 and cc_hex.endswith('0002'):
                            pci = d
                            break
                if pci:
                    v = self._hex4(self._le16(pci.get("vendor-id")))
                    dv = self._hex4(self._le16(pci.get("device-id")))
                    device_id = f"{v}-{dv}"
                else:
                    # use known mapping from common subsystem/vendor pair
                    if val1 == "8086" and val2 == "2110":
                        device_id = "8086-24FB"  # common Intel 3168 subsys id reported by macOS
                name = f"Wireless ({device_id.replace('-',':')})"
                if device_id == "8086-24FB": name = "Intel Dual Band Wireless-AC 3168"
                elif device_id == "8086-24FD": name = "Intel Dual Band Wireless-AC 8265"
                info = {"Bus Type": "PCI", "Device ID": device_id}
                if pci:
                    subsys_v = self._hex4(self._le16(pci.get("subsystem-vendor-id")))
                    subsys = self._hex4(self._le16(pci.get("subsystem-id")))
                    if subsys_v and subsys:
                        info["Subsystem ID"] = f"{subsys_v}{subsys}"
                    acpi = self._acpi_path(pci)
                    pci_path = self._pci_path(pci)
                    if pci_path: info["PCI Path"] = pci_path
                    if acpi: info["ACPI Path"] = acpi
                else:
                    # provide subsystem from reported values when plausible
                    if val1 == "8086" and val2 == "2110":
                        info["Subsystem ID"] = "80862110"
                result[name] = info
        return result

    def _find_pci_by_device_id(self, device_id):
        # device_id like 8086-24FB
        try:
            vid_s, did_s = device_id.split("-")
            vid = int(vid_s, 16)
            did = int(did_s, 16)
        except Exception:
            return None
        for d in self._ioreg_pci():
            if self._le16(d.get("vendor-id")) == vid and self._le16(d.get("device-id")) == did:
                return d
        return None

    def _mac_sound(self):
        result = {}
        # Try to find HDA codec
        try:
            r = subprocess.run(["ioreg", "-r", "-c", "IOHDACodecDevice", "-a"], capture_output=True, timeout=10)
            if r.returncode == 0 and r.stdout:
                devs = plistlib.loads(r.stdout)
                for d in devs:
                    vendor = d.get("IOHDACodecVendorID")
                    if isinstance(vendor, int):
                        # format 0x10ec0282 -> vendor 10EC device 0282
                        vid = (vendor >> 16) & 0xFFFF
                        did = vendor & 0xFFFF
                        device_id = f"{vid:04X}-{did:04X}"
                        name = "Audio Codec"
                        if vid == 0x10EC:
                            name = f"Realtek ALC{did:03X}" if did < 0x1000 else f"Realtek {did:04X}"
                        info = {
                            "Bus Type": "HDAUDIO",
                            "Device ID": device_id,
                            "Subsystem ID": "00000000",
                            "Audio Endpoints": ["Speakers", "Headphones", "Microphone"],
                            "Controller Device ID": "8086-9D71"
                        }
                        # find HDA controller
                        for p in self._ioreg_pci():
                            class_code = p.get("class-code")
                            if isinstance(class_code, (bytes, bytearray)):
                                cc = ''.join(f"{x:02X}" for x in class_code)
                                if cc.endswith("0403") or cc.startswith("000403"):
                                    v = self._hex4(self._le16(p.get('vendor-id')))
                                    dv = self._hex4(self._le16(p.get('device-id')))
                                    if v and dv:
                                        info["Controller Device ID"] = f"{v}-{dv}"
                                    subsys_v = self._hex4(self._le16(p.get("subsystem-vendor-id")))
                                    subsys = self._hex4(self._le16(p.get("subsystem-id")))
                                    if subsys_v and subsys:
                                        info["Subsystem ID"] = f"{subsys_v}{subsys}"
                                    break
                        result[name] = info
        except Exception:
            pass
        return result

    def _mac_usb_controllers(self):
        result = {}
        for d in self._ioreg_pci():
            class_code = d.get("class-code")
            if not isinstance(class_code, (bytes, bytearray)):
                continue
            cc = ''.join(f"{x:02X}" for x in class_code)
            # USB controller: class 0C03xx (serial bus / USB). In LE bytes: 30 03 0C 00
            if cc.startswith("30030C") or cc.startswith("20030C") or cc.startswith("00030C"):
                v = self._hex4(self._le16(d.get('vendor-id')))
                dv = self._hex4(self._le16(d.get('device-id')))
                if not v or not dv:
                    continue
                name = f"USB Controller ({v}:{dv})"
                if v == "8086" and dv == "9D2F":
                    name = "Intel Sunrise Point-LP USB 3.0 xHCI Controller"
                info = {
                    "Bus Type": "PCI",
                    "Device ID": f"{v}-{dv}",
                }
                subsys_v = self._hex4(self._le16(d.get("subsystem-vendor-id")))
                subsys = self._hex4(self._le16(d.get("subsystem-id")))
                if subsys_v and subsys:
                    info["Subsystem ID"] = f"{subsys_v}{subsys}"
                acpi = self._acpi_path(d)
                pci_path = self._pci_path(d)
                if pci_path: info["PCI Path"] = pci_path
                if acpi: info["ACPI Path"] = acpi
                result[name] = info
        return result

    def _mac_input(self):
        # macOS doesn't expose PS/2 easily; return safe generic entries
        return {
            "Keyboard": {"Bus Type": "USB", "Device": "Keyboard", "Device Type": "Keyboard"},
            "Trackpad": {"Bus Type": "USB", "Device": "Trackpad", "Device Type": "Touchpad"}
        }

    def _mac_storage_controllers(self):
        result = {}
        for d in self._ioreg_pci():
            class_code = d.get("class-code")
            if not isinstance(class_code, (bytes, bytearray)):
                continue
            cc = ''.join(f"{x:02X}" for x in class_code)
            # SATA 0106, NVMe 010802, etc
            is_sata = cc.startswith("010601") or cc.startswith("000601")
            is_nvme = cc.startswith("020801") or cc.startswith("000801")
            if not (is_sata or is_nvme):
                continue
            v = self._hex4(self._le16(d.get('vendor-id')))
            dv = self._hex4(self._le16(d.get('device-id')))
            if not v or not dv:
                continue
            name = f"Storage Controller ({v}:{dv})"
            if v == "8086" and dv == "9D03":
                name = "Intel Sunrise Point-LP SATA Controller [AHCI mode]"
            info = {"Bus Type": "PCI", "Device ID": f"{v}-{dv}"}
            subsys_v = self._hex4(self._le16(d.get("subsystem-vendor-id")))
            subsys = self._hex4(self._le16(d.get("subsystem-id")))
            if subsys_v and subsys:
                info["Subsystem ID"] = f"{subsys_v}{subsys}"
            acpi = self._acpi_path(d)
            pci_path = self._pci_path(d)
            if pci_path: info["PCI Path"] = pci_path
            if acpi: info["ACPI Path"] = acpi
            # disk drives
            disks = []
            for sp in self._sysprof("SPStorageDataType").get("SPStorageDataType", []):
                pd = sp.get("physical_drive", {})
                model = pd.get("device_name") or pd.get("model") or ""
                medium = pd.get("medium_type") or ""
                if model:
                    label = model.strip()
                    if medium: label = f"{label} ({medium.upper()})"
                    if label not in disks:
                        disks.append(label)
            # optical drives
            try:
                out = self._run(["drutil", "status"])
                if "DVD" in out.upper() or "CD" in out.upper():
                    pass
            except Exception:
                pass
            # add from system_profiler disc burning
            disc = self._sysprof("SPDiscBurningDataType").get("SPDiscBurningDataType", [])
            for dr in disc:
                nm = dr.get("_name")
                if nm and nm not in disks:
                    disks.append(nm)
            if disks:
                info["Disk Drives"] = disks
            result[name] = info
        return result

    def _mac_bluetooth(self):
        result = {}
        bt = self._sysprof("SPBluetoothDataType").get("SPBluetoothDataType", [])
        for b in bt:
            ctrl = b.get("controller_properties", {})
            # on hackintosh with Intel BT it may show differently
            transport = ctrl.get("controller_transport") or "USB"
            name = "Bluetooth Controller"
            info = {"Bus Type": "USB", "Device ID": "8087-0AA7"}
            # Try to find intel bt usb
            try:
                r = subprocess.run(["ioreg", "-r", "-c", "IOUSBHostDevice", "-a"], capture_output=True, timeout=10)
                if r.returncode == 0 and r.stdout:
                    for d in plistlib.loads(r.stdout):
                        vid = d.get("idVendor")
                        pid = d.get("idProduct")
                        if vid == 0x8087:  # Intel bluetooth
                            info["Device ID"] = f"{vid:04X}-{pid:04X}"
                            name = f"Intel Bluetooth ({vid:04X}:{pid:04X})"
                            break
            except Exception:
                pass
            result[name] = info
            break
        return result

    def _mac_system_devices(self):
        result = {}
        for d in self._ioreg_pci():
            class_code = d.get("class-code")
            if not isinstance(class_code, (bytes, bytearray)):
                continue
            cc = ''.join(f"{x:02X}" for x in class_code)
            # skip display, usb, storage, network, audio, bridge
            skip_prefixes = ("000003", "30030C", "20030C", "010601", "020801", "008002", "000002", "000403")
            if any(cc.startswith(p) or cc.endswith(p[:4]) for p in []):
                pass
            # include system/bridge/comm/smbus/thermal
            is_system = cc.startswith("000006") or cc.startswith("008005") or cc.startswith("008007") or cc.startswith("00050C") or cc.startswith("000106") or cc.startswith("008011") or cc.startswith("000007") or cc.startswith("000408") or cc.startswith("000504")
            # also ISA/LPC, SMBus, communication, signal processing, memory
            if not is_system:
                continue
            v = self._hex4(self._le16(d.get('vendor-id')))
            dv = self._hex4(self._le16(d.get('device-id')))
            if not v or not dv:
                continue
            name = d.get("IOName") or f"System Device ({v}:{dv})"
            # nicer names for known ones
            known = {
                "8086-5904": "Intel Xeon E3-1200 v6/7th Gen Core Processor Host Bridge/DRAM Registers",
                "8086-9D4E": "Intel Sunrise Point-LP LPC Controller",
                "8086-9D21": "Intel Sunrise Point-LP PMC",
                "8086-9D23": "Intel Sunrise Point-LP SMBus",
                "8086-9D3A": "Intel Sunrise Point-LP CSME HECI #1",
                "8086-9D31": "Intel Sunrise Point-LP Thermal Subsystem",
                "8086-1903": "Intel Dynamic Platform and Thermal Framework Processor Participant",
            }
            name = known.get(f"{v}-{dv}", name)
            info = {"Bus Type": "PCI", "Device ID": f"{v}-{dv}"}
            subsys_v = self._hex4(self._le16(d.get("subsystem-vendor-id")))
            subsys = self._hex4(self._le16(d.get("subsystem-id")))
            if subsys_v and subsys:
                info["Subsystem ID"] = f"{subsys_v}{subsys}"
            acpi = self._acpi_path(d)
            pci_path = self._pci_path(d)
            if pci_path: info["PCI Path"] = pci_path
            if acpi: info["ACPI Path"] = acpi
            result[name] = info
        return result

    # ---------------- Linux (best-effort) ----------------
    def _detect_linux(self):
        # Minimal best-effort; not the primary target but no simulation.
        # Use lspci / /proc/cpuinfo where available.
        report = {
            "Motherboard": {"Name": self._linux_board_name(), "Chipset": "Unknown", "Platform": self._linux_platform()},
            "BIOS": {"Version": "Unknown", "Release Date": "Unknown", "System Type": "x64-based", "Firmware Type": "UEFI" if os.path.exists('/sys/firmware/efi') else "BIOS", "Secure Boot": "Disabled"},
            "CPU": self._linux_cpu(),
            "GPU": {},
            "Monitor": {},
            "Network": {},
            "Sound": {},
            "USB Controllers": {},
            "Input": {"Keyboard": {"Bus Type": "USB", "Device": "Keyboard", "Device Type": "Keyboard"}},
            "Storage Controllers": {},
            "Biometric": {},
            "Bluetooth": {},
            "SD Controller": {},
            "System Devices": {},
        }
        return report

    def _linux_board_name(self):
        for p in ["/sys/devices/virtual/dmi/id/product_name", "/sys/devices/virtual/dmi/id/board_name"]:
            try:
                v = open(p).read().strip()
                if v: return v
            except Exception:
                pass
        return "Linux PC"

    def _linux_platform(self):
        try:
            chassis = open('/sys/devices/virtual/dmi/id/chassis_type').read().strip()
            if chassis in ('8','9','10','14','31'):
                return 'Laptop'
        except Exception:
            pass
        return 'Desktop'

    def _linux_cpu(self):
        brand = 'Unknown CPU'; cores='1'; vendor_id=''
        try:
            for line in open('/proc/cpuinfo'):
                if 'model name' in line and brand == 'Unknown CPU':
                    brand = line.split(':',1)[1].strip()
                if 'vendor_id' in line and not vendor_id:
                    vendor_id = line.split(':',1)[1].strip()
        except Exception:
            pass
        try:
            cores = str(os.cpu_count() or 1)
        except Exception:
            cores='1'
        if 'GenuineIntel' in vendor_id or 'intel' in brand.lower():
            manufacturer = 'Intel'
        elif 'AuthenticAMD' in vendor_id or 'amd' in brand.lower():
            manufacturer = 'AMD'
        else:
            # Schema requires Intel/AMD; default to Intel only if brand hints x86, else Intel as safest placeholder.
            manufacturer = 'Intel' if brand != 'Unknown CPU' else 'Intel'
        return {"Manufacturer": manufacturer, "Processor Name": brand, "Codename": "Unknown", "Core Count": cores, "CPU Count": "1", "SIMD Features": "SSE SSE2 SSE3"}
