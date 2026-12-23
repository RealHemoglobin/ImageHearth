# Plan: Fase 18

Orden acordado en cinco bloques: primero el spike técnico en ComfyUI `v0.49.0` (variantes `t2mv_sdxl` e `i2mv_sdxl` de MV-Adapter, renderizado de guías geométricas, UV unwrap y *projection baking* con ruedas precompiladas en Linux y Windows `cp313` sin `nvcc`); segundo el manifiesto `models.toml`, la deduplicación compartida de SDXL 1.0 + LoRAs y el instalador (`--3d-texture` / `--no-3d-texture`, `--loras` con `--only-3d`, `doctor`, `update`, `uninstall`); tercero los nodos y workflows de texturizado en ComfyUI con atlas UV adaptativo (`1024`/`2048`) y exportación `glb`/`obj`/`fbx`; cuarto el motor por etapas en una sola `generation_session` y la ampliación de `create_3d` en MCP; y quinto la prueba de contrato, la documentación bilingüe y las pruebas y mediciones reales en GPU (8, 16 y 24+ GB).

## 1. Spike técnico en ComfyUI `v0.49.0` (sin `nvcc`)

1.1. Verificar en Hugging Face los pesos oficiales de **MV-Adapter** para SDXL 1.0 en sus dos variantes (`mvadapter_t2mv_sdxl` y `mvadapter_i2mv_sdxl`, más pesos auxiliares como `vae-fp16-fix` si mejoran la estabilidad en `fp16` o reutilización directa del VAE de `sdxl_base`), anotando licencia (`apache-2`), repositorio, revisión fijada, tamaño exacto y SHA-256.
1.2. Evaluar en ComfyUI `v0.49.0` los nodos existentes frente a un nodo ligero integrado en `data/imagehearth_status` apoyado en las dependencias ya presentes o en ruedas binarias puras (`diffusers`, `transformers`, `safetensors`, `trimesh`, `xatlas` / UV unwrap nativo de ComfyUI y rasterizador/proyector en PyTorch) para:
   - Cargar mallas `.glb`, `.obj` y `.fbx` (incluyendo FBX binario y ASCII) y conservar o generar coordenadas UV limpias cuando la malla no las tenga.
   - Renderizar mapas canónicos de normales y coordenadas de posición (*CCM / normal + position maps*) en las 6 vistas ortogonales esperadas por MV-Adapter.
   - Ejecutar SDXL 1.0 + MV-Adapter (`t2mv` e `i2mv`) aceptando hasta 3 LoRAs de SDXL del catálogo.
   - Hornear (*projection baking*) las vistas generadas sobre el atlas UV con ponderación por ángulo/visibilidad y dilatación de bordes (*seam padding*) para evitar costuras.
1.3. Comprobar con `uv pip compile --only-binary :all:` para Python 3.13 en Linux (`x86_64-manylinux_2_28`) y Windows (`x86_64-pc-windows-msvc`) que todas las dependencias nuevas disponen de ruedas precompiladas sin `nvcc` ni compilación C++/CUDA local (descartando dependencias que fuercen compilar `nvdiffrast` o `custom_rasterizer` desde código fuente).
1.4. Determinar empíricamente si toda la cadena funciona sin extensiones exclusivas de CUDA (`requires_cuda = false`) o si exige CUDA (`requires_cuda = true`), y medir un prototipo inicial en la RTX 4090 (incluyendo `--reserve-vram` simulando 8 GB) para fijar tamaños óptimos de vista y atlas UV (`1024` vs `2048`).

## 2. Catálogo `models.toml`, reutilización de SDXL + LoRAs e instalador

2.1. Ampliar `data/models.toml`, `provisioner/manifest.py` y `engine/catalog.py`:
   - Añadir los pesos de `MV-Adapter` (`t2mv_sdxl` e `i2mv_sdxl`, y nodo en `[nodes.*]` si se usa uno externo fijado) y definir el módulo instalable de texturizado 3D declarando `sdxl_base` y `sdxl_offset_lora` como dependencias compartidas (`requires`), licencia, `requires_cuda` y métricas por nivel de VRAM (`8`, `16`, `24`, `32`).
   - Validar el manifiesto con tests de integridad y rechazo ante referencias o licencias inválidas.
