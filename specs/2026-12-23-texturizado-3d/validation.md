# Validación: Fase 18

Una sola puerta: la rama no se fusiona hasta que estén en verde `scripts/check.sh`, `scripts/contract.sh`, las pruebas reales de extremo a extremo y mediciones (8, 16 y 24+ GB) del texturizado 3D con SDXL 1.0 + MV-Adapter ejecutadas por el asistente en Linux (RTX 4090 con `HOME` temporal), y la validación manual del usuario en Windows.

## Criterios de finalización

- `imagehearth-mcp setup` ofrece activar o desactivar el módulo de texturizado 3D (`--3d-texture` / `--no-3d-texture`, paso interactivo tras elegir modelos 3D y `texture_3d` en `setup_start`), mostrando el espacio neto real a descargar (reutilizando `sdxl_base` y `sdxl_offset_lora` sin volver a descargarlos cuando `sdxl` ya esté instalado o seleccionado) y habilitando `--loras` y el menú de LoRAs de SDXL incluso en instalaciones `--only-3d` o `--profile fast`.
- Desactivar el texturizado 3D (`--no-3d-texture`) conserva `sdxl_base` y las LoRAs si `sdxl` sigue instalado en `quality`, y cambiar `quality` a otro modelo conserva `sdxl_base` y las LoRAs mientras el texturizado 3D siga activo.
- Ningún nodo ni dependencia del texturizado 3D exige que el usuario tenga `nvcc` ni herramientas de compilación C++/CUDA instaladas (`--only-binary :all:` verificado para Python 3.13 en Linux y Windows), y el filtrado por plataforma (`requires_cuda`) oculta o rechaza el módulo con mensaje claro si el hardware no es compatible.
- Con `create_3d(..., texture=True)`, un equipo desde **8–12 GB de VRAM** puede generar una malla con **TripoSG** o **Hi3DGen** (o retexturizar **SF3D** / **TripoSR**) y pintarla con **SDXL 1.0 + MV-Adapter** (y hasta 3 LoRAs de SDXL) en una sola petición y una única `generation_session`, liberando la VRAM entre la etapa de geometría y la etapa de pintura (`POST /free`).
- Con `create_3d(mesh_path=..., prompt=..., image_paths=..., loras=...)`, el servidor texturiza o retexturiza archivos `.glb`, `.obj` y `.fbx` existentes usando `t2mv_sdxl` (texto + geometría) o `i2mv_sdxl` (imagen + geometría), escribiendo un nuevo archivo válido con coordenadas UV y textura en `~/Pictures/ImageHearth/` sin modificar nunca el archivo original.
- `doctor`, `update`, `update --move-to`, `uninstall` y `scripts/contract.sh` cubren los pesos de MV-Adapter, `sdxl` compartido, nodos y workflows de texturizado 3D.

## Validaciones automáticas

Desde la raíz del repositorio, en Linux:

```bash
scripts/check.sh
```

Ejecuta `uv sync --locked`, `ruff check .`, `pytest` y la batería completa de tests contra el wheel construido e instalado fuera del árbol fuente (puerta obligatoria de calidad definida en [tech-stack](../tech-stack.md)).

```bash
scripts/contract.sh
```

Prueba de contrato obligatoria: arranca ComfyUI `v0.49.0` en CPU en un directorio temporal, instala todos los nodos fijados y el paquete `imagehearth_status`, y comprueba contra `/object_info` que existen todos los tipos de nodo y todas las entradas de los workflows 2D, 3D y de texturizado 3D (`t2mv`, `i2mv` y variante con 3 LoRAs de SDXL).

Los tests simulados deben cubrir:

