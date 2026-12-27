# macOS Assistant — Graphical Interface (Windows / Linux / macOS)

This version provides a cross-platform graphical interface with a guided, Setup Assistant–style flow and no terminal interaction required. The first screen lets you choose **Español** or **English**; the selected language is applied to the interface, dialogs, and assistant messages.

## Assistant flow

1. **Language:** choose Español or English.
2. **Welcome:** introduction to the assistant.
3. **Terms:** read and accept the terms to enable **Continue**.
4. **Detection:** click **Detect Hardware**. The assistant inspects the computer and shows an inline summary on the same screen. **Continue** stays disabled until detection finishes.
   - On Windows you can also generate the full hardware report.
   - From any system you can load an existing `Report.json`.
5. **Compatibility:** shows the hardware's supported macOS range ("Supports from macOS … up to macOS …"), the real analysis results with supported, limited-with-patches, and unsupported devices, a scrollable list, and the **¡Alto!** warnings block when needed.
6. **Configuration:** lets you adjust the macOS version, shows the suggested SMBIOS model, indicates whether post-installation patches are required, and offers to download macOS Recovery.
7. **USB Mapping:** guides you through testing physical ports one by one. Native detection and custom map generation are available on Windows and macOS; on Linux the automatic configuration is used, or this step can be done from Windows/macOS. The map is integrated into the EFI as `UTBMap.kext` and registered in `config.plist`.
8. **Build EFI:** downloads the required bootloader resources and kexts, builds the real EFI, and, if selected, downloads macOS Recovery into `Results/com.apple.recovery.boot`. Process details are hidden by default; click **> Show process details** to expand them and watch the files being copied and downloaded in real time.
9. **Finished:** shows the generated folder, lets you open it or copy it to a USB drive, and displays the acknowledgements to the developers and projects that make the assistant possible.

## How to use

### Windows
1. Double-click `OpCore-Simplify-GUI.bat`. If Python 3 with Tkinter is not found, the launcher automatically downloads and installs the official build from python.org and shows a window with a progress bar.
2. Choose a language and follow the assistant steps.
3. In **Detection**, click **Detect Hardware** (or create/load a `Report.json`).
4. Complete compatibility and configuration, then click **Build EFI**.

### macOS
1. Double-click `OpCore-Simplify-GUI.command` (or run `./OpCore-Simplify-GUI.sh`). If Python 3 with Tkinter is not found, the launcher automatically downloads and installs the official build from python.org and shows a window with a progress bar (macOS will ask for your administrator password to install).
2. Choose a language and follow the assistant steps.
3. Click **Detect Hardware** or load a `Report.json`.
4. Complete the steps and click **Build EFI**.

### Linux
1. Run `./OpCore-Simplify-GUI.sh` (or `python3 OpCore-Simplify-GUI.py`).
2. Choose a language, detect the hardware or load a `Report.json`.
3. Complete the steps and click **Build EFI**.

## Requirements

- Python 3.
- Tkinter (normally included on Windows/macOS; Linux may require `python3-tk`).
- On Windows and macOS, if no usable Python 3 with Tkinter is available, the launcher automatically downloads and installs Python 3.14.6 from python.org; this requires an internet connection (and administrator permission on macOS).
- Internet connection to download bootloader resources, kexts, and macOS Recovery.
- USB port detection on macOS requires a Python build with PyObjC/IOKit; on Windows, 64-bit Windows 10/11 with WMI enabled is recommended. Port detection is more complete on Windows.

## Included files

- `OpCore-Simplify-GUI.py` – cross-platform graphical assistant.
- `OpCore-Simplify-GUI.bat` – Windows launcher.
- `OpCore-Simplify-GUI.command` – macOS launcher.
- `OpCore-Simplify-GUI.sh` – Linux launcher.
- `OpCore-Simplify.py` – real engine that analyzes hardware and builds the EFI.
- `Scripts/` – modules and resources required for analysis and EFI generation.
- `Scripts/cacert.pem` – bundled root certificates used to validate HTTPS downloads even when the system does not provide a complete certificate store.
- `OCK_Files/` – base resources used to build the EFI.
- `Fonts/` – SF Pro Text and SF Pro Display fonts (Regular and Bold) copied from Apple's SF Pro Fonts package installed on macOS; the interface registers them at startup and falls back to native system fonts if unavailable.
- `README_GUI_ES.md` and `README_GUI_EN.md` – this documentation.

## Important notes

- The assistant **does not install macOS or format drives**: it only analyzes hardware, builds the EFI, and copies files to the selected drive.
- Copying to USB replaces any existing `EFI` and `com.apple.recovery.boot` folders on the destination. Double-check the selected drive.
- To boot from the EFI on most systems, the USB/EFI partition must use FAT32 (MS-DOS/FAT) with a GPT partition scheme.
- The custom USB port map is installed as `UTBMap.kext` and replaces the default map. Do not exceed 15 ports per XHCI controller.
- The macOS Recovery download is stored in `Results/com.apple.recovery.boot` and requires an internet connection.
- Compatibility is not guaranteed: review the warnings before continuing and verify the generated files.
- Unknown or unsupported network adapters are shown as **Unsupported / no support** and disabled; an empty range is never presented as supported. Network IDs exported in other formats (lowercase, prefixes, or device paths) are normalized so genuinely compatible hardware is not discarded.
- The interface draws its own controls: checked boxes are blue with a checkmark, menus and progress bars are rounded, and scrollbars are rounded gray pills that widen on mouse hover. Scrollbars only appear when the content is taller than the available space.
- The interface typography uses SF Pro Text and SF Pro Display bundled in `Fonts/`. The assistant loads them automatically at startup (privately for the process on macOS and Windows; prepared in the user font directory on Linux). No manual installation is needed; see Apple's license terms in `Fonts/LICENSE.txt`.

## Credits and acknowledgements

With thanks to the developers and maintainers of OpenCore Simplify, OpenCorePkg (Acidanthera), USBToolBox, and OpenCore Legacy Patcher (Dortania), and to everyone contributing testing, documentation, and support.

This assistant is independent and is not affiliated with or endorsed by Apple. Apple and macOS are trademarks of Apple Inc.
