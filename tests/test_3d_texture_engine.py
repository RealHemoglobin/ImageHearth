"""Fase 18: motor por etapas de texturizado 3D (MV-Adapter + SDXL 1.0 + LoRAs) y MCP `create_3d`."""

import asyncio
import hashlib
import threading
import time
from pathlib import Path
from unittest import mock

from PIL import Image

from imagehearth_mcp import server
from imagehearth_mcp.engine import config, gpu, jobs, mesh_router, state
from imagehearth_mcp.engine.status import get_status
from imagehearth_mcp.provisioner import manifest, models
from tests.harness import EngineTestCase, fbx_bytes, glb_bytes, obj_payloads


def call(coro):
    return asyncio.run(coro)


class MeshTextureEngineTests(EngineTestCase):
    def make_rgb_image(self, name="ref.png", size=(64, 64), color=(180, 70, 50)):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, color).save(path, format="PNG")
        return path

    def make_rgba_cutout(self, name="cutout.png", size=(64, 64)):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGBA", size, (0, 0, 0, 0))
        for x in range(16, 48):
            for y in range(16, 48):
                img.putpixel((x, y), (200, 90, 40, 255))
        img.save(path, format="PNG")
        return path

    def make_mesh_file(self, name="input_mesh.glb"):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        suffix = path.suffix.lower()
        if suffix == ".glb":
            path.write_bytes(glb_bytes())
        elif suffix == ".fbx":
            path.write_bytes(fbx_bytes())
        elif suffix == ".obj":
            obj_data, _ = obj_payloads(path.stem)
            path.write_bytes(obj_data)
        else:
            path.write_bytes(b"custom-bytes")
        return path

    def restrict_installed_weights(self, present_weight_names):
        allowed = set(present_weight_names)
        self.models_present.side_effect = lambda items, folder, extra=None: [
            models.ModelState(
                item,
                Path(folder) / item.dest,
                models.PRESENT if item.name in allowed else models.MISSING,
            )
            for item in items
        ]

    def install_lora_files(self, *lora_names):
        cat = manifest.load()
        loras_dir = self.comfy_dir / "models" / "loras"
        loras_dir.mkdir(parents=True, exist_ok=True)
        for name in lora_names:
            entry = cat.loras[name]
            (loras_dir / entry.lora_name).write_bytes(b"lora-weights")

    # ---- Pre-GPU validation (zero ComfyUI requests, zero LLM unloads)

    def test_pre_gpu_validation_rejects_invalid_texture_and_mesh_path_inputs(self):
        self.ollama.add("qwen2.5:14b")
        ref = self.make_rgb_image("style.png")
        mesh_glb = self.make_mesh_file("table.glb")
        bad_ext = self.make_mesh_file("table.stl")
        empty_glb = self.tmp / "empty.glb"
        empty_glb.write_bytes(b"")

        cases = [
            ({"prompt": "wooden", "texture": "yes"}, "texture must be a boolean"),
            ({"mesh_path": [str(mesh_glb)], "prompt": "wooden"}, "single 3D file path"),
            ({"mesh_path": str(self.tmp / "missing.glb"), "prompt": "wooden"}, "missing.glb"),
            ({"mesh_path": str(bad_ext), "prompt": "wooden"}, "Unsupported mesh_path format"),
            ({"mesh_path": str(empty_glb), "prompt": "wooden"}, "empty"),
            ({"mesh_path": str(mesh_glb)}, "Provide a prompt, a reference image"),
            (
                {"mesh_path": str(mesh_glb), "prompt": "wooden", "model": "triposg"},
                "model only applies when generating new 3D geometry",
            ),
            (
                {"mesh_path": str(mesh_glb), "prompt": "wooden", "quality_model": "sdxl"},
                "quality_model only applies to text-to-3D",
            ),
            (
                {"mesh_path": str(mesh_glb), "image_paths": [str(ref), str(ref)]},
                "single reference image",
            ),
            (
                {"mesh_path": str(mesh_glb), "prompt": "wooden", "loras": ["unknown-lora"]},
                "Unknown LoRA",
            ),
            (
                {
                    "mesh_path": str(mesh_glb),
                    "prompt": "wooden",
                    "loras": ["pixel-art", "anime-pop", "3d-render", "clay-animation"],
                },
                "At most 3 LoRAs",
            ),
        ]

        for kwargs, pattern in cases:
            with self.assertRaisesRegex((ValueError, FileNotFoundError), pattern):
                call(server.create_3d(**kwargs))

        # When texture_3d IS installed but a requested LoRA is missing on disk, names `--loras`.
        self.restrict_installed_weights(
            {"sdxl_base", "sdxl_offset_lora", "mvadapter_t2mv_sdxl", "mvadapter_i2mv_sdxl"}
        )
        with self.assertRaisesRegex(ValueError, r"LoRA 'pixel-art' is not installed"):
            call(server.create_3d(mesh_path=str(mesh_glb), prompt="wooden", loras=["pixel-art"]))

        # When 3D texturing weights are missing, both texture=True and mesh_path name `--3d-texture`.
        self.restrict_installed_weights(
            {
                "triposg",
                "triposg_image_encoder",
                "triposg_vae",
                "triposg_index",
                "triposg_fe_config",
                "triposg_ie_config",
                "triposg_sch_config",
                "triposg_tr_config",
                "triposg_vae_config",
                "birefnet",
            }
        )
        for kwargs in (
            {"image_paths": [str(ref)], "model": "triposg", "texture": True},
            {"mesh_path": str(mesh_glb), "prompt": "painted wood"},
        ):
            with self.assertRaisesRegex(ValueError, r"imagehearth-mcp setup --3d-texture"):
                call(server.create_3d(**kwargs))

        self.assertEqual(self.comfy.workflows, [])
        self.assertEqual(self.ollama.events, [])

    # ---- Flow 2: mesh_path texturing (t2mv & i2mv, up to 3 LoRAs, immutability, formats)

    def test_flow2_mesh_path_routes_t2mv_and_i2mv_chains_3_loras_and_preserves_input_bytes(self):
        self.install_lora_files("pixel-art", "anime-pop", "3d-render")
        opaque_ref = self.make_rgb_image("style_opaque.png")
        cutout_ref = self.make_rgba_cutout("style_cutout.png")

        # Works even when NO 2D models and NO 3D geometry generators are installed!
        self.restrict_installed_weights(
            {"sdxl_base", "sdxl_offset_lora", "mvadapter_t2mv_sdxl", "mvadapter_i2mv_sdxl"}
        )

        # 1. Text-only guide on .glb -> mvadapter_t2mv_sdxl + 3 chained LoraLoaders, exported as .fbx
        self.restrict_installed_weights(
            {
                "sdxl_base",
                "sdxl_offset_lora",
                "mvadapter_t2mv_sdxl",
                "mvadapter_i2mv_sdxl",
                "pixel-art",
                "anime-pop",
                "3d-render",
            }
        )
        src_glb = self.make_mesh_file("statue.glb")
        orig_sha = hashlib.sha256(src_glb.read_bytes()).hexdigest()
        orig_bytes = src_glb.read_bytes()

        with mock.patch.object(gpu, "total_mib", return_value=24564):
            out_t2mv = call(
                server.create_3d(
                    mesh_path=str(src_glb),
                    prompt="ancient mossy stone",
                    negative_prompt="blurry",
                    loras=["pixel-art", {"name": "anime-pop", "weight": 0.6}, "3d-render"],
                    format="fbx",
                )
            )

        out_fbx = Path(out_t2mv.splitlines()[0])
        self.assertTrue(out_fbx.is_file())
        self.assertEqual(out_fbx.parent, config.OUTPUT_DIR)
        self.assertEqual(out_fbx.suffix, ".fbx")
        self.assertNotEqual(out_fbx.resolve(), src_glb.resolve())
        self.assertEqual(src_glb.read_bytes(), orig_bytes)
        self.assertEqual(hashlib.sha256(src_glb.read_bytes()).hexdigest(), orig_sha)

        wf_t2mv = self.comfy.workflows[-1]
        self.assertNotIn("6", wf_t2mv)  # No LoadImage node in t2mv
        self.assertEqual(
            wf_t2mv["8"]["inputs"]["adapter_name"], "mvadapter_tg2mv_sdxl.safetensors"
        )
        self.assertEqual(wf_t2mv["8"]["inputs"]["uv_size"], 2048)
        self.assertEqual(wf_t2mv["8"]["inputs"]["model"], ["102", 0])
        self.assertEqual(wf_t2mv["3"]["inputs"]["clip"], ["102", 1])
        self.assertIn("pixel art", wf_t2mv["3"]["inputs"]["text"].lower())
        self.assertIn("blurry", wf_t2mv["4"]["inputs"]["text"])

        # 2. Image guide on .obj (opaque -> remove_bg=True; 8 GB VRAM -> uv_size=1024), exported as .obj
        src_obj = self.make_mesh_file("vase.obj")
        obj_bytes_before = src_obj.read_bytes()

        with mock.patch.object(gpu, "total_mib", return_value=8192):
            out_i2mv = call(
                server.create_3d(
                    mesh_path=str(src_obj),
                    image_paths=[str(opaque_ref)],
                    format="obj",
                )
            )

        out_obj = Path(out_i2mv.splitlines()[0])
        self.assertTrue(out_obj.is_file())
        self.assertTrue(out_obj.with_suffix(".mtl").is_file())
        self.assertEqual(src_obj.read_bytes(), obj_bytes_before)

        wf_i2mv = self.comfy.workflows[-1]
        self.assertEqual(
            wf_i2mv["8"]["inputs"]["adapter_name"], "mvadapter_ig2mv_sdxl.safetensors"
        )
        self.assertEqual(wf_i2mv["8"]["inputs"]["uv_size"], 1024)
        self.assertIs(wf_i2mv["7"]["inputs"]["remove_bg"], True)

        # 3. Image guide with RGBA cutout on .fbx -> remove_bg=False, exported as .glb
        src_fbx = self.make_mesh_file("helmet.fbx")
        fbx_bytes_before = src_fbx.read_bytes()
        out_cutout = call(
            server.create_3d(
                mesh_path=str(src_fbx),
                image_paths=[str(cutout_ref)],
                prompt="hand-painted bronze armor",
                format="glb",
            )
        )
        self.assertTrue(Path(out_cutout.splitlines()[0]).is_file())
        self.assertEqual(src_fbx.read_bytes(), fbx_bytes_before)
        self.assertIs(self.comfy.workflows[-1]["7"]["inputs"]["remove_bg"], False)

    # ---- Flow 1a: direct image-to-3D + MV-Adapter texturing (2 stages + POST /free)

    def test_flow1_direct_image_to_3d_plus_texture_runs_two_stages_with_free_and_lora(self):
        self.ollama.add("llama3.1:8b")
        self.install_lora_files("pixel-art")
        ref = self.make_rgb_image("wooden_chest.png")

        result = call(
            server.create_3d(
                image_paths=[str(ref)],
                prompt="retro pixel art wooden treasure chest",
                negative_prompt="blurry",
                model="triposg",
                texture=True,
                loras=["pixel-art"],
                format="glb",
            )
        )
        # No "ignores prompt" warning when texture=True uses prompt & negative_prompt!
        self.assertNotIn("WARNING:", result)
        final_glb = Path(result.splitlines()[0])
        self.assertTrue(final_glb.is_file())
        # Only the final output file is in OUTPUT_DIR (intermediate geometry GLB was cleaned up).
        self.assertEqual(list(config.OUTPUT_DIR.iterdir()), [final_glb])

        # Single LLM unload & reload across both stages.
        llm_ops = [e for e in self.ollama.events if e.startswith(("unload ", "load "))]
        self.assertEqual(llm_ops, ["unload llama3.1:8b", "load llama3.1:8b"])

        # Two ComfyUI workflows with POST /free between geometry and MV-Adapter painting.
        self.assertEqual(len(self.comfy.workflows), 2)
        post_events = [e for e in self.comfy.events if e in ("POST /prompt", "POST /free")]
        p1 = post_events.index("POST /prompt")
        p2 = post_events.index("POST /prompt", p1 + 1)
        self.assertIn("POST /free", post_events[p1 + 1 : p2])

        wf_paint = self.comfy.workflows[1]
        self.assertEqual(
            wf_paint["8"]["inputs"]["adapter_name"], "mvadapter_ig2mv_sdxl.safetensors"
        )
        self.assertEqual(wf_paint["8"]["inputs"]["model"], ["100", 0])

    # ---- Flow 1b: concatenated 3-stage text -> 2D (non-SDXL or SDXL) -> 3D -> MV-Adapter

    def test_flow1_concatenated_three_stages_supports_sdxl_loras_even_with_non_sdxl_2d_model(self):
        self.ollama.add("qwen2.5:14b")
        self.install_lora_files("pixel-art")

        result = call(
            server.create_3d(
                prompt="an enchanted emerald altar",
                quality_model="flux-dev",
                model="triposg",
                texture=True,
                loras=["pixel-art"],
                format="glb",
            )
        )
        lines = result.splitlines()
        final_mesh = Path(lines[0])
        self.assertTrue(lines[1].startswith("REFERENCE_IMAGE: "))
        ref_img = Path(lines[1].removeprefix("REFERENCE_IMAGE: "))
        self.assertTrue(final_mesh.is_file())
        self.assertTrue(ref_img.is_file())

        # Single LLM unload before Stage 1 and single reload after Stage 3!
        llm_ops = [e for e in self.ollama.events if e.startswith(("unload ", "load "))]
        self.assertEqual(llm_ops, ["unload qwen2.5:14b", "load qwen2.5:14b"])

        # 3 ComfyUI prompts with POST /free between 1->2 and between 2->3!
        self.assertEqual(len(self.comfy.workflows), 3)
        post_events = [e for e in self.comfy.events if e in ("POST /prompt", "POST /free")]
        p1 = post_events.index("POST /prompt")
        p2 = post_events.index("POST /prompt", p1 + 1)
        p3 = post_events.index("POST /prompt", p2 + 1)
        self.assertIn("POST /free", post_events[p1 + 1 : p2])
        self.assertIn("POST /free", post_events[p2 + 1 : p3])

        # Stage 1 (FLUX Dev) does NOT have LoraLoader, while Stage 3 (MV-Adapter SDXL) DOES!
        wf_2d, _wf_geom, wf_tex = self.comfy.workflows
        self.assertFalse(any(n.get("class_type") == "LoraLoader" for n in wf_2d.values()))
        self.assertEqual(wf_tex["100"]["class_type"], "LoraLoader")
        self.assertEqual(wf_tex["8"]["inputs"]["model"], ["100", 0])

    # ---- Cancellation between Stage 2 (3D geometry) and Stage 3 (MV-Adapter painting)

    def test_cancellation_during_stage_2_geometry_skips_stage_3_texturing_and_restores_llms(self):
        self.ollama.add("qwen2.5:7b")
        stage2_started = threading.Event()
        release_stage2 = threading.Event()

        def slow_on_geometry_stage(workflow):
            # Stage 2 has ImageHearthSave3D without ImageHearthMVAdapterTexture.
            has_save_3d = any(
                isinstance(n, dict) and n.get("class_type") == "ImageHearthSave3D"
                for n in workflow.values()
            )
            has_mv = any(
                isinstance(n, dict) and n.get("class_type") == "ImageHearthMVAdapterTexture"
                for n in workflow.values()
            )
            if has_save_3d and not has_mv:
                stage2_started.set()
                release_stage2.wait(5)

        self.comfy.on_prompt = slow_on_geometry_stage

        with mock.patch.object(config, "JOB_WAIT_SECONDS", 1.5):
            reply = call(
                server.create_3d(
                    prompt="a stone gargoyle",
                    model="triposg",
                    texture=True,
                )
            )

        self.assertTrue(reply.startswith("RUNNING: image job "))
        self.assertTrue(stage2_started.wait(5))
        latest_job = jobs.get("")
        self.assertEqual(latest_job.stage, mesh_router.STAGE_CONCAT_GEOM_2_3)

        cancel_msg = call(server.cancel_image_job(latest_job.id))
        self.assertIn("Cancelling", cancel_msg)
        release_stage2.set()

        deadline = time.monotonic() + 5
        while not latest_job.done.is_set() and time.monotonic() < deadline:
            time.sleep(0.05)

        final_reply = call(server.get_image_job(latest_job.id))
        self.assertIn("CANCELLED:", final_reply)
        # Stage 3 (MV-Adapter) was never submitted!
        self.assertEqual(len(self.comfy.workflows), 2)
        self.assertFalse(
            any(
                isinstance(n, dict) and n.get("class_type") == "ImageHearthMVAdapterTexture"
                for wf in self.comfy.workflows
                for n in wf.values()
            )
        )
        # No stray .glb files left in OUTPUT_DIR, and LLM was restored!
        self.assertEqual(list(config.OUTPUT_DIR.glob("*.glb")), [])
        llm_ops = [e for e in self.ollama.events if e.startswith(("unload ", "load "))]
        self.assertEqual(llm_ops, ["unload qwen2.5:7b", "load qwen2.5:7b"])

    # ---- Recovery & list_workflows discovery with and without high SDXL

    def test_recover_engine_and_list_workflows_expose_3d_texture_and_loras(self):
        self.install_lora_files("pixel-art")

        # 1. When high=sdxl IS installed, loras live on sdxl and 3d_texture sets supports_loras=True.
        listed_full = server.list_workflows()
        tex_item = next(i for i in listed_full if i["capability"] == "3d_texture")
        self.assertEqual(tex_item["model"], "mv-adapter")
        self.assertTrue(tex_item["supports_loras"])
        self.assertEqual(tex_item["guides"], ["text", "image"])
        self.assertNotIn("loras", tex_item)

        # 2. Simulate an interrupted 3D texturing session left on disk and verify recover_engine.
        self.ollama.loaded.clear()
        state.write(
            phase=state.RECOVERY_REQUIRED,
            run_id="run-tex-interrupted",
            models=[{"provider": "ollama", "name": "llama3.1:8b"}],
            prompt_id="prompt-99",
            reason="interrupted during 3D texturing stage",
        )

        st = get_status()
        self.assertEqual(st["imageengine"]["status"], "recovery_required")
        recovered = call(server.recover_engine())
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(recovered["restored"], ["llama3.1:8b"])
        self.assertIn("llama3.1:8b", self.ollama.loaded)
        self.assertIsNone(state.read())