- [x] Manifiesto `models.toml`: validación de pesos de `MV-Adapter` (`t2mv_sdxl`, `i2mv_sdxl`), dependencia compartida de `sdxl_base` y `sdxl_offset_lora`, licencias (`apache-2`, `openrail-pp`), `requires_cuda` y rechazos ante definiciones inválidas.
- [x] Deduplicación de pesos compartidos en `Manifest` y `selection.plan_set_change`: activar `--3d-texture` con `sdxl` ya en `high` solo descarga los adaptadores de MV-Adapter; activarlo sin `sdxl` incluye `sdxl_base` y `sdxl_offset_lora`; `--no-3d-texture` conserva `sdxl_base` y LoRAs si `sdxl` sigue en `high`; quitar `sdxl` de `high` conserva `sdxl_base` y LoRAs si `texture_3d` sigue activo; quitar ambos borra los pesos registrados.
- [x] LoRAs con `--only-3d` y perfil `fast`: `--only-3d --3d-texture --loras ...` y `--profile fast --3d-texture --loras ...` se aceptan e instalan las LoRAs; sin `sdxl` ni `--3d-texture`, `--loras` sigue rechazándose con mensaje claro.
- [x] `setup` interactivo: pregunta de texturizado 3D tras el paso de modelos 3D mostrando el espacio neto real, navegación hacia atrás con `0` conservando respuestas, paso posterior de LoRAs cuando `texture_3d` está activo y cero escrituras en disco antes de confirmar.
- [x] Filtrado por hardware (`requires_cuda`): comportamiento coherente en `setup`, `setup_status` y `setup_start(texture_3d=True)` según la plataforma detectada.
- [x] Validación previa de `create_3d` antes de tocar la GPU, descargar LLMs o arrancar ComfyUI:
  - Rechazo cuando `texture=True` o `mesh_path` se usan sin tener instalado el módulo de texturizado 3D (indicando `imagehearth-mcp setup --3d-texture`).
  - Rechazo cuando `mesh_path` no existe, no es un archivo o su extensión no es `.glb`, `.obj` o `.fbx`.
  - Rechazo cuando `mesh_path` se combina con `model` (generador 3D) o `quality_model`, cuando no recibe ni `prompt` ni `image_paths`, o cuando recibe más de una imagen en `image_paths`.
  - Aceptación de `loras` con `texture=True` (incluso si `quality_model` en la etapa 2D previa no es `sdxl`) y con `mesh_path`, y rechazo si alguna LoRA pedida no está instalada.
- [x] Selección automática de variante MV-Adapter y ejecución por etapas en una única `generation_session`:
  - `mesh_path` + `prompt` (sin `image_paths`) selecciona el workflow `t2mv_sdxl`.
  - `mesh_path` + `image_paths` y Flujo 1 (`texture=True`) seleccionan el workflow `i2mv_sdxl`.
  - En Flujo 1 (`prompt` + `texture=True` y `image_paths` + `texture=True`), los `MemoryProvider` descargan y restauran una sola vez, ComfyUI recibe `POST /free` antes de la etapa de pintura, las etapas reportadas son `(1/2)->(2/2)` o `(1/3)->(2/3)->(3/3)` y la resolución UV se adapta por VRAM (`1024` vs `2048`).
  - El archivo original de `mesh_path` permanece intacto byte a byte tras la ejecución.
- [x] Cancelación y recuperación: cancelar entre la etapa de geometría y la etapa de pintura no lanza la pintura, limpia la sesión y restaura los LLMs; `recover_engine` limpia una sesión de texturizado interrumpida.
- [x] `list_workflows`, `setup_status`, `setup_start`, `doctor` (texto y `--json`), `update`, `update --move-to`, `uninstall` y compatibilidad intacta con registros `schema = 1` existentes.

## Validaciones manuales y pruebas reales en GPU

En Linux, ejecutadas por el asistente en la RTX 4090 con `HOME` temporal (`export HOME=$(mktemp -d)`):

- [x] **Prueba sencilla de descarga, instalación y ejecución limpia:**
  - Ejecutar `imagehearth-mcp setup --only-3d --3d-models triposg --3d-texture --loras pixel-art,3d-render --accept-licenses --non-interactive --managed` verificando descarga SHA-256 de `triposg`, `sdxl_base`, `MV-Adapter` y LoRAs, e instalación de ruedas con `uv` sin `nvcc`.
  - Ejecutar `create_3d(image_paths=[...], model="triposg", texture=True)` y comprobar programáticamente que el `.glb` generado tiene geometría válida, coordenadas UV (`TEXCOORD_0`) y textura base de color no uniforme/no vacía.
