# Fase 19: Agente Antigravity CLI (`agy`) y v1.2.0

## Contexto

Fase 19 del [roadmap](../roadmap.md). Objetivo: añadir soporte completo de conexión MCP, skill, detección, desconexión y diagnóstico para **Antigravity CLI (`agy`)**, manteniendo intacto el cliente **Gemini CLI (`gemini`)** para quienes lo sigan usando, y subir la versión del proyecto a **1.2.0**.

Depende de la [fase 5](../2026-10-31-integracion-agentes/requirements.md) (arquitectura de `connect` por descriptor de cliente), la [fase 10](../2026-11-15-desconexion-completa/requirements.md) (`agent_scan`, desconexión completa de entradas y skills y diagnóstico de huérfanas en `doctor`) y la [fase 16](../2026-11-17-v1/requirements.md) (política de versiones Semver en `docs/versioning.md` y pruebas de publicación en `tests/test_release.py`).

Estado de partida, comprobado el 2026-12-28:

- El paquete está en la versión `1.1.0` (`pyproject.toml`, `server.json`, `install.sh`, `install.ps1`, `docs/agents.md`, `README.md`, `README.es.md` y `llms-install.md`), con entrada `## 2026-12-23 (1.1.0)` en `CHANGELOG.md`.
- En `src/imagehearth_mcp/provisioner/connect.py`, el diccionario `CLIENTS` contiene `gemini` (*Gemini CLI*, binario `gemini`, archivo `~/.gemini/settings.json`, `UNTESTED`) y otros nueve clientes, pero no incluye `agy`.
- Se ha verificado en local la interfaz CLI no interactiva de `agy`:
  - `agy mcp add [flags] <name> <commandOrUrl> [args...]` (con `--` antes del comando si hace falta y transporte `stdio` por defecto).
  - `agy mcp remove <name>`
  - `agy mcp list`
- `agy` almacena los servidores MCP globales en `~/.gemini/config/mcp_config.json` (JSON, clave `mcpServers`) y descubre las skills globales en `~/.gemini/config/skills/`.
- `src/imagehearth_mcp/provisioner/agent_scan.py` y `doctor.py` recorren dinámicamente `connect.CLIENTS`, pero conviene verificar explícitamente el escaneo, la retirada por nombre (`imagehearth` / `imageengine`), las skills y los tests asociados.

## Alcance

1. **Cliente `agy` (*Antigravity CLI*) en `provisioner/connect.py`:**
   - Añadir `Client("agy", "Antigravity CLI", ...)` a `CLIENTS`: binario `agy`, archivo `~/.gemini/config/mcp_config.json` (formato `json`, clave `mcpServers`, entrada `_plain_entry` con `{"command": "<ruta-absoluta-imagehearth-mcp>"}`) y carpeta de skills `~/.gemini/config/skills` (respetando `--no-skill`).
   - Configurar los comandos oficiales no interactivos `add` (`[exe, "mcp", "add", SERVER_NAME, "--", cmd]`) y `remove` (`[exe, "mcp", "remove", name]`), conservando la copia de seguridad previa, los permisos privados y la verificación/respaldo sobre el archivo JSON que ya aplica `connect.py` para `claude-code` y `pi`.
2. **Conservación intacta de `gemini` (*Gemini CLI*):**
   - Mantener `gemini` (binario `gemini`, `~/.gemini/settings.json`, `gemini mcp add/remove --scope user`) sin cambios ni avisos destructivos, garantizando que `agy` y `gemini` pueden coexistir en la misma máquina y en `connect --detect` sin interferirse.
3. **Cobertura completa en CLI, escaneo y diagnóstico:**
   - Verificar que `connect --list`, `connect --detect`, `connect agy`, `connect --print agy`, `connect --remove agy`, `uninstall`, `agent_scan` (entradas registradas y no registradas, nombre antiguo `imageengine`, ejecutables huérfanos y skills `owned`/`identical`/`modified`) y `doctor` (salida legible y `--json`) cubren `agy` de extremo a extremo.
4. **Subida de versión a `1.2.0` y `CHANGELOG.md`:**
   - Actualizar la versión de `1.1.0` a `1.2.0` en `pyproject.toml`, `uv.lock`, `server.json`, `install.sh`, `install.ps1`, `docs/agents.md`, `README.md`, `README.es.md` y `llms-install.md`.
   - Añadir una nueva sección `## 2026-12-28 (1.2.0)` al principio de `CHANGELOG.md` (encima de `## 2026-12-23 (1.1.0)`), indicando que se trata de una subida menor sin cambios en ComfyUI fijado ni en el formato de `install.json`.
5. **Documentación de `agy`:**
   - Documentar `agy` (*Antigravity CLI*) en `docs/agents.md` con su bloque `<!-- snippet:agy -->`, método de conexión (`agy mcp add` o `~/.gemini/config/mcp_config.json`), carpeta de skills (`~/.gemini/config/skills`), nivel de soporte (`Tested` tras superar la prueba real) y aclaración de que `gemini` corresponde al antiguo Gemini CLI.
   - Mencionar Antigravity CLI (`agy`) en `README.md`, `README.es.md` y `llms-install.md`.
