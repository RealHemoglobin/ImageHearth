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

- [ ] Manifiesto `models.toml`: validación de pesos de `MV-Adapter` (`t2mv_sdxl`, `i2mv_sdxl`), dependencia compartida de `sdxl_base` y `sdxl_offset_lora`, licencias (`apache-2`, `openrail-pp`), `requires_cuda` y rechazos ante definiciones inválidas.
- [ ] Deduplicación de pesos compartidos en `Manifest` y `selection.plan_set_change`: activar `--3d-texture` con `sdxl` ya en `high` solo descarga los adaptadores de MV-Adapter; activarlo sin `sdxl` incluye `sdxl_base` y `sdxl_offset_lora`; `--no-3d-texture` conserva `sdxl_base` y LoRAs si `sdxl` sigue en `high`; quitar `sdxl` de `high` conserva `sdxl_base` y LoRAs si `texture_3d` sigue activo; quitar ambos borra los pesos registrados.
- [ ] LoRAs con `--only-3d` y perfil `fast`: `--only-3d --3d-texture --loras ...` y `--profile fast --3d-texture --loras ...` se aceptan e instalan las LoRAs; sin `sdxl` ni `--3d-texture`, `--loras` sigue rechazándose con mensaje claro.
- [ ] `setup` interactivo: pregunta de texturizado 3D tras el paso de modelos 3D mostrando el espacio neto real, navegación hacia atrás con `0` conservando respuestas, paso posterior de LoRAs cuando `texture_3d` está activo y cero escrituras en disco antes de confirmar.
- [ ] Filtrado por hardware (`requires_cuda`): comportamiento coherente en `setup`, `setup_status` y `setup_start(texture_3d=True)` según la plataforma detectada.
- [ ] Validación previa de `create_3d` antes de tocar la GPU, descargar LLMs o arrancar ComfyUI:
  - Rechazo cuando `texture=True` o `mesh_path` se usan sin tener instalado el módulo de texturizado 3D (indicando `imagehearth-mcp setup --3d-texture`).
  - Rechazo cuando `mesh_path` no existe, no es un archivo o su extensión no es `.glb`, `.obj` o `.fbx`.
  - Rechazo cuando `mesh_path` se combina con `model` (generador 3D) o `quality_model`, cuando no recibe ni `prompt` ni `image_paths`, o cuando recibe más de una imagen en `image_paths`.
  - Aceptación de `loras` con `texture=True` (incluso si `quality_model` en la etapa 2D previa no es `sdxl`) y con `mesh_path`, y rechazo si alguna LoRA pedida no está instalada.
- [ ] Selección automática de variante MV-Adapter y ejecución por etapas en una única `generation_session`:
  - `mesh_path` + `prompt` (sin `image_paths`) selecciona el workflow `t2mv_sdxl`.
  - `mesh_path` + `image_paths` y Flujo 1 (`texture=True`) seleccionan el workflow `i2mv_sdxl`.
  - En Flujo 1 (`prompt` + `texture=True` y `image_paths` + `texture=True`), los `MemoryProvider` descargan y restauran una sola vez, ComfyUI recibe `POST /free` antes de la etapa de pintura, las etapas reportadas son `(1/2)->(2/2)` o `(1/3)->(2/3)->(3/3)` y la resolución UV se adapta por VRAM (`1024` vs `2048`).
  - El archivo original de `mesh_path` permanece intacto byte a byte tras la ejecución.
- [ ] Cancelación y recuperación: cancelar entre la etapa de geometría y la etapa de pintura no lanza la pintura, limpia la sesión y restaura los LLMs; `recover_engine` limpia una sesión de texturizado interrumpida.
- [ ] `list_workflows`, `setup_status`, `setup_start`, `doctor` (texto y `--json`), `update`, `update --move-to`, `uninstall` y compatibilidad intacta con registros `schema = 1` existentes.

## Validaciones manuales y pruebas reales en GPU

En Linux, ejecutadas por el asistente en la RTX 4090 con `HOME` temporal (`export HOME=$(mktemp -d)`):

- [ ] **Prueba sencilla de descarga, instalación y ejecución limpia:**
  - Ejecutar `imagehearth-mcp setup --only-3d --3d-models triposg --3d-texture --loras pixel-art,3d-render --accept-licenses --non-interactive --managed` verificando descarga SHA-256 de `triposg`, `sdxl_base`, `MV-Adapter` y LoRAs, e instalación de ruedas con `uv` sin `nvcc`.
  - Ejecutar `create_3d(image_paths=[...], model="triposg", texture=True)` y comprobar programáticamente que el `.glb` generado tiene geometría válida, coordenadas UV (`TEXCOORD_0`) y textura base de color no uniforme/no vacía.
- [ ] **Flujo 1 completo con `triposg` y `hi3dgen` (con y sin LoRAs SDXL):**
  - Desde `image_paths` y desde `prompt` concatenado (`Texto → 2D → Geometría → /free → Pintura MV-Adapter`), probar `triposg` y `hi3dgen` con `texture=True` y con una LoRA de SDXL instalada, verificando UVs, texturas horneadas y conservación de `REFERENCE_IMAGE` en `~/Pictures/ImageHearth/`.