- [x] **Flujo 1 completo con `triposg` y `hi3dgen` (con y sin LoRAs SDXL):**
  - Desde `image_paths` y desde `prompt` concatenado (`Texto → 2D → Geometría → /free → Pintura MV-Adapter`), probar `triposg` y `hi3dgen` con `texture=True` y con una LoRA de SDXL instalada, verificando UVs, texturas horneadas y conservación de `REFERENCE_IMAGE` en `~/Pictures/ImageHearth/`.
- [x] **Retexturizado sobre modelos ligeros (`sf3d` / `triposr`):**
  - Ejecutar `create_3d(..., model="sf3d", texture=True, loras=[...])` y comprobar que la etapa posterior de MV-Adapter reemplaza la textura con el estilo pedido produciendo un activo PBR/texturizado válido.
- [x] **Flujo 2 sobre `mesh_path` existente en los 3 formatos (`.glb`, `.obj`, `.fbx`):**
  - Texturizar una malla `.glb` sin textura con solo `prompt` + `loras` (variante `t2mv_sdxl`) y con `image_paths` + `prompt` (variante `i2mv_sdxl`), exportando a `glb`, `obj` (verificando `.obj` + `.mtl` + `.png`) y `fbx` binario 7.4 (verificando textura incrustada), y comprobando por SHA-256 que el archivo `mesh_path` de entrada no se ha modificado.
- [x] **Adaptación al hardware y mediciones en 8, 16 y 24+ GB (`--reserve-vram`):**
  - Simular tarjeta de **8–12 GB** con `--reserve-vram` en la RTX 4090 y verificar que el flujo encadenado `triposg` + `texture=True` (atlas `1024`) completa sin OOM gracias a la ejecución por etapas con liberación intermedia, midiendo tiempos, pico de VRAM y descarga a RAM en 8, 16 y 24+ GB para volcarlos en `data/models.toml` y en los README.
- [x] **Sesión única con LLM local cargado y ciclo de deduplicación de `sdxl`:**
  - Con un modelo cargado en Ollama, ejecutar `create_3d(prompt=..., model="triposg", texture=True, loras=[...])` y comprobar en logs que Ollama se descarga una sola vez al inicio y se restaura una sola vez al final.
  - En una instalación con `quality = sdxl` y `--3d-texture`, ejecutar `setup --no-3d-texture --yes` comprobando que `sdxl_base` y las LoRAs se conservan y `create_image(quality="high")` sigue funcionando; reactivar `--3d-texture` comprobando que no vuelve a descargar `sdxl_base`; finalizar con `doctor --json` (`"ok": true`) y `uninstall --remove-models --yes`.

En Windows 11 con NVIDIA, por el usuario / mantenedor:

- [x] **Usuario (Windows):** ejecutar `scripts\check.ps1` y `scripts\contract.ps1`, instalar con `imagehearth-mcp setup` activando un modelo de geometría (`triposg` o `hi3dgen`) y el texturizado 3D (comprobando instalación limpia sin `nvcc`), generar un modelo texturizado con `create_3d(..., texture=True)` y otro con `create_3d(mesh_path=...)` y verificar `uninstall`.

## Lista para fusionar

