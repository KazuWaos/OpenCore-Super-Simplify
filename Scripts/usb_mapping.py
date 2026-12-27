"""GUI bridge for the bundled USB port mapping source in Scripts/usbtoolbox."""

import hashlib
import platform
import plistlib
from pathlib import Path


class USBToolBoxSession:
    def __init__(self, data_dir, log=lambda _message: None):
        self.data_dir = Path(data_dir)
        self.log = log
        self.mapper = None
        self.shared = None
        self.base = None
        self.warnings = []
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def start(self):
        self.warnings = []
        system = platform.system()
        if system == "Windows":
            module_name = "Scripts.usbtoolbox.Windows"
        elif system == "Darwin":
            module_name = "Scripts.usbtoolbox.macOS"
        else:
            raise RuntimeError(
                "La detección nativa de puertos no está disponible en Linux. "
                "Haz el mapeo en Windows/macOS o continúa sin mapa USB."
            )

        try:
            from Scripts.usbtoolbox import base
            from Scripts.usbtoolbox.Scripts import shared
            import importlib

            # The upstream BaseUSBMap constructor opens a terminal menu. The GUI
            # drives the same platform discovery class directly, without its TUI.
            base.BaseUSBMap.monu = lambda _self: None
            shared.current_dir = self.data_dir
            module = importlib.import_module(module_name)
            if system == "Windows" and not getattr(module, "WMI_AVAILABLE", True):
                warning = "Falta una dependencia de Windows; los nombres de dispositivos y los puertos compañeros pueden detectarse de forma incompleta."
                self.warnings.append(warning)
                self.log("Aviso: " + warning)
            mapper_class = module.WindowsUSBMap if system == "Windows" else module.macOSUSBMap
            self.mapper = mapper_class()
            self.mapper.settings["use_native"] = False
            self.mapper.settings["use_legacy_native"] = False
            self.mapper.settings["auto_bind_companions"] = True
            self.shared = shared
            self.base = base
            self.mapper.controllers = None
            self.mapper.controllers_historical = None
            self.log("Detectando controladores y puertos USB...")
            self.mapper.get_controllers()
        except Exception as error:
            self.mapper = None
            message = str(error).strip() or error.__class__.__name__
            if system == "Darwin" and any(word in message.lower() for word in ("objc", "foundation", "iokit", "module")):
                raise RuntimeError(
                    "No se pudo iniciar el mapeo USB en macOS. El Python elegido debe incluir PyObjC/IOKit. "
                    "En macOS la detección es más limitada; si es posible, realiza este paso desde Windows.\n\n" + message
                ) from error
            if system == "Windows" and any(word in message.lower() for word in ("wmi", "usbdump", "permission", "access")):
                raise RuntimeError(
                    "No se pudo consultar el mapeo USB en Windows. Comprueba que estás usando Windows de 64 bits, "
                    "que el componente de análisis USB está disponible y que WMI funciona.\n\n" + message
                ) from error
            raise RuntimeError("No se pudo iniciar el mapeo USB: " + message) from error
        return self.snapshot()

    def refresh(self):
        if self.mapper is None:
            return self.start()
        self.mapper.update_devices()
        return self.snapshot()

    @staticmethod
    def _walk_devices(devices):
        names = []
        for device in devices or []:
            if isinstance(device, str):
                names.append(device)
                continue
            if not isinstance(device, dict) or device.get("error"):
                continue
            name = str(device.get("name") or "Dispositivo USB").strip()
            speed = device.get("speed")
            if speed is not None:
                try:
                    name += " (" + str(speed) + ")"
                except Exception:
                    pass
            names.append(name)
            names.extend(USBToolBoxSession._walk_devices(device.get("devices")))
        return names

    @staticmethod
    def _controller_key(controller, index):
        identifiers = controller.get("identifiers", {})
        stable = next((identifiers.get(key) for key in ("instance_id", "path", "acpi_path", "pci_id", "location_id") if identifiers.get(key)), None)
        if stable is None:
            stable = controller.get("name", "controller") + ":" + str(index)
        digest = hashlib.sha1(repr(stable).encode("utf-8", errors="replace")).hexdigest()[:12]
        return digest

    def snapshot(self):
        if not self.mapper or not self.mapper.controllers_historical:
            return {"controllers": [], "supported": self.mapper is not None, "warnings": list(self.warnings)}
        rows = []
        for controller_index, controller in enumerate(self.mapper.controllers_historical):
            ckey = self._controller_key(controller, controller_index)
            try:
                controller_type = str(self.shared.USBControllerTypes(controller.get("class", 9999)))
                controller_is_xhci = int(controller.get("class", 9999)) == int(self.shared.USBControllerTypes.XHCI)
            except Exception:
                controller_type = "Controlador USB"
                controller_is_xhci = False
            ports = []
            for port in controller.get("ports", []):
                devices = self._walk_devices(port.get("devices"))
                guessed = port.get("guessed")
                configured_type = port.get("type")
                try:
                    speed = str(self.shared.USBDeviceSpeeds(port.get("class", 9999)))
                except Exception:
                    speed = "Velocidad desconocida"
                try:
                    guessed_name = str(self.shared.USBPhysicalPortTypes(guessed)) if guessed is not None else ""
                except Exception:
                    guessed_name = ""
                try:
                    configured_name = str(self.shared.USBPhysicalPortTypes(configured_type)) if configured_type is not None else ""
                except Exception:
                    configured_name = ""
                pkey = f"{ckey}:{int(port.get('index', 0))}"
                ports.append({
                    "key": pkey,
                    "index": int(port.get("index", 0)),
                    "name": str(port.get("name") or f"Puerto {port.get('index', '?')}"),
                    "speed": speed,
                    "devices": devices,
                    "populated": bool(devices),
                    "guessed": int(guessed) if guessed is not None else None,
                    "guessed_name": guessed_name,
                    "type": int(configured_type) if configured_type is not None else None,
                    "type_name": configured_name,
                    "selected": bool(port.get("selected", devices)),
                })
            rows.append({
                "key": ckey,
                "name": str(controller.get("name") or f"Controlador {controller_index + 1}"),
                "type": controller_type,
                "xhci": controller_is_xhci,
                "ports": ports,
            })
        return {"controllers": rows, "supported": True, "warnings": list(self.warnings)}

    def create_map(self, selections, output_dir):
        if not self.mapper or not self.mapper.controllers_historical:
            raise RuntimeError("Primero detecta los puertos USB.")

        selected_total = 0
        template_path = Path(__file__).parent / "usbtoolbox" / "resources" / "Info.plist"
        with template_path.open("rb") as file:
            template = plistlib.load(file)

        type_values = {int(value) for value in self.shared.USBPhysicalPortTypes}
        for controller_index, controller in enumerate(self.mapper.controllers_historical):
            ckey = self._controller_key(controller, controller_index)
            for port in controller.get("ports", []):
                key = f"{ckey}:{int(port.get('index', 0))}"
                selected, port_type = selections.get(key, (False, None))
                port["selected"] = bool(selected)
                port["type"] = int(port_type) if port_type is not None else None

        # Link USB 2/3 companion ports on Windows when the controller topology allows it.
        paired = set()
        if self.mapper.settings.get("auto_bind_companions", True):
            for controller in self.mapper.controllers_historical:
                for port in controller.get("ports", []):
                    companion = self.mapper.get_companion_port(port)
                    if companion is None or id(port) in paired or id(companion) in paired:
                        continue
                    paired.update((id(port), id(companion)))
                    if port.get("selected") or companion.get("selected"):
                        chosen_type = port.get("type")
                        if chosen_type is None:
                            chosen_type = companion.get("type")
                        port["selected"] = companion["selected"] = True
                        if chosen_type is not None:
                            port["type"] = companion["type"] = chosen_type

        personalities = template.setdefault("IOKitPersonalities", {})
        for controller_index, controller in enumerate(self.mapper.controllers_historical):
            chosen = [port for port in controller.get("ports", []) if port.get("selected")]
            if not chosen:
                continue
            for port in chosen:
                if port.get("type") is None and port.get("guessed") is None:
                    raise RuntimeError(f"El puerto {port.get('name')} no tiene tipo de conector. Selecciona uno en la lista.")
                port_type = port.get("type") if port.get("type") is not None else port.get("guessed")
                if int(port_type) not in type_values:
                    raise RuntimeError(f"Tipo de conector no válido en {port.get('name')}.")

            selected_total += len(chosen)
            if int(controller.get("class", 9999)) == int(self.shared.USBControllerTypes.XHCI) and len(chosen) > 15:
                raise RuntimeError(
                    f"{controller.get('name')} tiene {len(chosen)} puertos seleccionados. "
                    "El límite habitual de XHCI es 15; desmarca los puertos que no vayas a usar."
                )

            identifiers = controller.get("identifiers", {})
            if identifiers.get("acpi_path"):
                acpi_name = identifiers["acpi_path"].rpartition(".")[2]
                personality_name = acpi_name if self.mapper.check_unique(
                    lambda item: item.get("identifiers", {}).get("acpi_path", "").rpartition(".")[2],
                    lambda item: bool(item.get("identifiers", {}).get("acpi_path")), controller
                ) else identifiers["acpi_path"].lstrip("\\")
            elif identifiers.get("bdf"):
                personality_name = ":".join(str(item) for item in identifiers["bdf"])
            else:
                personality_name = controller.get("name", f"Controller{controller_index}")

            personality = {
                "CFBundleIdentifier": "com.dhinakg.USBToolBox.kext",
                "IOClass": "USBToolBox",
                "IOProviderClass": "IOPCIDevice",
                "IOMatchCategory": "USBToolBox",
                "IOProviderMergeProperties": {"ports": {}, "port-count": None},
            }
            personality.update(self.mapper.choose_matching_key(controller))
            port_name_index = {}
            highest_index = 0
            for port in chosen:
                port_index = int(port["index"])
                highest_index = max(highest_index, port_index)
                if int(controller.get("class", 9999)) == int(self.shared.USBControllerTypes.XHCI) and int(port.get("class", 9999)) == int(self.shared.USBDeviceSpeeds.SuperSpeed):
                    prefix = "SS"
                elif int(controller.get("class", 9999)) == int(self.shared.USBControllerTypes.XHCI) and int(port.get("class", 9999)) == int(self.shared.USBDeviceSpeeds.HighSpeed):
                    prefix = "HS"
                else:
                    prefix = "PRT"
                port_name_index[prefix] = port_name_index.get(prefix, 0) + 1
                port_name = prefix + str(port_name_index[prefix]).zfill(4 - len(prefix))
                personality["IOProviderMergeProperties"]["ports"][port_name] = {
                    "port": bytes.fromhex(f"{port_index:08x}")[::-1],
                    "UsbConnector": int(port.get("type") if port.get("type") is not None else port.get("guessed")),
                }
                if port.get("comment"):
                    personality["IOProviderMergeProperties"]["ports"][port_name]["#comment"] = port["comment"]
            personality["IOProviderMergeProperties"]["port-count"] = bytes.fromhex(f"{highest_index:08x}")[::-1]
            personalities[personality_name] = personality

        if selected_total == 0:
            raise RuntimeError("No has seleccionado puertos para el mapa USB.")

        template["OSBundleLibraries"] = {"com.dhinakg.USBToolBox.kext": "1.0.0"}
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        bundle = output_dir / "UTBMap.kext"
        if bundle.exists():
            import shutil
            shutil.rmtree(bundle)
        contents = bundle / "Contents"
        contents.mkdir(parents=True, exist_ok=True)
        with (contents / "Info.plist").open("wb") as file:
            plistlib.dump(template, file, sort_keys=True)
        return bundle
