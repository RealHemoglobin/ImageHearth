# Validación: Fase 17

Una sola puerta: la rama no se fusiona hasta que estén en verde `scripts/check.sh`, `scripts/contract.sh`, las pruebas reales de extremo a extremo y mediciones (8, 16 y 24+ GB) de **los seis modelos 3D** ejecutadas por el asistente en Linux (RTX 4090 con `HOME` temporal), y la validación manual del usuario en Windows.

## Criterios de finalización

- `imagehearth-mcp setup` añade en modo interactivo un paso opcional `3d` al final (permitiendo instalar uno o varios modelos 3D o ninguno) y admite `--only-3d` y `--3d-models` para instalar modelos 3D solos o junto a modelos 2D.
- El catálogo `3d` filtra según el hardware detectado: los modelos que exigen CUDA se ofrecen cuando hay GPU NVIDIA/CUDA disponible y **no se ofrecen** en sistemas sin CUDA (AMD, Intel, solo CPU o macOS), rechazando peticiones explícitas por CLI en hardware incompatible con un mensaje claro.
- **Pixal3D** muestra de forma visible su restricción a **uso no comercial / investigación** en `setup`, `setup_status`, `list_workflows`, `doctor` y los README; **SF3D** informa de la *Stability AI Community License* (y de `HF_TOKEN` si aplica).
- Ningún nodo ni dependencia 3D exige que el usuario tenga `nvcc` instalado para compilar extensiones CUDA durante `setup`.
- Cada uno de los seis modelos (`trellis-2`, `pixal3d`, `sf3d`, `triposg`, `triposr`, `hi3dgen`) supera una prueba real completa de descarga con verificación SHA-256, instalación limpia en ComfyUI y generación de archivos 3D válidos.
- `create_3d` genera archivos válidos en los tres formatos (`glb`, `obj`, `fbx`) tanto desde una imagen (o lista multivista en los modelos compatibles, funcionando incluso en una instalación `--only-3d` sin modelos 2D) como desde un prompt de texto encadenando `quality` → liberación intermedia de VRAM → modelo 3D en una sola `generation_session` (descargando y restaurando modelos de lenguaje locales una sola vez, y permitiendo `loras` cuando `quality` usa `sdxl`).
- Todos los archivos generados (`.glb`, `.obj`, `.fbx` y la imagen `.png` intermedia del flujo concatenado) se guardan en la carpeta de salida actual (`~/Pictures/ImageHearth/` por defecto).
- `doctor`, `update`, `update --move-to`, `uninstall` y `scripts/contract.sh` cubren los seis modelos 3D, sus nodos personalizados, licencias y pesos compartidos (BiRefNet, DINOv3, MoGe, VAEs) sin tocar archivos ajenos ni borrar componentes en uso.

## Validaciones automáticas

Desde la raíz del repositorio, en Linux:

```bash
scripts/check.sh
```

Ejecuta `uv sync --locked`, `ruff check .`, `pytest` y la batería completa de tests contra el wheel instalado fuera del árbol fuente (puerta obligatoria de [tech-stack](../tech-stack.md)).

```bash
scripts/contract.sh
```

Prueba de contrato obligatoria: arranca ComfyUI en CPU en un directorio temporal, instala todos los nodos fijados en `[nodes.*]` y verifica contra `/object_info` que existen todos los tipos de nodo y todas las entradas de los workflows 2D y 3D.

Los tests simulados deben cubrir:

- [x] Catálogo `3d` válido y rechazos en `manifest.py`: capacidad `"3d"`, `output_type`, `max_references`, `formats`, `requires_cuda`, pesos/nodos/workflows inexistentes y licencias declaradas.
- [x] Filtrado por plataforma/CUDA: con `Detection` NVIDIA (`cu130`/`cu126`) se ofrecen los modelos CUDA; con AMD (`rocm*`), Intel (`xpu`), `metal` (macOS) o `cpu` los modelos con `requires_cuda = true` no aparecen en `setup` ni como disponibles en `setup_status`, y pedirlos con `--3d-models` o `setup_start` falla antes de descargar.
- [x] Deduplicación de componentes compartidos en `Manifest.resolve` y `selection.plan_set_change`: BiRefNet entre todos los modelos 3D y DINOv3/MoGe/VAEs entre `trellis-2` y `pixal3d` se descargan una sola vez y solo se borran cuando ningún modelo instalado los usa.
- [x] `setup` interactivo sin parámetros: mantiene los pasos `fast`, `quality` y `edit` y ofrece al final el paso `3d` sin preselección forzosa (dejarlo vacío instala solo 2D; marcar varios pide precisión cuando aplica y predeterminado; `0` vuelve atrás conservando elecciones; nada escrito en disco antes de confirmar).
- [x] `setup --only-3d` (interactivo y no interactivo con `--3d-models`): instala únicamente ComfyUI y los modelos `3d` indicados sin descargar modelos 2D, y sobre una instalación 2D existente conserva los modelos 2D intactos.
- [x] `--3d-models none` quita los modelos `3d` registrados (con confirmación o `--yes`) sin tocar los modelos 2D.
- [x] Avisos de licencia: `pixal3d` marca `commercial_use = False` e incluye aviso explícito no comercial en el consentimiento de `setup`, en `setup_status`, en `list_workflows` y en `doctor`; en no interactivo exige `--accept-licenses`.
- [x] Validación previa de `create_3d` (antes de tocar la GPU, descargar LLMs o arrancar ComfyUI): rechazo si faltan tanto `prompt` como `image_paths`; ruta de imagen inexistente o ilegible; `format` distinto de `glb`/`obj`/`fbx`; múltiples rutas en `image_paths` cuando el modelo elegido solo admite una vista (indicando qué modelos admiten multivista); falta de modelos `3d` instalados (con comando `setup --only-3d --3d-models ...`); falta de modelos `quality` instalados al pedir texto a 3D sin `image_paths`; y `loras` cuando el modelo `quality` resuelto no es `sdxl`.
- [x] Detección de canal alfa: imagen RGBA con transparencia real salta o puentea el recorte de BiRefNet; imagen RGB u opaca pasa por BiRefNet.
- [x] Flujo concatenado `Texto → 2D → 3D`: ejecuta ambas etapas dentro de un único `generation_session` (los proveedores `MemoryProvider` descargan y restauran una sola vez), aplica las directrices de encuadre volumétrico 3D al prompt 2D (y LoRAs si es `sdxl`), invoca la liberación intermedia de VRAM en ComfyUI (`/free`), ejecuta la etapa 3D y devuelve la ruta 3D en la primera línea y `REFERENCE_IMAGE: /ruta.png` en la segunda.
- [x] Trabajos largos, cancelación y recuperación: `create_3d` devuelve `RUNNING:` tras superar el umbral de espera con etapas `Generating reference image (1/2)` y `Generating 3D model (2/2)`; cancelar tras la etapa 1 no lanza la etapa 2, limpia ComfyUI y restaura los LLMs; `recover_engine` recupera una sesión 3D interrumpida.
- [x] `doctor` (texto y `--json`), `update`, `update --move-to`, `uninstall` y `smoke.py` (en instalación mixta y en instalación `--only-3d`).
- [x] Compatibilidad hacia atrás: instalaciones `schema = 1` de la v1.0 cargan sin descargas ni borrados, y `create_image` conserva exactamente su firma y comportamiento actuales. Ningún test toca el `HOME` real ni descarga nada.

## Validaciones manuales y pruebas reales en GPU

En Linux, ejecutadas por el asistente en la RTX 4090 con `HOME` temporal (`export HOME=$(mktemp -d)`):

- [x] **Prueba sencilla de extremo a extremo por cada uno de los 6 modelos** (`triposr`, `sf3d`, `triposg`, `hi3dgen`, `trellis-2`, `pixal3d`):
  - Instalación limpia con `imagehearth-mcp setup --only-3d --3d-models <modelo> --accept-licenses --non-interactive --managed` verificando descarga SHA-256 e instalación de nodos/ruedas con `uv` sin `nvcc`.
  - Ejecución real generando un archivo 3D válido en `~/Pictures/ImageHearth/` y comprobación programática de la malla resultante (archivo no vacío, vértices y caras > 0, sin NaN, y materiales/texturas presentes en `trellis-2`, `pixal3d` y `sf3d`).
- [x] **Exportación en los tres formatos (`glb`, `obj`, `fbx`):** verificar generación real y validez estructural de archivos `.glb`, `.obj` y `.fbx` tanto en un modelo con PBR (`sf3d` o `trellis-2`) como en uno de solo geometría (`triposg`).
- [x] **Recorte con BiRefNet:** probar flujo directo imagen → 3D con una foto sobre fondo no transparente y con un PNG que ya trae canal alfa limpio, comprobando el aislamiento del sujeto.
- [x] **Flujo directo multivista:** pasar un array `image_paths` con varias vistas del mismo objeto a `trellis-2` y verificar generación válida; pasar el mismo array a un modelo monovista y comprobar rechazo inmediato sin tocar la GPU.
- [x] **Flujo concatenado `Texto → quality → 3D` con LLM local cargado:** en una instalación con `quality` (`sdxl` + una LoRA y/o modelo predeterminado) y `3d`, con un modelo cargado en Ollama, llamar a `create_3d(prompt=..., loras=[...])` y comprobar que Ollama se descarga una sola vez al inicio y vuelve al final, que la liberación intermedia de VRAM evita picos y que se guardan tanto el `.glb` como la `REFERENCE_IMAGE` `.png` en `~/Pictures/ImageHearth/`.
- [x] **Mediciones por nivel de hardware (8, 16 y 24+ GB):** medir tiempo, pico de VRAM y descarga a RAM de los seis modelos simulando 8 GB y 16 GB con `--reserve-vram` y 24+ GB con la RTX 4090 completa, volcando los números reales en `data/models.toml` y en los README.
- [x] **Ciclo de mantenimiento:** probar cambio de conjunto `--3d-models` (comprobando conservación de BiRefNet/DINOv3 compartidos), `doctor --json` y `uninstall --remove-models --yes`.