- [ ] **Retexturizado sobre modelos ligeros (`sf3d` / `triposr`):**
  - Ejecutar `create_3d(..., model="sf3d", texture=True, loras=[...])` y comprobar que la etapa posterior de MV-Adapter reemplaza la textura con el estilo pedido produciendo un activo PBR/texturizado válido.
- [ ] **Flujo 2 sobre `mesh_path` existente en los 3 formatos (`.glb`, `.obj`, `.fbx`):**
  - Texturizar una malla `.glb` sin textura con solo `prompt` + `loras` (variante `t2mv_sdxl`) y con `image_paths` + `prompt` (variante `i2mv_sdxl`), exportando a `glb`, `obj` (verificando `.obj` + `.mtl` + `.png`) y `fbx` binario 7.4 (verificando textura incrustada), y comprobando por SHA-256 que el archivo `mesh_path` de entrada no se ha modificado.
- [ ] **Adaptación al hardware y mediciones en 8, 16 y 24+ GB (`--reserve-vram`):**
  - Simular tarjeta de **8–12 GB** con `--reserve-vram` en la RTX 4090 y verificar que el flujo encadenado `triposg` + `texture=True` (atlas `1024`) completa sin OOM gracias a la ejecución por etapas con liberación intermedia, midiendo tiempos, pico de VRAM y descarga a RAM en 8, 16 y 24+ GB para volcarlos en `data/models.toml` y en los README.
- [ ] **Sesión única con LLM local cargado y ciclo de deduplicación de `sdxl`:**
  - Con un modelo cargado en Ollama, ejecutar `create_3d(prompt=..., model="triposg", texture=True, loras=[...])` y comprobar en logs que Ollama se descarga una sola vez al inicio y se restaura una sola vez al final.
  - En una instalación con `quality = sdxl` y `--3d-texture`, ejecutar `setup --no-3d-texture --yes` comprobando que `sdxl_base` y las LoRAs se conservan y `create_image(quality="high")` sigue funcionando; reactivar `--3d-texture` comprobando que no vuelve a descargar `sdxl_base`; finalizar con `doctor --json` (`"ok": true`) y `uninstall --remove-models --yes`.

En Windows 11 con NVIDIA, por el usuario / mantenedor:

- [ ] **Usuario (Windows):** ejecutar `scripts\check.ps1` y `scripts\contract.ps1`, instalar con `imagehearth-mcp setup` activando un modelo de geometría (`triposg` o `hi3dgen`) y el texturizado 3D (comprobando instalación limpia sin `nvcc`), generar un modelo texturizado con `create_3d(..., texture=True)` y otro con `create_3d(mesh_path=...)` y verificar `uninstall`.

## Lista para fusionar

- [ ] `scripts/check.sh` en verde en Linux.
- [ ] `scripts/contract.sh` en verde cubriendo todos los workflows 2D, 3D y de texturizado 3D (`t2mv`, `i2mv` y LoRAs).
- [ ] Pruebas reales completadas en Linux (RTX 4090) para `triposg` y `hi3dgen` texturizados (con y sin LoRAs), retexturizado de `sf3d`/`triposr`, `mesh_path` en `glb`/`obj`/`fbx` (`t2mv` e `i2mv`), deduplicación de pesos `sdxl` y sesión única con Ollama.
- [ ] Mediciones reales en 8, 16 y 24+ GB registradas en `data/models.toml` y documentadas en `README.md` y `README.es.md`.
- [ ] `README.md`, `README.es.md`, `llms-install.md`, `docs/troubleshooting.md`, `THIRD_PARTY_NOTICES.md`, `specs/tech-stack.md`, skill `imagehearth` e instrucciones MCP actualizados.
- [ ] **Usuario (Windows):** validación en Windows 11 con NVIDIA completada (o anotada explícitamente en la evidencia si queda diferida).
- [ ] `specs/roadmap.md` con las tareas de la fase 18 actualizadas al implementar.
- [ ] Cambios revisados por el usuario, que realiza el commit.

## Evidencia

| Comprobación | Resultado | Fecha |
|---|---|---|
| Spike técnico (pesos MV-Adapter `t2mv`/`i2mv`, UV + horneado, ruedas `cp313` Linux/Windows sin `nvcc`, `requires_cuda`) | Pendiente | — |
| `scripts/check.sh` | Pendiente | — |
| `scripts/contract.sh` | Pendiente | — |
| Prueba real limpia (`--only-3d --3d-models triposg --3d-texture --loras ...`) | Pendiente | — |
| Flujo 1 encadenado: `triposg` y `hi3dgen` + `texture=True` (con y sin LoRAs SDXL) | Pendiente | — |
| Retexturizado opcional sobre `sf3d` / `triposr` (`texture=True`) | Pendiente | — |
| Flujo 2 sobre `mesh_path` existente (`t2mv` e `i2mv`, formatos `glb`, `obj`, `fbx`, original intacto) | Pendiente | — |
| Deduplicación `sdxl_base` + LoRAs (`--3d-texture` / `--no-3d-texture`) y sesión única con Ollama | Pendiente | — |
| Mediciones 8 / 16 / 24+ GB (`--reserve-vram`, funcionamiento verificado en 8–12 GB) | Pendiente | — |
| Windows 11 con NVIDIA (usuario) | Pendiente | — |
