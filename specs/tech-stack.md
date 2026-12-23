# Stack técnico y decisiones

## Arquitectura objetivo

```
Agente (Claude Code, Codex, Cursor, VS Code, Gemini CLI...)
   │ MCP por stdio
   ▼
imagehearth-mcp ─ paquete Python ligero, entorno propio gestionado por uv
   ├─ server       herramientas e instrucciones MCP
   ├─ engine       núcleo actual: sesiones, recuperación, validación
   ├─ data         workflows, skill y nodo de ComfyUI como datos de paquete
   ├─ platform     procesos (psutil), bloqueos (filelock), rutas del venv y arranque desacoplado por sistema
   ├─ provisioner  detección, instalación, manifiesto, doctor
   └─ cli          setup, doctor, connect, models, update, uninstall
   │ HTTP local
   ▼
ComfyUI ─ entorno propio con PyTorch, gestionado o existente
   └─ nodo imagehearth_status (ruta /imagehearth/status, versionada)
   │ opcional
   ▼
Ollama, LM Studio, llama.cpp, vLLM ─ opcionales (memory_mode = auto | off | manual), detrás de la interfaz MemoryProvider
```

El punto clave es que el **servidor MCP no depende de PyTorch**. Arranca en segundos en cualquier sistema, aunque ComfyUI no esté instalado, y puede explicar qué falta en lugar de fallar.

## Rutas por defecto

Se resuelven con `platformdirs` desde `src/imagehearth_mcp/` (paquete `imagehearth_mcp`, módulo `engine/config.py`). Prioridad: variable de entorno, después `config.toml`, después valor por defecto.