6. **Pruebas simuladas y prueba real en local con `agy`:**
   - Ampliar la batería de tests simulados (`test_connect.py`, `test_agent_scan.py`, `test_release.py` y `doctor`) y ejecutar la prueba real en local con `agy` para promover el cliente a `TESTED`.

## Fuera de alcance

- Publicar la versión `1.2.0` en PyPI (`uv publish`), GitHub Release (`gh release create`) o el registro oficial de MCP: esta fase solo prepara el repositorio; la publicación la realiza el mantenedor tras fusionar.
- Modificar, renombrar, deprecar o retirar el soporte del cliente `gemini` (*Gemini CLI*).
- Cambiar la versión fijada de ComfyUI (`v0.49.0`), el catálogo de modelos (`data/models.toml`) o el esquema de `install.json` (`schema = 1`).
- Añadir soporte para otros agentes o editores distintos de `agy`.

## Decisiones

| Tema | Decisión |
|---|---|
| Rama y carpeta de spec | `feature/agente-agy-v120` y `specs/2026-12-28-agente-agy-v120/` |
| Identificador y etiqueta del cliente | `name = "agy"`, `label = "Antigravity CLI"`, `binary = "agy"`, `format = "json"`, `key = "mcpServers"` |
| Rutas de configuración y skills | Archivo MCP `~/.gemini/config/mcp_config.json` y carpeta de skills `~/.gemini/config/skills` (instalando `imagehearth/SKILL.md` salvo `--no-skill`) |
| Método de conexión y desconexión | Usar la CLI oficial no interactiva (`agy mcp add imagehearth -- <cmd>` y `agy mcp remove <name>`) con copia de seguridad previa y verificación/respaldo sobre `~/.gemini/config/mcp_config.json`, igual que `claude-code` y `pi` |
| Coexistencia con `gemini` | `gemini` (*Gemini CLI*, `~/.gemini/settings.json`) permanece intacto; `agy` y `gemini` se detectan, conectan y desconectan de forma independiente |
| Subida de versión y `CHANGELOG.md` | Subir de `1.1.0` a `1.2.0` en el repositorio (sin publicar todavía) y añadir nueva sección `## 2026-12-28 (1.2.0)` encima de `## 2026-12-23 (1.1.0)` en `CHANGELOG.md`, sincronizando `uv.lock` |
| Promoción a `TESTED` | Ejecutar prueba real en local con `agy` durante la implementación (`connect agy`, comprobación en `agy mcp list`, generación de imagen de prueba, `connect --remove agy` y `uninstall`) y marcar `agy` como `TESTED` en `connect.py` y `docs/agents.md` |

## Restricciones

- `connect` nunca sobrescribe ni altera servidores MCP ajenos en `~/.gemini/config/mcp_config.json`, crea copia de seguridad antes de editar y escribe con permisos privados cuando edita el archivo.
- Ninguna prueba simulada puede leer ni modificar el `HOME` real del usuario ni invocar el binario `agy` real.
- Durante la prueba real con `agy`, dejar la configuración real del usuario limpia o restaurada al terminar (comprobando `connect --remove agy` / `uninstall` o aislando adecuadamente el entorno).
- No cambiar el esquema de `install.json` (`schema = 1`) ni la versión fijada de ComfyUI (`v0.49.0`).
- Todas las referencias fijadas de versión (`pyproject.toml`, `uv.lock`, `server.json`, `install.sh`, `install.ps1`, `docs/agents.md`, `README.md`, `README.es.md`, `llms-install.md`) deben coincidir exactamente con `1.2.0` (verificado por `tests/test_release.py`).
- Sin commits del asistente: los cambios quedan listos para revisión del usuario.

## Entregables

- `src/imagehearth_mcp/provisioner/connect.py`: entrada `agy` en `CLIENTS` con `add`, `remove`, ruta `~/.gemini/config/mcp_config.json`, skills `~/.gemini/config/skills` y nivel `TESTED` tras la validación real.
- `pyproject.toml`, `uv.lock`, `server.json`, `install.sh`, `install.ps1`: versión actualizada a `1.2.0`.
- `CHANGELOG.md`: nueva entrada `## 2026-12-28 (1.2.0)` sobre `1.1.0`.
- `docs/agents.md`, `README.md`, `README.es.md`, `llms-install.md`: documentación de `agy` (con `<!-- snippet:agy -->` y nota diferenciadora respecto a `gemini`) y versión `1.2.0`.
- `tests/test_connect.py`, `tests/test_agent_scan.py` (y `tests/test_doctor.py` si procede): cobertura simulada completa para `agy` y coexistencia con `gemini`.
- `specs/roadmap.md`: tareas de la fase 19 marcadas al completar la implementación.
- `specs/2026-12-28-agente-agy-v120/validation.md`: tabla de evidencia completada con los resultados de `scripts/check.sh` y de la prueba real con `agy`.

## Supuestos abiertos

Ninguno. Todas las decisiones de alcance, método de conexión, estructura del changelog y validación real han quedado cerradas con el usuario.