En Windows 11 con NVIDIA, por el usuario / mantenedor:

- [x] **Usuario (Windows):** ejecutar `scripts\check.ps1` y `scripts\contract.ps1`, instalar con `imagehearth-mcp setup` eligiendo al menos un modelo 3D (comprobando que instala ruedas sin exigir Visual Studio Build Tools / `nvcc`), generar un `.glb` y un `.fbx` con `create_3d` (directo y concatenado) y verificar `uninstall`.

## Lista para fusionar

- [x] `scripts/check.sh` en verde en Linux.
- [x] `scripts/contract.sh` en verde con todos los workflows 2D y 3D.
- [x] Pruebas reales de descarga, instalación y generación completadas en Linux para los 6 modelos (`triposr`, `sf3d`, `triposg`, `hi3dgen`, `trellis-2`, `pixal3d`) y para los 3 formatos (`glb`, `obj`, `fbx`).
- [x] Mediciones reales en 8, 16 y 24+ GB registradas en `data/models.toml` y documentadas en los README.
- [x] `README.md`, `README.es.md`, `llms-install.md`, `docs/troubleshooting.md`, `THIRD_PARTY_NOTICES.md`, `specs/tech-stack.md`, skill `imagehearth` e instrucciones MCP actualizados (incluyendo advertencia no comercial de Pixal3D).
- [x] **Usuario (Windows):** validación en Windows 11 con NVIDIA completada (o anotada explícitamente en la evidencia si queda diferida).
- [x] `specs/roadmap.md` con las tareas de la fase 17 actualizadas.
- [ ] Cambios revisados por el usuario, que realiza el commit.

## Evidencia