2.2. Actualizar `provisioner/selection.py` e `install_manifest.py` (manteniendo `version = "1.1.0"` y `schema = 1` compatible hacia atrás):
   - Modelar el flag de instalación de texturizado 3D (`texture_3d: bool`) en el conjunto instalado y en la planificación de cambios (`plan_set_change`), calculando con exactitud los bytes netos a añadir y los archivos a borrar sin tocar nunca `sdxl_base`, `sdxl_offset_lora` ni las LoRAs mientras `sdxl` en `high` o `texture_3d` sigan activos.
   - Filtrar disponibilidad según `Detection` cuando `requires_cuda = true`, rechazando `--3d-texture` o `setup_start(texture_3d=True)` en hardware incompatible antes de descargar.
2.3. Actualizar `cli.py` y `provisioner/setup.py`:
   - Añadir `--3d-texture` y `--no-3d-texture` (grupo mutuamente excluyente).
   - Permitir `--only-3d` junto con `--3d-texture` (incluso si `--3d-models none` o solo para texturizar `mesh_path`, o junto con modelos 3D) y habilitar `--loras` siempre que el conjunto resultante tenga `sdxl` en `high` **o** `texture_3d = True`.
   - En `setup` interactivo, añadir tras la selección de modelos 3D la pregunta de activación del texturizado 3D (con `0` para volver atrás y cálculo en vivo del espacio neto real según esté o no `sdxl` ya incluido), seguida del selector múltiple de LoRAs de SDXL si `texture_3d` o `sdxl` (`high`) están activos.
2.4. Actualizar `provisioner/agent_setup.py` (`setup_status` mostrando soporte, estado y coste neto con/sin SDXL; `setup_start` con `texture_3d: bool | None = None` y soporte de `loras` con `only_3d=True` + `texture_3d=True`), `doctor.py` (verificación de pesos, nodos y estado del módulo de texturizado en texto y `--json`), `maintenance.py` (`update` y `uninstall`), `move.py` (`update --move-to`) y `smoke.py`.
2.5. Añadir tests simulados del instalador: cálculo de descarga neta con y sin `sdxl` previo, conservación de `sdxl` y LoRAs al quitar `texture_3d` (si `sdxl` sigue en `quality`) y al cambiar `quality` de `sdxl` a `flux-dev` (si `texture_3d` sigue activo), `--only-3d --3d-texture --loras ...`, flujo interactivo con `0` hacia atrás, filtrado `requires_cuda`, `doctor`, `move` y `uninstall`.

## 3. Workflows y nodos de texturizado 3D en ComfyUI

3.1. Implementar e integrar en ComfyUI los nodos/componentes validados en el spike:
   - Carga e inspección de malla de entrada (`.glb`, `.obj`, `.fbx`) con normalización a volumen unitario canónico (conservando la transformación inversa para que un `mesh_path` existente conserve su escala/orientación original al exportar, o normalizando de forma consistente).
   - Verificación y generación automática de coordenadas UV (reutilizando UVs existentes válidas cuando no tengan solapamientos degenerados o desplegando un atlas UV limpio cuando la malla venga sin UVs, como en `triposg` y `hi3dgen`).
   - Renderizado de mapas de normales y posición en las 6 vistas canónicas + ejecución de SDXL 1.0 con `sdxl_offset_lora`, hasta 3 LoRAs de estilo seleccionadas y los pesos de `MV-Adapter` (`t2mv_sdxl` o `i2mv_sdxl`).
   - Horneado multivista al atlas UV (`1024×1024` en `< 14 GB` de VRAM, `2048×2048` en `>= 14 GB`) con mezcla ponderada por coseno normal-cámara, máscara de visibilidad/profundidad, dilatación de márgenes UV y relleno de zonas no vistas, conectando la malla texturizada resultante a `ImageHearthSave3D` (`glb`, `obj`, `fbx`).
3.2. Crear las plantillas de workflow en `src/imagehearth_mcp/data/workflows/` (para guía por texto `t2mv` y guía por imagen `i2mv`, con inyección dinámica de `LoraLoader` reutilizando el mecanismo de LoRAs de SDXL de `workflow_runner.py`).

## 4. Motor por etapas (`mesh_router.py`) e interfaz MCP (`create_3d`)