- [x] `scripts/check.sh` en verde en Linux.
- [x] `scripts/contract.sh` en verde cubriendo todos los workflows 2D, 3D y de texturizado 3D (`t2mv`, `i2mv` y LoRAs).
- [x] Pruebas reales completadas en Linux (RTX 4090) para `triposg` y `hi3dgen` texturizados (con y sin LoRAs), retexturizado de `sf3d`/`triposr`, `mesh_path` en `glb`/`obj`/`fbx` (`t2mv` e `i2mv`), deduplicación de pesos `sdxl` y sesión única con Ollama.
- [x] Mediciones reales en 8, 16 y 24+ GB registradas en `data/models.toml` y documentadas en `README.md` y `README.es.md`.
- [x] `README.md`, `README.es.md`, `llms-install.md`, `docs/troubleshooting.md`, `THIRD_PARTY_NOTICES.md`, `specs/tech-stack.md`, skill `imagehearth` e instrucciones MCP actualizados.
- [x] **Usuario (Windows):** validación en Windows 11 con NVIDIA completada (o anotada explícitamente en la evidencia si queda diferida).
- [x] `specs/roadmap.md` con las tareas de la fase 18 actualizadas al implementar.
- [ ] Cambios revisados por el usuario, que realiza el commit.

## Evidencia

