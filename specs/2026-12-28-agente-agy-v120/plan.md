# Plan: Fase 19

Orden en cinco bloques: primero añadir el cliente `agy` en `provisioner/connect.py` y verificar su integración en `agent_scan.py` y `doctor.py`; segundo actualizar la versión del proyecto a `1.2.0` y `CHANGELOG.md`; tercero actualizar la documentación pública y los snippets de `docs/agents.md`; cuarto añadir y ajustar los tests simulados; y quinto ejecutar `scripts/check.sh` y la prueba real con `agy` en local para promoverlo a `TESTED` y registrar la evidencia.

## 1. Integración de `agy` en `connect`, `agent_scan` y `doctor`

1.1. Revisar en `src/imagehearth_mcp/provisioner/connect.py` cómo se invocan `add`, `remove`, la creación de directorios padre de `path()`, las copias de seguridad y la instalación/retirada de skills para clientes JSON con CLI oficial (`claude-code` y `pi`).
1.2. Añadir el cliente `agy` a `CLIENTS` en `src/imagehearth_mcp/provisioner/connect.py`:
   - `name = "agy"`, `label = "Antigravity CLI"`, `format = "json"`, `key = "mcpServers"`, `binary = "agy"`.
   - `path = lambda: Path.home() / ".gemini" / "config" / "mcp_config.json"`.
   - `entry = _plain_entry`.
   - `add = lambda exe, cmd: [exe, "mcp", "add", SERVER_NAME, "--", cmd]`.
   - `remove = lambda exe, name=SERVER_NAME, scope="user": [exe, "mcp", "remove", name]`.
   - `skills = lambda: Path.home() / ".gemini" / "config" / "skills"`.
   - Confirmar que `gemini` (`Gemini CLI`, `gemini`, `~/.gemini/settings.json`) no sufre ningún cambio.
1.3. Comprobar en `src/imagehearth_mcp/provisioner/agent_scan.py`, `doctor.py` y `maintenance.py` (`uninstall`) que `agy` queda cubierto automáticamente para entradas `imagehearth`/`imageengine`, ejecutables huérfanos, duplicados y skills (`owned`, `identical`, `modified`), y ajustar cualquier punto que haga suposiciones sobre clientes concretos.

## 2. Subida de versión a `1.2.0` y `CHANGELOG.md`

2.1. Actualizar la versión de `1.1.0` a `1.2.0` en:
   - `pyproject.toml` (`version = "1.2.0"`).
   - `server.json` (`version` raíz y `packages[0].version`).
   - `install.sh` (`VERSION="1.2.0"`).
   - `install.ps1` (`$Version = "1.2.0"`).
2.2. Sincronizar `uv.lock` con `uv lock` para que `uv sync --locked` dentro de `scripts/check.sh` pase en verde.
2.3. Añadir la nueva sección `## 2026-12-28 (1.2.0)` al principio de `CHANGELOG.md` (sobre `## 2026-12-23 (1.1.0)`), resumiendo la incorporación de Antigravity CLI (`agy`) con MCP y skill, la conservación de `gemini` (*Gemini CLI*) y el mantenimiento sin cambios de ComfyUI fijado (`v0.49.0`) y del formato de `install.json`.

## 3. Documentación

3.1. Actualizar `docs/agents.md`:
   - Subir la versión del comando manual a `imagehearth-mcp==1.2.0`.
   - Añadir la sección `### Antigravity CLI (\`agy\`)` con el bloque `<!-- snippet:agy -->`, el método (`agy mcp add` o `~/.gemini/config/mcp_config.json`), la carpeta de skills (`~/.gemini/config/skills`) y el nivel de soporte (`Tested` tras superar la prueba real).
   - Aclarar brevemente en la sección de `gemini` que corresponde al antiguo Gemini CLI (`~/.gemini/settings.json`) y que Antigravity CLI usa `agy`.
3.2. Actualizar `README.md`, `README.es.md` y `llms-install.md`:
   - Subir la versión fijada a `imagehearth-mcp==1.2.0`.
   - Incluir `Antigravity CLI (agy)` en las listas de agentes soportados/probados donde proceda, conservando `Gemini CLI`.

## 4. Pruebas simuladas

4.1. Ampliar `tests/test_connect.py`:
   - `connect agy` invocando `agy mcp add imagehearth -- <cmd>` (y respaldo/edición JSON si falla o no escribe), conservando otras entradas en `~/.gemini/config/mcp_config.json`.
   - Instalación de la skill en `~/.gemini/config/skills/imagehearth/SKILL.md` y respeto de `--no-skill`.
   - `connect --detect` cuando `agy` y `gemini` están ambos presentes (se listan ambos sin interferirse).
   - `connect --print agy` y verificación de que el bloque `<!-- snippet:agy -->` de `docs/agents.md` coincide con la salida de `connect --print agy`.
   - `connect --remove agy` y `uninstall` retirando tanto la entrada MCP (vía `agy mcp remove` + verificación de archivo) como la skill, sin afectar a `gemini` ni a servidores ajenos.
   - Verificación explícita de que `gemini` sigue usando `~/.gemini/settings.json` y `gemini mcp add/remove`.
4.2. Ampliar `tests/test_agent_scan.py` (y `doctor` si procede):
   - Escaneo de entradas `imagehearth` e `imageengine` en `~/.gemini/config/mcp_config.json` (registradas, no registradas, huérfanas por ejecutable inexistente y ajenas no tocadas).
   - Detección de skill en `~/.gemini/config/skills/imagehearth` (`owned`, `identical`, `modified`) y reporte en `doctor` (texto y `--json`).
4.3. Verificar con `tests/test_release.py` que todas las referencias de versión (`--version`, `install.sh`, `install.ps1`, `server.json`, `docs/agents.md`, `README.md`, `README.es.md`, `llms-install.md`) coinciden con `1.2.0`.

## 5. Validación automática, prueba real con `agy` y cierre

5.1. Ejecutar `scripts/check.sh` completo (`uv sync --locked`, `ruff check .`, `pytest` en árbol fuente y contra el wheel instalado).
5.2. Ejecutar la prueba real en local con `agy` (Antigravity CLI):
   - Comprobar `imagehearth-mcp connect agy` (y que `agy mcp list` / `~/.gemini/config/mcp_config.json` muestran `imagehearth`, y `~/.gemini/config/skills/imagehearth/SKILL.md` queda instalado).
   - Verificar que `agy` descubre el servidor MCP de ImageHearth y puede generar una imagen de prueba (si hay GPU/ComfyUI disponible en local, o documentando exactamente el resultado obtenido).
   - Verificar `imagehearth-mcp connect --remove agy` y comprobar que no quedan rastros en `agy mcp list`, `~/.gemini/config/mcp_config.json` ni `~/.gemini/config/skills/imagehearth` (dejando la configuración del usuario limpia o en su estado original).
5.3. Promover `agy` a `TESTED` en `connect.py` y `docs/agents.md` si la prueba real resulta satisfactoria, re-ejecutar `scripts/check.sh`, marcar las tareas completadas en `specs/roadmap.md` y rellenar la tabla de evidencia en [validation.md](validation.md).
