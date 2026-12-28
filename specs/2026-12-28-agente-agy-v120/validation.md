# Validación: Fase 19

Una sola puerta: la rama no se fusiona hasta que estén en verde `scripts/check.sh` y la prueba real en local con Antigravity CLI (`agy`).

## Criterios de finalización

- `imagehearth-mcp connect agy`, `connect --list`, `connect --detect`, `connect --print agy`, `connect --remove agy`, `uninstall` y `doctor` funcionan con **Antigravity CLI (`agy`)**, usando `agy mcp add`/`remove` con copia de seguridad y verificación sobre `~/.gemini/config/mcp_config.json`, e instalando/retirando la skill en `~/.gemini/config/skills/imagehearth` (respetando `--no-skill`).
- `gemini` (*Gemini CLI*, binario `gemini` y `~/.gemini/settings.json`) sigue disponible y sin cambios, y puede coexistir con `agy` sin interferencias.
- La versión está actualizada a `1.2.0` en `pyproject.toml`, `uv.lock`, `server.json`, `install.sh`, `install.ps1`, `docs/agents.md`, `README.md`, `README.es.md`, `llms-install.md` y `CHANGELOG.md` (nueva entrada `## 2026-12-28 (1.2.0)` sobre `1.1.0`), sin modificar ComfyUI fijado ni el esquema de `install.json`.
- `docs/agents.md` incluye el bloque `<!-- snippet:agy -->` sincronizado con `connect --print agy` y aclara la diferencia entre `agy` y `gemini`.
- La prueba real en local con `agy` supera la conexión, la verificación del servidor MCP, la generación de una imagen de prueba y la desconexión limpia, promoviendo `agy` a `TESTED`.

## Validaciones automáticas

Desde la raíz del repositorio, en Linux:

```bash
scripts/check.sh
```

Ejecuta `uv sync --locked`, `ruff check .`, `pytest` y la batería completa de tests contra el wheel construido e instalado fuera del árbol fuente (puerta obligatoria de calidad definida en [tech-stack](../tech-stack.md)).

*(No se requiere `scripts/contract.sh` en esta fase porque no se modifican workflows, nodos personalizados ni la versión fijada de ComfyUI.)*

Los tests simulados deben cubrir:

- [x] `connect agy`: invocación de `agy mcp add imagehearth -- <cmd>`, creación/actualización con copia de seguridad de `~/.gemini/config/mcp_config.json` conservando entradas ajenas, e instalación de la skill en `~/.gemini/config/skills/imagehearth/SKILL.md` (y omisión con `--no-skill`).
- [x] `connect --detect`: detección simultánea de `agy` y `gemini` sin interferirse entre sí.
- [x] `connect --print agy` y sincronización con `<!-- snippet:agy -->` en `docs/agents.md`.
- [x] `connect --remove agy` y `uninstall`: invocación de `agy mcp remove`, verificación sobre `~/.gemini/config/mcp_config.json`, retirada de entradas no registradas o con nombre antiguo `imageengine` (con confirmación / `--yes`), preservación de entradas ajenas y retirada de skill `owned`/`identical` respetando skill `modified`.
- [x] `agent_scan` y `doctor` (texto y `--json`): detección de entradas de `agy`, marcado de huérfanas (ejecutable inexistente o duplicadas) y reporte de skills.
- [x] Regresión de `gemini`: sigue usando `gemini`, `~/.gemini/settings.json` y `gemini mcp add/remove --scope user`.
- [x] Consistencia de versión `1.2.0` en `tests/test_release.py` (`--version`, `install.sh`, `install.ps1`, `server.json`, `docs/agents.md`, `README.md`, `README.es.md`, `llms-install.md`, wheel y sdist).

## Validaciones manuales y prueba real con `agy`

En Linux, con `agy` (*Antigravity CLI*) instalado en local:

- [x] **Conexión real:** ejecutar `imagehearth-mcp connect agy` y comprobar con `agy mcp list` que `imagehearth` figura configurado correctamente y que `~/.gemini/config/skills/imagehearth/SKILL.md` existe.
- [x] **Generación de imagen de prueba desde `agy`:** verificar que `agy` descubre el servidor MCP de ImageHearth y completa una generación de imagen de prueba (p. ej. con `agy -p` o sesión interactiva) para promover `agy` a `TESTED`.
- [x] **Desconexión limpia:** ejecutar `imagehearth-mcp connect --remove agy` (y verificar también el comportamiento de `uninstall` en entorno aislado) comprobando que `agy mcp list`, `~/.gemini/config/mcp_config.json` y `~/.gemini/config/skills/imagehearth` no conservan rastros de ImageHearth ni alteran otros servidores MCP configurados.

## Lista para fusionar

- [x] `scripts/check.sh` en verde en Linux (`ruff`, `pytest` en árbol fuente y contra wheel instalado).
- [x] Prueba real con `agy` completada en local y nivel `TESTED` reflejado en `connect.py` y `docs/agents.md`.
- [x] Versión `1.2.0` coherente en paquete, `uv.lock`, instaladores, `server.json`, `CHANGELOG.md` y documentación.
- [x] `specs/roadmap.md` con las tareas de la fase 19 actualizadas al implementar.
- [x] Evidencia completa registrada en la tabla inferior.
- [ ] Cambios revisados por el usuario, que realiza el commit (y posteriormente la publicación de `1.2.0`).

## Evidencia

| Comprobación | Resultado | Fecha |
|---|---|---|
| `scripts/check.sh` | Verde (`uv sync --locked`, `ruff check .`, 1169 passed en árbol fuente y 1169 passed contra `imagehearth_mcp-1.2.0-py3-none-any.whl`) | 2026-12-28 |
| Prueba real con `agy` (`connect agy`, `agy mcp list`, imagen de prueba, `connect --remove agy`) | Verde (`connect agy` registró `imagehearth` vía `agy mcp add` e instaló `~/.gemini/config/skills/imagehearth/SKILL.md`; `agy --no-server -p` generó `/home/paco/Pictures/ImageHearth/e2f7c1fa5893.png` de 338 KB; `connect --remove agy` dejó `agy mcp list` vacío y eliminó la skill) | 2026-12-28 |
| Coexistencia `agy` + `gemini` y `doctor --json` | Verde (`doctor --json` reportó `status: ok` con `('gemini', 'imagehearth', True, False)` y `('agy', 'imagehearth', True, False)` simultáneos y skill `owned` de `agy`; al retirar `agy`, `gemini` permaneció intacto) | 2026-12-28 |