4.1. Ampliar la planificación previa sin GPU (`plan_3d_request` en `engine/mesh_router.py`):
   - Validar `mesh_path` (existencia, archivo legible, extensión `.glb`/`.obj`/`.fbx`, incompatibilidad con `model` de generación 3D o `quality_model`, exigencia de `prompt` o una única imagen en `image_paths`).
   - Validar `texture` (`bool`): cuando `texture=True` o `mesh_path` está presente, comprobar que el módulo de texturizado 3D está instalado; si falta, lanzar error accionable indicando `imagehearth-mcp setup --3d-texture` antes de tocar la GPU.
   - Validar `loras`: permitirlas cuando `texture=True`, cuando `mesh_path` está presente, o en texto → 2D → 3D sin `texture` cuando `quality_model` resuelve a `sdxl`; resolver nombres/pesos contra las LoRAs instaladas y añadir sus palabras de activación al prompt de texturizado (y al prompt 2D cuando la etapa 2D también use `sdxl`).
4.2. Implementar la ejecución por etapas dentro de una única `generation_session`:
   - **Flujo 1 (`texture=True` sin `mesh_path`):**
     1. *(Si no hay `image_paths`)* Etapa `Generating reference image (1/3)` con el modelo `quality` + `POST /free`.
     2. Etapa `Generating 3D geometry (1/2)` o `(2/3)`: ejecuta el workflow del modelo 3D elegido exportando malla intermedia limpia + `POST /free` para liberar toda la VRAM del generador 3D.
     3. Etapa `Texturing 3D mesh (2/2)` o `(3/3)`: toma la malla generada, aplica guía `i2mv_sdxl` con la imagen de referencia + `prompt` + `loras` de SDXL y resolución UV adaptativa (`1024`/`2048`), y exporta el `.glb`/`.obj`/`.fbx` final a `config.OUTPUT_DIR` limpiando cualquier archivo temporal intermedio.
   - **Flujo 2 (`mesh_path`):**
     1. Una `generation_session` con la VRAM del módulo de texturizado; etapa `Texturing 3D mesh`.
     2. Copia/sube la malla de entrada a ComfyUI sin modificar el archivo original; si hay `image_paths` (recortando fondo con BiRefNet si no trae alfa limpio y BiRefNet está disponible, o limpieza de fondo integrada) usa `i2mv_sdxl`, y si solo hay `prompt` usa `t2mv_sdxl`, aplicando `loras` opcionales y exportando el nuevo activo texturizado en `config.OUTPUT_DIR`.
4.3. Verificar cancelación entre etapas (respetando limpieza de ComfyUI y restauración única de LLMs locales) y recuperación en `jobs.py`, `status.py` y `orchestrator.py` (`recover_engine`).
4.4. Actualizar `server.py` (`create_3d` con `texture: bool = False` y `mesh_path: str = ""`, `list_workflows` exponiendo capacidad/estado de texturizado 3D y LoRAs disponibles, `setup_status`, `setup_start` e `INSTRUCTIONS`) y `src/imagehearth_mcp/data/skill/SKILL.md`.
4.5. Añadir tests simulados completos de motor y MCP: todas las ramas de validación pre-GPU, selección automática `i2mv` vs `t2mv`, aplicación de LoRAs en pintura aunque `quality` 2D sea otro modelo, llamada intermedia a `/free` entre geometría y pintura, una sola descarga/restauración de `MemoryProvider`, inmutabilidad del archivo `mesh_path` original, cancelación entre etapas 2 y 3 y esquema MCP.

## 5. Prueba de contrato, documentación y validación en GPU

5.1. Ampliar `scripts/contract.py` y `scripts/contract_latest.py` para instalar los nodos necesarios y verificar contra `/object_info` todos los tipos de nodo y entradas de los workflows de texturizado 3D (`t2mv`, `i2mv` y variante con 3 LoRAs encadenadas).
5.2. Actualizar `README.md`, `README.es.md`, `llms-install.md`, `docs/troubleshooting.md`, `THIRD_PARTY_NOTICES.md` y `specs/tech-stack.md` con ejemplos de mallas de `triposg` y `hi3dgen` pintadas con SDXL + MV-Adapter y LoRAs, uso de `mesh_path`, `--3d-texture`, espacio neto con SDXL compartido y tabla de tiempos/VRAM medidos en 8, 16 y 24+ GB.
5.3. Ejecutar `scripts/check.sh` y `scripts/contract.sh` hasta dejarlos en verde, y ejecutar en Linux (RTX 4090 con `HOME` temporal) toda la batería de pruebas reales y mediciones en 8, 16 y 24+ GB descrita en [validation.md](validation.md).
5.4. Marcar las tareas completadas en `specs/roadmap.md` y volcar las mediciones y resultados en la tabla de evidencia de [validation.md](validation.md), dejando anotada la validación manual del usuario en Windows 11.