| Comprobación | Resultado | Fecha |
|---|---|---|
| Spike técnico (ComfyUI, ruedas sin `nvcc`, formatos `glb`/`obj`/`fbx`, `requires_cuda`) | **OK** — ComfyUI `v0.49.0` fijado (versión menor `1.1.0`); `uv pip compile --only-binary :all:` verificado para `cp313` Linux (`x86_64-manylinux_2_28`) y Windows (`x86_64-pc-windows-msvc`) con `ComfyUI-3D-rocm`, `ComfyUI-StableFast3D` y `ComfyUI-Hi3DGen` (`spconv-cu126==2.3.8`, `xformers==0.0.36`, `mslk` desde índice PyTorch, `diffusers==0.35.2`) sin `nvcc` en `PATH`; `requires_cuda = true` en `trellis-2`, `pixal3d`, `hi3dgen` y `false` en `triposr`, `sf3d`, `triposg`; `sf3d` desde `cocktailpeanut/sf3d` con SHA-256 idéntico a `stabilityai/stable-fast-3d` | 2026-12-23 |
| `scripts/check.sh` | **OK** — `ruff check .` sin errores y **1.131 tests en verde** tanto en árbol fuente como contra el wheel construido e instalado fuera del repositorio | 2026-12-23 |
| `scripts/contract.sh` | **OK** — `OK: 79 node types used by the workflows exist.` y `OK: the inputs of the 26 workflows exist.` (incluidos los 19 workflows 2D, los 6 workflows 3D, `sdxl_base` con 3 LoRAs y `trellis_2` multivista de 4 vistas) | 2026-12-23 |
| Prueba real extremo a extremo: `triposr` | **OK** — Descarga SHA-256, prueba de humo `--only-3d` y ejecución con foto opaca (BiRefNet) y PNG RGBA (sin BiRefNet): `.glb` de 4,5 MB, 75.172 vértices, 149.990 caras, sin `NaN`, color por vértice `COLOR_0` verificado | 2026-12-23 |
| Prueba real extremo a extremo: `sf3d` | **OK** — Descarga SHA-256 y generación PBR en `glb` (2,97 MB, 9.820 vértices, 17.658 caras, UV + textura PBR), `obj` (1,63 MB + `.mtl` + `_basecolor.png` + `_normal.png`) y `fbx` binario v7400 (2,85 MB con PNG incrustado), más prueba RGBA y rechazo inmediato pre-GPU ante array multivista | 2026-12-23 |
| Prueba real extremo a extremo: `triposg` | **OK** — Descarga SHA-256 y generación de geometría limpia en `glb` (3,60 MB, 74.906 vértices, 149.902 caras, sin `NaN`), `obj` (10,64 MB) y `fbx` binario v7400 (2,74 MB) | 2026-12-23 |
| Prueba real extremo a extremo: `hi3dgen` | **OK** — Instalación de ruedas sin `nvcc`, carga offline de DINOv2 con registros sin escribir `.pth` fuera del registro (`install.json`), conservación de `birefnet` compartido y malla `.glb` de 3,60 MB (74.997 vértices, 149.984 caras, sin `NaN`) | 2026-12-23 |
| Prueba real extremo a extremo: `trellis-2` (monovista y multivista) | **OK** — Monovista PBR en `glb`, `obj` (+ `.mtl` + `_basecolor.png`/`_metallic.png`/`_roughness.png`/`_normal.png`) y `fbx` binario v7400 (9,60 MB con PNGs incrustados); multivista con 3 vistas (`ConditioningCombine`) generando `.glb` PBR de 13,49 MB (99.930 vértices, 149.978 caras, sin `NaN`) | 2026-12-23 |
| Prueba real extremo a extremo: `pixal3d` | **OK** — Descarga SHA-256 (`int8` y `bf16`), `.glb` PBR de 9,40 MB (84.525 vértices, 149.978 caras, UV + textura PBR, sin `NaN`) y emisión verificada de `WARNING: NON-COMMERCIAL / RESEARCH ONLY` | 2026-12-23 |
| Formatos `glb`, `obj` y `fbx` verificados | **OK** — Verificados con `trimesh` y análisis binario FBX 7400 tanto en modelos PBR (`sf3d` y `trellis-2`) como en modelo de solo geometría (`triposg`) | 2026-12-23 |
| Flujo concatenado `Texto → quality (+ LoRA SDXL) → 3D` con Ollama cargado | **OK** — Con `glm-ocr:16k` cargado en Ollama, `create_3d(prompt=..., model="sf3d", quality_model="sdxl", loras=["3d-render"])` descargó Ollama una sola vez (`13:41:21Z`), generó la referencia 2D encuadrada, liberó VRAM intermedia (`/free`), generó el `.glb` PBR (5,07 MB, 9.631 vértices, 17.288 caras) + `REFERENCE_IMAGE` `.png` en `~/Pictures/ImageHearth/` y restauró Ollama una sola vez (`13:41:53Z`), seguido de `doctor --json` (`"ok": true`) y `uninstall --remove-models --yes` limpio | 2026-12-23 |
| Mediciones 8 / 16 / 24+ GB (`--reserve-vram`) | **OK** — RTX 4090 (24 GB, driver 580.196.07, Linux): `triposr:fp32` 2,0 / 2,0 / 2,4 s (2,8–3,2 GiB); `sf3d:fp16` 1,6 / 2,1 / 2,1 s (6,3–8,2 GiB); `triposg:fp16` 8,3 / 8,4 / 8,9 s (5,7–5,8 GiB); `hi3dgen:fp16` 10,1* / 10,3 / 12,3 s (10,4–17,4 GiB); `trellis-2:int8` 49,5* / 51,2 / 51,3 s (8,6–12,4 GiB); `trellis-2:bf16` 131,7* / 69,0* / 62,1 s (10,1–18,4 GiB); `pixal3d:int8` 52,0* / 45,1 / 44,2 s (8,8–14,1 GiB); `pixal3d:bf16` 70,0* / 53,8* / 54,1 s (9,1–19,1 GiB) | 2026-12-23 |
| Windows 11 con NVIDIA | **OK** — Windows 11, RTX 4090 (driver 621.47), perfil aislado en `K:\imagehearth-wintest`, ejecutada por el asistente a petición del usuario: `check.ps1` en verde (1.139 tests, 21 omitidos), `contract.ps1` (82 tipos de nodo, 30 workflows), `setup` no interactivo con los seis modelos (`trellis-2` y `pixal3d` en `int8`) sin `nvcc`, y generación real con los seis (`glb`, `obj`, `fbx`, multivista, PNG con alfa, texto → 3D, rechazo multivista), también desde una carpeta movida con espacios y eñe; `update --move-to`, `doctor --json` y `uninstall --remove-models --yes` correctos. **Fallo corregido:** `hi3dgen` no cargaba `spconv` (faltaban las DLL de CUDA 12); ahora se instalan solo en Windows `nvidia-cuda-runtime-cu12` y `nvidia-cuda-nvrtc-cu12` `12.6.77`. No probado: el asistente interactivo de `setup` ni `install.ps1` | 2026-12-23 |