| Dato | Linux | macOS | Windows |
|---|---|---|---|
| Configuración | `~/.config/imagehearth/` | `~/Library/Application Support/imagehearth/` | `%APPDATA%\imagehearth\` |
| ComfyUI, modelos, estado | `~/.local/share/imagehearth/` | `~/Library/Application Support/imagehearth/` | `%LOCALAPPDATA%\imagehearth\` |
| Logs | `~/.local/state/imagehearth/log/` | `~/Library/Logs/imagehearth/` | `%LOCALAPPDATA%\imagehearth\Logs\` |
| Imágenes y modelos 3D | `~/Pictures/ImageHearth/` | `~/Pictures/ImageHearth/` | `%USERPROFILE%\Pictures\ImageHearth\` |

## Decisiones

| Tema | Decisión | Motivo | Descartado |
|---|---|---|---|
| Distribución | PyPI más `uv tool install` | uv también instala Python, así que el usuario no necesita tenerlo. La herramienta queda con una ruta estable | Binario con PyInstaller: pesado y difícil de firmar. npm: añade Node sin aportar nada. Docker: no da acceso a la GPU en macOS |
| Arranque de agentes | Ruta absoluta del ejecutable instalado | Evita descargas al arrancar, que podrían superar el plazo del cliente, y los problemas de `PATH` en aplicaciones gráficas | `uvx` como vía principal; queda como opción avanzada |
| Instalar ComfyUI | Instalador propio con versión fijada (v0.49.0 en v1.1.0, archivo `tar.gz` de la versión en GitHub con SHA-256 fijado) | Reproducible, con control de ruta, sin Git y con uv y Python gestionado. Incluye nodos nativos `TRELLIS.2`, `Pixal3D`, `BiRefNet` y postprocesado de malla. Ver [spike](#spike-de-la-fase-3) | `comfy-cli`: ya admite instalar sin preguntas, pero exige Git |
| ComfyUI existente | Se detecta y se ofrece **adjuntar** | Evita duplicar decenas de GB. Se comparten modelos con `extra_model_paths.yaml` | Forzar siempre una copia |
| Descarga de modelos | HTTP de `huggingface_hub` (`http_get`) con revisión fijada, archivo `.part` propio y SHA-256 propio | Reanuda entre ejecuciones, admite `HF_TOKEN` y detecta corrupción | `hf_hub_download`: desde la versión 2 borra el parcial al interrumpirse y empieza de cero. Alojar pesos: lo impiden las licencias y el coste |
| Bloqueos entre procesos | `filelock` | Multiplataforma y conserva el comportamiento de liberar el bloqueo si muere el proceso | `fcntl`/`msvcrt` a mano |
| Procesos | `psutil` y archivo de PID | Sustituye `/proc`; permite distinguir la instancia propia de una ajena | Comandos por sistema |
| Logs | Un archivo por proceso con limpieza por antigüedad | Evita renombrar archivos abiertos en Windows | Mantener la rotación compartida |
| Memoria de GPU | `/system_stats` de ComfyUI primero, `nvidia-smi` como apoyo | La API funciona con cualquier fabricante si ComfyUI está activo | Sondas por fabricante |
| Modelos en macOS | GGUF con `ComfyUI-GGUF` | Los fp8 no funcionan en MPS | Parchear ComfyUI: frágil ante actualizaciones. Preparado sin probar: falta validar en un Mac real, y no bloquea nada |
| Servidores de modelos | Opcionales y autodetectados; solo se actúa sobre un servidor que se identifica como tal | No participan en la generación; solo se gestionan para liberar memoria | Instalarlos |
| Herramientas MCP | `create_image` como única vía de generación y edición 2D (sin `generate_image` ni `edit_image`) y `create_3d` dedicada para activos 3D individuales (`glb`, `obj`, `fbx`): directos desde imagen/multivista, concatenados desde texto (`quality` → `/free` → 3D), encadenados con pintura multivista (`texture=True` → `/free` → SDXL 1.0 + MV-Adapter) o sobre mallas existentes (`mesh_path`) en una sola `generation_session` | Mantiene simple la firma de 2D para modelos locales pequeños (7B–14B) y reúne toda la creación y pintura 3D en `create_3d` sin añadir dependencias pesadas al servidor MCP | Mezclar parámetros 3D en `create_image`; crear una segunda herramienta MCP solo para texturizar; importar `trimesh` o `torch` en el servidor MCP |
| Nodos y filtrado 3D (fase 17) | Catálogo `3d` con 6 modelos (`trellis-2`, `pixal3d`, `sf3d`, `triposg`, `triposr`, `hi3dgen`), `requires_cuda` filtrado por plataforma detectada, recorte BiRefNet compartido, limpieza nativa de malla antes del desplegado UV/color, exportador `ImageHearthSave3D` (`glb`, `obj`+`.mtl`+`.png`, `fbx` binario 7.4) e instalación de ruedas precompiladas (`--only-binary :all:`) sin exigir `nvcc` | Evita fallos de compilación CUDA en equipos de usuario, reutiliza BiRefNet/DINOv3/MoGe/VAEs sin duplicar pesos y oculta modelos CUDA en hardware AMD/Intel/CPU/macOS | Exigir `nvcc` o Visual Studio Build Tools; ofrecer modelos CUDA donde no pueden ejecutarse |
| Texturizado 3D con MV-Adapter (fase 18) | Integración propia en `data/imagehearth_status` sobre el SDXL nativo de ComfyUI `v0.49.0` (`mvadapter_tg2mv_sdxl` + `mvadapter_ig2mv_sdxl` de `huanngzh/mv-adapter`, `requires_cuda = false`, cero ruedas extra ni `nvcc`), lector `.glb`/`.obj`/`.fbx` (binario 32/64 bits y ASCII), rasterizador ortogonal Z-buffer en PyTorch puro, desplegado UV y horneado con dilatación JFA (`1024` en `<14 GB`, `2048` en `>=14 GB`) + *streaming* por bloque en 8–12 GB, compartiendo `sdxl_base`, `sdxl_offset_lora` y `[[loras]]` | Evita `nvdiffrast` (que compila con `nvcc`) y `ComfyUI-MVAdapter` (que fijaba `diffusers==0.31.0` incompatible y carecía de guía geométrica y horneado UV), permite aplicar `LoraLoader` nativos de SDXL incluso en `--only-3d --3d-texture` y cabe en 8 GB de VRAM | Depender de `nvdiffrast`/`cvcuda`; duplicar `sdxl_base` en disco; modificar `mesh_path` in-place |
| Generación por lotes | `create_image` acepta un prompt o una lista (única herramienta; una segunda `create_images` se descartó porque el agente seguía llamando a `create_image` una vez por imagen), con una sola `generation_session` para el lote; homogéneo (solo generar o solo editar), validado entero antes de tocar la GPU, límite de 20 (`batch_limit`) | Evita repetir descarga de modelos, arranque de ComfyUI y restauración por imagen; una sola herramienta evita elegir mal | Una herramienta `create_images` aparte; un parámetro `count`; lotes mezclados; trabajos asíncronos |
| Trabajos en segundo plano | `create_image` espera hasta 40 s (`IMAGEHEARTH_JOB_WAIT_SECONDS`) y devuelve el resultado o `RUNNING: image job <id>`; `get_image_job` espera al trabajo y `cancel_image_job` lo detiene. La generación sigue aunque el cliente corte la llamada, y se guardan los últimos 20 trabajos (`state/image_jobs.json`) | Varios clientes cortan la llamada a los 60 s y el agente solo veía un error genérico; 40 s queda por debajo de todos. Sustituye al progreso cada 5 s y al plazo de 1800 s, que no bastaban con todos los clientes | Alargar los plazos de cada cliente: no todos lo permiten |
| Política de versiones | Semver. Cada versión fija ComfyUI, los modelos y los nodos; un cambio de formato de `install.json` o de la versión de ComfyUI solo llega en una versión menor o mayor. `update` migra el registro con funciones por esquema (`provisioner/migrations.py`), con copia `install.json.bak-<esquema>`, y dice de qué versión viene y a cuál va. Ver `docs/versioning.md` | Quien actualiza un parche no tiene que leer nada, y un registro viejo nunca se pierde ni se adivina | Migrar al cargar y escribir siempre; rechazar todo registro de otra versión; `latest` para ComfyUI |
| Prueba de contrato periódica | `scripts/contract_latest` prueba el último ComfyUI publicado en una carpeta temporal y deja un log con la versión. Se programa con el Programador de tareas o cron (`docs/releasing.md`); ImageHearth no registra la tarea | Avisa antes de subir la versión fijada, sin tocar la instalación y sin GitHub Actions | Un CI en la nube; registrar la tarea desde un comando |
| Revisión de seguridad | Informe en `docs/security-review.md`; se corrige lo alto y medio con su test y lo bajo queda documentado | Un instalador que edita configuraciones ajenas debe dejar constar sus límites | Una auditoría externa: sin presupuesto |
| Memoria de ComfyUI | `engine/comfy_args.py` elige `--reserve-vram`, `--lowvram` o `--novram` según VRAM; `comfy_args` del usuario se añade al final y prevalece. Umbrales sin medir | ComfyUI ya carga por partes; solo se mueven los umbrales | Rechazar lo que no cabe en VRAM aunque quepa con RAM |
| Perfil y modelo de `quality` | El perfil (`fast`, `quality`, `full`) dice qué capacidades se instalan; el modelo de `quality` (`flux-dev`, `flux-schnell`, `sdxl`) lo elige el usuario o se recomienda por VRAM. `Manifest.resolve(perfil, modelo, vram)` compone modelos, nodos y licencias; la precisión (fp8, GGUF) se elige por VRAM dentro del modelo. Cada modelo declara sus dependencias (`requires`). Solo hay uno instalado y el cambio descarga antes de borrar | Las licencias del consentimiento son solo las de lo que se descarga, y un modelo se cambia sin reinstalar | Un perfil por tarjeta (fase 7); un perfil por modelo; varios modelos a la vez |
| llama-server de un solo modelo | Se localiza por puerto con `psutil`, se para y se relanza con `exe`, `args`, `cwd` y `environ` guardados en el estado | Su API no permite descargar | Avisar y compartir GPU |
| Desconexión de agentes | `uninstall` y `connect --remove` buscan por nombre (`imagehearth`, `imageengine`) en cada cliente y en cada ámbito de Claude Code (`user`, `local`, `project`); una entrada es nuestra si su ejecutable se llama `imagehearth-mcp` o `imageengine-mcp`. Las registradas se retiran; las demás, con confirmación o `--yes`. `.mcp.json` solo se avisa. La skill se retira si es propia o idéntica a la del paquete. `provisioner/agent_scan.py` solo lee y lo usan `connect` y `doctor` | El registro de `install.json` se pierde o no cubre entradas a mano, otros ámbitos ni reinstalaciones con otra ruta | Retirar solo lo registrado; editar `.mcp.json`; buscar por todo el disco |
| Idioma | Inglés en la interfaz, la herramienta y el README principal, con README en español | Máximo alcance | Solo español |

## Matriz de PyTorch

Según la documentación de ComfyUI de octubre de 2026. Los valores exactos están fijados en `data/models.toml`.

| Plataforma | Índice de PyTorch | Python | Nivel para la v1 |
|---|---|---|---|
| Windows 11, NVIDIA serie 20 o posterior | `cu130` | 3.13 | **1**: soportado. Probado en hardware real |
| Linux, NVIDIA serie 20 o posterior | `cu130` | 3.13 | **1**: soportado. Probado en hardware real (RTX 4090) |
| Linux o Windows, NVIDIA serie 10 o anterior | `cu126` | 3.12 | 3: experimental |
| macOS con Apple Silicon | Estable fijada desde PyPI (incluye MPS) | 3.13 | 3: preparado sin probar, tras `--experimental` |
| Linux, AMD | `rocm7.2` | 3.13 | 3: experimental |
| Windows 11, AMD (RX 7000 y 9000) | `rocm-win-gfx*`: paquetes ROCm del índice de AMD, con el extra `[device-gfx*]` de la tarjeta | 3.13, 64 bits | 3: experimental, sin probar |
| Linux o Windows, Intel Arc | `xpu` | 3.13 | 3: experimental |
| Solo CPU | `cpu` | 3.13 | 3: solo SDXL Turbo, con aviso de lentitud |

- **Nivel 1:** se prueba en cada versión con hardware real y bloquea el lanzamiento.
- **Nivel 2:** probado con hardware real, con limitaciones documentadas.
- **Nivel 3:** se ofrece con aviso y depende de informes de la comunidad.

## Spike de la fase 3

Fecha: 2026-10-31. Decisión: **instalador propio**. Solo se ha ejecutado en Linux: en Windows únicamente se ha comprobado que existen los mismos paquetes de PyTorch, y queda pendiente de la validación manual.

| Punto | `comfy-cli` 1.24.0 | Instalador propio |
|---|---|---|
| Sin preguntas, con ruta y GPU | Sí: `--skip-prompt`, `--workspace`, `--nvidia`, `--cuda-version 13.0`. La nota anterior de este documento ha quedado obsoleta | Sí |
| Versión fijada | `--commit`, mediante `git checkout` | Archivo de la versión con SHA-256 |
| Git | **Obligatorio** | No hace falta |
| Python del entorno | El de quien lo ejecuta | 3.13 gestionado por uv, verificado con `uv venv --managed-python` |
| Efectos fuera de la instalación | Escribe `~/.config/comfy-cli/` | Ninguno |

- **`uv`:** se confirma el supuesto de encontrarlo en `PATH`. `uvx` puede no estar, así que solo se usa `uv`. Si falta, setup falla antes de descargar y explica cómo instalarlo.
- **Origen de ComfyUI:** archivo de la etiqueta `v0.43.0`, publicada el 2026-10-27. GitHub no garantiza por contrato que el SHA-256 de estos archivos sea estable: si cambiara, setup falla con un error y hay que actualizar el valor fijado.
- **PyTorch:** dos pasos, porque el índice de PyTorch no tiene el resto de dependencias: primero los paquetes fijados con ese índice como predeterminado y después `requirements.txt` desde PyPI.
- **Repositorios renombrados:** `Comfy-Org/flux1-kontext-dev_ComfyUI` es ahora `Comfy-Org/Flux-1-Kontext-Dev` y `Comfy-Org/Lumina_Image_2.0_Repackaged` es `Comfy-Org/Lumina-Image-2`. El manifiesto usa los nombres nuevos; tamaños y SHA-256 coinciden con el análisis.

## Perfiles de modelos

Tamaños medidos. La VRAM mínima sigue siendo orientativa: los picos son de una RTX 4090 de 24 GB (`scripts/measure_profiles.py`, 1024x1024, Linux, 2026-10-31), donde ComfyUI usa la memoria que encuentra. Falta medir en Windows.

| Perfil | Capacidades | Descarga | VRAM orientativa | Pico medido | Tiempo por imagen |
|---|---|---|---|---|---|
| `fast` | Generación rápida con SDXL Turbo | 6,9 GB | Desde 8 GB | 7,0 GB | 1,0 s |
| `quality` | `fast` + modelo de `quality` a elegir (`flux-dev`, `flux-schnell` o `sdxl`) | 24,6 GB (`flux-dev`, `flux-schnell`); 13,9 GB (`sdxl`) | Desde 20, 12 y 8 GB respectivamente (12 GB de `flux-schnell` simulado limitando la 4090) | 19,4 GB (`flux-dev`, `flux-schnell`); 9,6 GB (`sdxl`) | 10,3 s (`flux-dev`); 2,8 s (`flux-schnell`); 4,0 s (`sdxl`) |
| `full` | `quality` + edición con Kontext | 36,5 GB con FLUX; 31,6 GB con `sdxl` | Desde 12 GB (GGUF) | 19,3 GB | 18,6 s |
| `mac-fast` | SDXL Turbo, sin probar | 6,9 GB | Sin medir en MPS | — | — |
| `mac-quality` | `mac-fast` + FLUX Dev GGUF `Q5_K_S`, sin probar | 19,2 GB | Sin medir en MPS | 14,4 GB en NVIDIA | 23,8 s en NVIDIA |
| `mac-full` | `mac-quality` + Kontext GGUF `Q5_K_M`, sin probar | 27,6 GB | Sin medir en MPS | 12,9 GB en NVIDIA | 30,1 s en NVIDIA |

`city96/FLUX.1-dev-gguf` no publica `Q5_K_M`: FLUX Dev usa `Q5_K_S`, la más cercana. Kontext y T5 usan `Q5_K_M`.

## Herramientas de desarrollo

- `pyproject.toml` con `hatchling`, `uv` y `uv.lock`.
- `pytest` sobre los tests actuales y `ruff`, ejecutados en local con `scripts/check.sh`. No se usan GitHub Actions.
- Verificación manual en `ubuntu`, `windows` y `macos` antes de cada versión.
- Prueba de contrato: arrancar ComfyUI en CPU en local y comprobar con `/object_info` que existen todos los nodos que usan los workflows. No requiere descargar modelos.
- Publicación en PyPI con `uv publish` y un token del mantenedor, sin Trusted Publishing porque no hay CI.