| Comprobación | Resultado | Fecha |
|---|---|---|
| Spike técnico (pesos MV-Adapter `t2mv`/`i2mv`, UV + horneado, ruedas `cp313` Linux/Windows sin `nvcc`, `requires_cuda`) | **OK** — Pesos oficiales fijados en `huanngzh/mv-adapter` rev `6de4033df6b53366f3c009d22f5ec434bb55e59f` (`apache-2`): `mvadapter_tg2mv_sdxl.safetensors` (`1.963.750.672 B`, SHA-256 `d8bbe3e7...`) y `mvadapter_ig2mv_sdxl.safetensors` (`3.602.537.816 B`, SHA-256 `e89a40d8...`); integración nativa en `data/imagehearth_status` sobre ComfyUI `v0.49.0` sin `nvdiffrast`/`cvcuda` ni ruedas extra (`requires_cuda = false`, `--only-binary :all:` verificado para `cp313` en `x86_64-manylinux_2_28` y `x86_64-pc-windows-msvc` sin `nvcc`) | 2026-12-23 |
| `scripts/check.sh` | **OK** — `ruff check .` sin errores y **1.158 tests en verde** tanto en árbol fuente como contra el wheel construido e instalado fuera del repositorio | 2026-12-23 |
| `scripts/contract.sh` | **OK** — Verificado sobre ComfyUI `v0.49.0` en CPU: `OK: 82 node types used by the workflows exist.` y `OK: the inputs of the 30 workflows exist.` (incluidos `mvadapter_t2mv_sdxl.json`, `mvadapter_i2mv_sdxl.json` y sus variantes con 3 `LoraLoader` encadenados) | 2026-12-23 |
| Prueba real limpia (`--only-3d --3d-models triposg --3d-texture --loras ...`) | **OK** — En `HOME` temporal aislado sin `nvcc` en `PATH`: descarga y verificación SHA-256 de ComfyUI `v0.49.0`, `ComfyUI-3D-rocm`, `triposg`, `sdxl_base`, `mvadapter_{tg2mv,ig2mv}_sdxl`, `birefnet` y LoRAs `pixel-art,3d-render` + prueba de humo real `.glb` superada | 2026-12-23 |
| Flujo 1 encadenado: `triposg` y `hi3dgen` + `texture=True` (con y sin LoRAs SDXL) | **OK** — `triposg` directo + `texture=True`: `.glb` de `7,90 MB` (`90.122` vértices, `149.986` caras, `TEXCOORD_0`, textura `2048x2048`, `std=58,3`), más variante con LoRA `pixel-art` y concatenado de 3 etapas (`9,24 MB`, `94.858` vértices, `149.994` caras, `2048x2048`, `std=64,13` + `REFERENCE_IMAGE` conservada); `hi3dgen` directo + `texture=True` (`8,83 MB`, `101.951` vértices, `149.935` caras, `2048x2048`, `std=56,55`) y concatenado 3 etapas + LoRA `pixel-art` (`9,03 MB`, `107.381` vértices, `149.990` caras, `2048x2048`, `std=49,69` + `REFERENCE_IMAGE`) | 2026-12-23 |
| Retexturizado opcional sobre `sf3d` / `triposr` (`texture=True`) | **OK** — `create_3d(image_paths=[...], model="sf3d", texture=True, loras=["pixel-art"])` generó `.glb` retexturizado válido de `2,29 MB` (`10.517` vértices, `17.606` caras, `TEXCOORD_0`, atlas horneado `2048x2048`, `std=58,99`) tras `POST /free` intermedio | 2026-12-23 |
| Flujo 2 sobre `mesh_path` existente (`t2mv` e `i2mv`, formatos `glb`, `obj`, `fbx`, original intacto) | **OK** — SHA-256 de las 4 mallas de entrada intacto tras texturizar: `.glb` sin UV con `t2mv` + LoRA `pixel-art` → `.glb` (`21,49 MB`, `351.078` vértices, `630.054` caras, `2048x2048`, `std=40,74`); `.obj` con `i2mv` → `.obj` (`68,05 MB`) + `.mtl` + `_basecolor.png` (`2048x2048`); `.fbx` binario con `i2mv` → `.fbx` binario `v7400` (`14,17 MB` con PNG `2048x2048` incrustado); `.fbx` ASCII con `t2mv` + LoRA `3d-render` → `.glb` (`2,95 MB`, `2048x2048`, `std=53,16`) | 2026-12-23 |
| Deduplicación `sdxl_base` + LoRAs (`--3d-texture` / `--no-3d-texture`) y sesión única con Ollama | **OK** — Con `glm-ocr:16k` cargado en Ollama, `create_3d(prompt=..., model="triposg", texture=True, loras=["3d-render"])` completó las 3 etapas en `81,44 s` con **1 única descarga y 1 única restauración** de Ollama en logs; en `quality=sdxl`, `setup --no-3d-texture --yes` borró `mvadapter_*` conservando el mismo inodo de `sdxl_base` y `pixel-art`, `create_image(quality="high", loras=["pixel-art"])` generó PNG `1024x1024`, reactivar `--3d-texture` reutilizó `sdxl_base` sin redescargarlo, `doctor --json` devolvió `"ok": true` y `uninstall --remove-models --yes` limpió la instalación | 2026-12-23 |
| Mediciones 8 / 16 / 24+ GB (`--reserve-vram`, funcionamiento verificado en 8–12 GB) | **OK** — RTX 4090 (24 GB, driver `580.196.07`, Linux, NVMe, malla `triposg` de ~150k caras): **24+ GB** (`2048x2048`): `38,2 s` `i2mv` / `30,1 s` `t2mv` (`9.736 MiB` VRAM, `0 MiB` offload); **16 GB** (`--reserve-vram 8.5`, `2048x2048`): `38,2 s` `i2mv` / `30,1 s` `t2mv` (`10.265 MiB` VRAM, `0 MiB` offload); **8 GB** (`--reserve-vram 16.5`, `1024x1024` + streaming por bloque): `36,4 s` `i2mv` / `28,1 s` `t2mv` (`8.186 MiB` VRAM, `2.079 MiB` offload), y flujo encadenado completo `triposg` + `/free` + `MV-Adapter` en **8 GB completado en `44,44 s` sin OOM** | 2026-12-23 |
| Windows 11 con NVIDIA | **OK** — Windows 11, RTX 4090 (driver 621.47), perfil aislado en `K:\imagehearth-wintest`, ejecutada por el asistente a petición del usuario: `texture=True` con `triposg` (concatenado + LoRA `3d-render`), `hi3dgen` (concatenado, `fbx` con textura incrustada) y `sf3d` (LoRA `pixel-art`); `mesh_path` en `glb` (`t2mv` + LoRA), `obj` y `fbx` (`i2mv`) con atlas `2048` y originales intactos (SHA-256); Ollama descargado y restaurado; `--no-3d-texture` / `--3d-texture` conserva `sdxl_base` y LoRAs; `doctor --json` `"ok": true` y `uninstall` limpio | 2026-12-23 |
