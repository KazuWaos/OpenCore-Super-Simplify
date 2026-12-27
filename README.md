<div align="center">
  <h1>OpCore Simplify</h1>
  <p><strong>De un informe de hardware a una EFI de OpenCore, con un flujo guiado.</strong></p>
  <p>Una herramienta para simplificar la preparación de Hackintosh sin ocultar los pasos importantes ni prometer compatibilidad universal.</p>
</div>

> [!IMPORTANT]
> OpCore Simplify **no instala macOS**, no reemplaza una guía de instalación y no puede garantizar que un equipo arranque. Genera una EFI de OpenCore a partir del hardware y la configuración elegidos. Revisa el resultado y conserva una copia de seguridad antes de usarlo.

## El problema: hacer un Hackintosh es complejo

Preparar macOS para hardware que Apple no distribuye como Mac implica mucho más que copiar unos archivos a un USB. Cada equipo combina componentes y firmware distintos, y una EFI válida para una máquina puede impedir el arranque de otra.

Entre otras cosas, normalmente hay que:

- identificar con precisión CPU, gráficos, audio, red, almacenamiento y controladores;
- comprobar qué versiones de macOS pueden funcionar con esos componentes;
- preparar ACPI, elegir kexts y ordenar sus dependencias;
- escoger un SMBIOS y ajustar `config.plist`, NVRAM y parámetros de arranque;
- mapear los puertos USB físicos y revisar la configuración resultante;
- investigar errores de arranque y cambios entre versiones de macOS.

La documentación de OpenCore es extensa por una buena razón: los detalles importan. Una selección incorrecta de kexts o un mapa USB incompleto puede traducirse en fallos difíciles de diagnosticar.

## La solución: un asistente que automatiza el trabajo repetitivo

OpCore Simplify guía el proceso en etapas. A partir de la detección del equipo o de un `Report.json`, analiza la compatibilidad, prepara una configuración inicial y construye una carpeta EFI de OpenCore para que puedas revisarla y probarla.

El objetivo es reducir la configuración manual y los errores comunes, no convertir una instalación compleja en un proceso infalible.

### Funciones principales

- **Detección o importación de hardware:** detecta el equipo cuando la plataforma lo permite o carga un informe `Report.json` existente.
- **Resumen de compatibilidad:** muestra el soporte detectado por componente y advierte sobre limitaciones relevantes.
- **Configuración guiada:** permite elegir la versión de macOS y prepara los ajustes iniciales, incluyendo SMBIOS, ACPI y kexts según el hardware.
- **Mapa USB personalizado:** permite observar puertos físicos, seleccionar cuáles incluir y generar un mapa integrado en la EFI.
- **Generación de EFI:** reúne los archivos necesarios y genera una carpeta `EFI` de OpenCore. La descarga de recursos requiere conexión a Internet cuando no están disponibles localmente.
- **Recuperación de macOS (opcional):** puede descargar los archivos de recuperación para acompañar a la EFI.
- **Copia al USB:** facilita copiar los archivos generados a una unidad elegida. La aplicación avisa que los directorios existentes pueden ser reemplazados.
- **Interfaz gráfica:** el flujo se presenta como un asistente, sin tener que construir manualmente toda la configuración desde la terminal.

## Cómo usarlo

1. **Prepara un informe de hardware.** En Windows puedes usar la detección disponible en la distribución. También puedes crear o conseguir un `Report.json` con [Hardware Sniffer](https://github.com/lzhoang2801/Hardware-Sniffer).
2. **Abre OpCore Simplify** y detecta el equipo o carga el informe.
3. **Revisa compatibilidad y advertencias.** No continúes suponiendo que un componente marcado como limitado o no compatible funcionará sin ajustes adicionales.
4. **Elige la versión de macOS** y revisa la configuración sugerida.
5. **Completa el mapeo USB** cuando esté disponible y selecciona los puertos que realmente quieres incluir.
6. **Genera la EFI.** El resultado se guarda en la ubicación indicada al finalizar.
7. **Revisa y prueba la EFI** siguiendo la guía de OpenCore antes de intentar instalar macOS.

Para instalar macOS y solucionar problemas, consulta la [OpenCore Install Guide de Dortania](https://dortania.github.io/OpenCore-Install-Guide/). Este asistente complementa esa documentación; no la sustituye.

## Distribuciones

El paquete de distribución incluye estas carpetas:

| Carpeta | Contenido |
| --- | --- |
| `Windows/` | Aplicación empaquetada para Windows x64. |
| `Universal/` | Versión multiplataforma basada en Python/Tkinter y sus recursos. |
| `macOS/` | DMG con interfaz nativa SwiftUI/AppKit para Intel (x86_64). |

La versión nativa de macOS se dirige actualmente a Intel. La paridad completa con Windows y las pruebas en hardware real todavía deben validarse; no se presenta como una versión final certificada.

## Requisitos y conexión

- La aplicación empaquetada para Windows incluye su entorno de ejecución.
- La versión Universal requiere Python 3 y Tkinter; en Linux quizá debas instalar el paquete `python3-tk` de tu distribución.
- La aplicación macOS incluida es x86_64 y se distribuye en un DMG.
- Se necesita conexión a Internet para descargar OpenCore, kexts o recuperación de macOS cuando esos archivos no estén disponibles en caché.
- Para el mapeo USB, la disponibilidad de detección depende del sistema, sus permisos y el controlador. Comprueba siempre el resultado.

## Seguridad y límites

- **No formatea discos ni instala macOS.** La aplicación genera archivos y, si eliges copiar, escribe en el destino seleccionado.
- Al copiar la EFI, comprueba cuidadosamente la unidad. Los directorios `EFI` y `com.apple.recovery.boot` existentes pueden ser sustituidos.
- Una EFI no es universal: usa únicamente la que se generó para el hardware correspondiente.
- Haz copia de seguridad de tus datos y de cualquier EFI que ya funcione.
- Una recomendación de compatibilidad no garantiza estabilidad, aceleración gráfica, Wi-Fi, servicios de Apple ni que la instalación termine correctamente.
- El uso de macOS está sujeto a las licencias y condiciones de Apple. Hackintosh se refiere a instalar macOS en hardware no Apple y puede no estar permitido por esas condiciones; infórmate y asume la responsabilidad de tu uso.
- OpenCore, kexts y herramientas de terceros conservan sus propias licencias y avisos.

## Créditos

Este proyecto se basa en el trabajo de [OpCore Simplify](https://github.com/lzhoang2801/OpCore-Simplify) y en proyectos de la comunidad, entre ellos:

- [OpenCorePkg](https://github.com/acidanthera/OpenCorePkg) — Acidanthera.
- [USBToolBox](https://github.com/USBToolBox) — herramientas de mapeo USB.
- [OpenCore Legacy Patcher](https://github.com/dortania/OpenCore-Legacy-Patcher) — Dortania.
- [SSDTTime](https://github.com/corpnewt/SSDTTime) — corpnewt.
- [Hardware Sniffer](https://github.com/lzhoang2801/Hardware-Sniffer) — generación de informes de hardware.

OpCore Simplify es un proyecto independiente y no está afiliado, respaldado ni certificado por Apple.

## Licencia

Consulta [`LICENSE`](LICENSE) y los avisos incluidos con las dependencias y recursos de terceros. Cada componente conserva sus condiciones de uso correspondientes.
