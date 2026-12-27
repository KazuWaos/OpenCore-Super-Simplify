# Asistente macOS — interfaz gráfica (Windows / Linux / macOS)

Esta versión ofrece una interfaz gráfica multiplataforma con un flujo guiado tipo asistente, sin necesidad de usar la terminal. La primera pantalla permite elegir **Español** o **English**; el idioma seleccionado se aplica a la interfaz, los diálogos y los mensajes del asistente.

## Flujo del asistente

1. **Idioma:** elegí Español o English.
2. **Bienvenida:** presentación del asistente.
3. **Términos:** leé y aceptá las condiciones para habilitar **Continuar**.
4. **Detección:** pulsá **Detectar hardware**. El asistente analiza el equipo y muestra un resumen en la misma pantalla. **Continuar** permanece deshabilitado hasta que la detección termina.
   - En Windows también se puede generar el informe completo del hardware.
   - Desde cualquier sistema se puede cargar un `Report.json` existente.
5. **Compatibilidad:** muestra el rango de versiones soportadas por el hardware («Soporta desde macOS … hasta macOS …»), el resultado real del análisis, con dispositivos compatibles, limitados con parches y no compatibles, una lista desplazable y el bloque de advertencias **¡Alto!** cuando corresponde.
6. **Configuración:** permite ajustar la versión de macOS, muestra el modelo SMBIOS sugerido, indica si se necesitan parches posteriores a la instalación y ofrece descargar la recuperación de macOS.
7. **Mapa USB:** guía la prueba de los puertos físicos uno por uno. En Windows y macOS se puede detectar y generar el mapa personalizado; en Linux se usa la configuración automática o se realiza este paso en Windows/macOS. El mapa se integra en la EFI como `UTBMap.kext` y se registra en `config.plist`.
8. **Generar EFI:** descarga los recursos del gestor de arranque y los kexts necesarios, construye la EFI real y, si se eligió, descarga la recuperación de macOS en `Results/com.apple.recovery.boot`. Los detalles del proceso están ocultos por defecto; hacé clic en **> Ver detalles del proceso** para desplegarlos y ver en tiempo real los archivos que se van copiando y descargando.
9. **Finalizado:** muestra la carpeta generada, permite abrirla o copiarla a un USB, y muestra los agradecimientos a los desarrolladores y proyectos que hacen posible el asistente.

## Cómo usar

### Windows
1. Doble clic en `OpCore-Simplify-GUI.bat`. Si no se encuentra Python 3 con Tkinter, el lanzador descarga e instala automáticamente la versión oficial desde python.org mostrando una ventana con barra de progreso.
2. Elegí el idioma y seguí los pasos del asistente.
3. En **Detección**, pulsá **Detectar hardware** (o generá/cargá un informe `Report.json`).
4. Completá compatibilidad y configuración, y pulsá **Generar EFI**.

### macOS
1. Doble clic en `OpCore-Simplify-GUI.command` (o ejecutá `./OpCore-Simplify-GUI.sh`). Si no se encuentra Python 3 con Tkinter, el lanzador descarga e instala automáticamente la versión oficial desde python.org mostrando una ventana con barra de progreso (macOS pedirá tu contraseña de administrador para instalar).
2. Elegí el idioma y seguí los pasos del asistente.
3. Pulsá **Detectar hardware** o cargá un `Report.json`.
4. Completá los pasos y pulsá **Generar EFI**.

### Linux
1. Ejecutá `./OpCore-Simplify-GUI.sh` (o `python3 OpCore-Simplify-GUI.py`).
2. Elegí el idioma, detectá el hardware o cargá un `Report.json`.
3. Completá los pasos y pulsá **Generar EFI**.

## Requisitos

- Python 3.
- Tkinter (incluido normalmente en Windows/macOS; en Linux puede requerir `python3-tk`).
- En Windows y macOS, si no hay un Python 3 con Tkinter utilizable, el lanzador descarga e instala automáticamente Python 3.14.6 desde python.org; para ello necesita conexión a internet (y permisos de administrador en macOS).
- Conexión a internet para descargar los recursos del gestor de arranque, los kexts y la recuperación de macOS.
- Para detectar puertos USB desde macOS se necesita un Python con PyObjC/IOKit; en Windows se recomienda Windows 10/11 de 64 bits con WMI habilitado. La detección de puertos es más completa en Windows.

## Archivos incluidos

- `OpCore-Simplify-GUI.py` – interfaz gráfica (asistente) multiplataforma.
- `OpCore-Simplify-GUI.bat` – lanzador para Windows.
- `OpCore-Simplify-GUI.command` – lanzador para macOS.
- `OpCore-Simplify-GUI.sh` – lanzador para Linux.
- `OpCore-Simplify.py` – motor real que analiza el hardware y genera la EFI.
- `Scripts/` – módulos y recursos necesarios para el análisis y la generación de la EFI.
- `Scripts/cacert.pem` – certificados raíz incluidos para validar descargas HTTPS aunque el sistema no tenga un almacén de certificados completo.
- `OCK_Files/` – recursos base para construir la EFI.
- `Fonts/` – fuentes SF Pro Text y SF Pro Display (Regular y Bold) copiadas del paquete SF Pro Fonts de Apple instalado en macOS; la interfaz las registra al iniciarse y usa las fuentes nativas del sistema si no están disponibles.
- `README_GUI_ES.md` y `README_GUI_EN.md` – esta documentación.

## Notas importantes

- El asistente **no instala macOS ni formatea unidades**: solo analiza el hardware, genera la EFI y copia archivos a la unidad elegida.
- Al copiar al USB se reemplazan las carpetas `EFI` y `com.apple.recovery.boot` existentes en el destino. Revisá dos veces la unidad seleccionada.
- Para arrancar desde la EFI en la mayoría de los equipos, la partición USB/EFI debe estar en FAT32 (MS-DOS/FAT) con esquema GPT.
- El mapa personalizado de puertos USB se instala como `UTBMap.kext` y reemplaza el mapa predeterminado. No superes los 15 puertos por controlador XHCI.
- La descarga de la recuperación de macOS se guarda en `Results/com.apple.recovery.boot` y requiere conexión a internet.
- La compatibilidad no está garantizada: revisá las advertencias antes de continuar y verificá los archivos generados.
- Los adaptadores de red desconocidos o sin soporte se muestran como **No compatible / sin soporte** y se desactivan; nunca se presenta un rango vacío como si fueran compatibles. Los identificadores de red exportados en otros formatos (minúsculas, prefijos o rutas de dispositivo) se normalizan para conservar el hardware compatible.
- La interfaz dibuja sus propios controles: las casillas seleccionadas son azules con tilde, los menús y barras de progreso son redondeados y las barras de desplazamiento son grises, redondeadas y se ensanchan al pasar el puntero. Las barras de desplazamiento solo aparecen cuando el contenido supera el alto disponible.
- La tipografía de la interfaz usa SF Pro Text y SF Pro Display incluidas en `Fonts/`. El asistente las carga automáticamente al iniciarse (en macOS y Windows de forma privada para el proceso; en Linux las prepara en la carpeta de fuentes del usuario). No hace falta instalarlas a mano; consultá las condiciones de uso de Apple en `Fonts/LICENSE.txt`.

## Créditos y agradecimientos

Gracias a las personas que desarrollan y mantienen OpenCore Simplify, OpenCorePkg (Acidanthera), USBToolBox y OpenCore Legacy Patcher (Dortania), así como a quienes contribuyen con pruebas, documentación y soporte.

Este asistente es independiente y no está afiliado ni respaldado por Apple. Apple y macOS son marcas de Apple Inc.
