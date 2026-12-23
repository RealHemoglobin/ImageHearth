"""Motor 3D y herramienta MCP `create_3d`: validación previa, alfa/BiRefNet, formatos, concatenado y jobs."""

import asyncio
import json
import threading
import time
from pathlib import Path
from unittest import mock

from PIL import Image

from imagehearth_mcp import server
from imagehearth_mcp.engine import config, jobs, mesh_router, state
from imagehearth_mcp.engine.status import get_status
from imagehearth_mcp.provisioner import manifest, models
from imagehearth_mcp.provisioner.install_manifest import InstallManifest
from tests.harness import EngineTestCase


def call(coro):
    return asyncio.run(coro)


class MeshEngineTests(EngineTestCase):
    def make_rgb_image(self, name="opaque.png", size=(64, 64), color=(180, 70, 50)):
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

    def make_opaque_rgba_image(self, name="opaque_rgba.png", size=(64, 64)):
        path = self.tmp / name
        Image.new("RGBA", size, (100, 120, 140, 255)).save(path, format="PNG")
        return path

    def restrict_installed_weights(self, present_weight_names):
        """Override `models.inspect` so only `present_weight_names` exist on disk."""
        allowed = set(present_weight_names)
        self.models_present.side_effect = lambda items, folder, extra=None: [
            models.ModelState(
                item,
                Path(folder) / item.dest,
                models.PRESENT if item.name in allowed else models.MISSING,
            )
            for item in items
        ]

    def record_models(self, models_map, defaults_map):
        records = InstallManifest(config.INSTALL_MANIFEST)
        records.mode = "managed"
        records.comfy_dir = str(self.comfy_dir)
        records.models = models_map
        records.defaults = defaults_map
        records.save()

    # ---- Pre-GPU validation (neither ComfyUI nor Ollama touched)

    def test_pre_gpu_validation_rejects_bad_inputs_without_touching_gpu_or_llms(self):
        self.ollama.add("qwen2.5:14b")
        ref = self.make_rgb_image("obj.png")
        corrupt = self.tmp / "corrupt.png"
        corrupt.write_bytes(b"not-an-image")

        cases = [
            ({"prompt": "", "image_paths": None}, "Provide either image_paths"),
            ({"prompt": "   ", "image_paths": []}, "Provide either image_paths"),
            ({"prompt": ["a chair", "a lamp"]}, "one 3D model per call"),
            ({"image_paths": str(ref)}, "must be a list"),
            ({"image_paths": [str(self.tmp / "missing.png")]}, "missing.png"),
            ({"image_paths": [str(corrupt)]}, "Invalid image"),
            ({"image_paths": [str(ref)], "format": "stl"}, "glb, obj, fbx"),
            (
                {"image_paths": [str(ref), str(ref)], "model": "sf3d"},
                r"only accepts a single reference image.*trellis-2 \(up to 4 views\)",
            ),
            (
                {"image_paths": [str(ref)] * 5, "model": "trellis-2"},
                "at most 4 reference views",
            ),
            (
                {"image_paths": [str(ref)], "loras": ["pixel-art"]},
                "only apply to text-to-3D",
            ),
            (
                {"image_paths": [str(ref)], "quality_model": "sdxl"},
                "only applies to text-to-3D",
            ),
            (
                {"prompt": "a chest", "quality_model": "flux-dev", "loras": ["pixel-art"]},
                "SDXL 1.0",
            ),
            ({"image_paths": [str(ref)], "model": "unknown-3d"}, "Unknown model 'unknown-3d'"),
        ]

        for kwargs, pattern in cases:
            with self.assertRaisesRegex((ValueError, FileNotFoundError), pattern):
                mesh_router.create_3d(**kwargs)

        self.assertEqual(self.comfy.workflows, [])
        self.assertEqual(self.ollama.events, [])

    def test_missing_3d_or_quality_models_give_actionable_setup_commands(self):
        ref = self.make_rgb_image("chair.png")

        # Only 2D installed, zero 3D models.
        self.restrict_installed_weights({"sdxl_turbo", "sdxl_base", "sdxl_offset_lora"})
        with self.assertRaisesRegex(ValueError, r"setup --only-3d"):
            mesh_router.create_3d(image_paths=[str(ref)])

        # Only 3D installed (--only-3d): direct image_paths succeeds, text-to-3D explains quality setup!
        self.restrict_installed_weights({"sf3d", "birefnet"})
        self.record_models({"3d": [{"model": "sf3d", "precision": "fp16"}]}, {"3d": "sf3d"})

        with self.assertRaisesRegex(ValueError, r"setup --profile quality"):
            mesh_router.create_3d(prompt="a marble statue")

        self.assertEqual(self.comfy.workflows, [])

        direct_out = mesh_router.create_3d(image_paths=[str(ref)], model="sf3d")
        self.assertTrue(Path(direct_out.splitlines()[0]).is_file())

    # ---- Alpha detection & BiRefNet switch

    def test_alpha_detection_toggles_birefnet_switch(self):
        opaque = self.make_rgb_image("photo.png")
        opaque_rgba = self.make_opaque_rgba_image("full_alpha.png")
        cutout = self.make_rgba_cutout("transparent.png")

        self.assertFalse(mesh_router.has_useful_alpha(opaque))
        self.assertFalse(mesh_router.has_useful_alpha(opaque_rgba))
        self.assertTrue(mesh_router.has_useful_alpha(cutout))

        mesh_router.create_3d(image_paths=[str(opaque)], model="sf3d")
        mesh_router.create_3d(image_paths=[str(cutout)], model="sf3d")

        self.assertIs(self.comfy.workflows[0]["5"]["inputs"]["switch"], True)
        self.assertIs(self.comfy.workflows[1]["5"]["inputs"]["switch"], False)

    # ---- Formats (glb, obj + companions, fbx), multiview & Pixal3D license warning

    def test_direct_exports_glb_fbx_and_obj_with_renamed_companions_and_cleanup(self):
        ref = self.make_rgba_cutout("vase.png")

        for fmt in ("glb", "fbx", "obj"):
            out = mesh_router.create_3d(image_paths=[str(ref)], model="sf3d", format=fmt)
            main_path = Path(out.splitlines()[0])
            self.assertEqual(main_path.parent, config.OUTPUT_DIR)
            self.assertEqual(main_path.suffix, f".{fmt}")
            self.assertTrue(main_path.is_file())

            if fmt == "obj":
                mtl_path = main_path.with_suffix(".mtl")
                tex_path = main_path.with_name(f"{main_path.stem}_base_color.png")
                self.assertTrue(mtl_path.is_file())
                self.assertTrue(tex_path.is_file())
                self.assertIn(f"mtllib {mtl_path.name}", main_path.read_text(encoding="utf-8"))
                self.assertIn(f"map_Kd {tex_path.name}", mtl_path.read_text(encoding="utf-8"))

        # Temporary ComfyUI input and output copies are cleaned up.
        comfy_out_sub = self.comfy_dir / "output" / config.COMFY_SUBFOLDER
        if comfy_out_sub.exists():
            self.assertEqual(list(comfy_out_sub.iterdir()), [])
        comfy_in_sub = self.comfy_dir / "input" / config.COMFY_SUBFOLDER
        if comfy_in_sub.exists():
            self.assertEqual(list(comfy_in_sub.iterdir()), [])

    def test_multiview_trellis2_wires_conditioning_combine_and_pixal3d_warns_license(self):
        v1 = self.make_rgb_image("front.png")
        v2 = self.make_rgba_cutout("side.png")
        v3 = self.make_rgb_image("back.png")

        out_mv = mesh_router.create_3d(
            image_paths=[str(v1), str(v2), str(v3)],
            model="trellis-2",
            format="glb",
        )
        self.assertTrue(Path(out_mv.splitlines()[0]).is_file())
        wf = self.comfy.workflows[-1]
        self.assertEqual(wf["mv2_sw"]["inputs"]["switch"], False)
        self.assertEqual(wf["mv3_sw"]["inputs"]["switch"], True)
        self.assertEqual(wf["16"]["inputs"]["positive"], ["mv3_pos", 0])
        self.assertEqual(wf["20"]["inputs"]["positive"], ["mv3_pos", 0])

        out_pixal = mesh_router.create_3d(image_paths=[str(v1)], model="pixal3d", format="glb")
        self.assertIn("WARNING: NON-COMMERCIAL / RESEARCH ONLY", out_pixal)

    # ---- Concatenated Text -> 2D (SDXL + LoRA) -> /free -> 3D in a single session

    def test_concatenated_text_to_3d_runs_single_llm_session_frames_prompt_and_frees_vram(self):
        self.ollama.add("llama3.1:8b")
        lora_entry = next(iter(manifest.load().loras.values()))

        result = call(
            server.create_3d(
                prompt="a wooden treasure chest",
                model="sf3d",
                format="glb",
                quality_model="sdxl",
                loras=[lora_entry.name],
                negative_prompt="rusty",
            )
        )
        # create_3d returns plain text paths (no Image attachment).
        self.assertIsInstance(result, str)
        lines = result.splitlines()
        mesh_path = Path(lines[0])
        self.assertTrue(lines[1].startswith("REFERENCE_IMAGE: "))
        ref_path = Path(lines[1].removeprefix("REFERENCE_IMAGE: "))
        self.assertTrue(mesh_path.is_file())
        self.assertTrue(ref_path.is_file())
        self.assertEqual(mesh_path.parent, config.OUTPUT_DIR)
        self.assertEqual(ref_path.parent, config.OUTPUT_DIR)

        # Single LLM unload before 2D and single reload after 3D.
        llm_ops = [e for e in self.ollama.events if e.startswith(("unload ", "load "))]
        self.assertEqual(llm_ops, ["unload llama3.1:8b", "load llama3.1:8b"])

        # Two ComfyUI prompts with an intermediate POST /free between them!
        self.assertEqual(len(self.comfy.workflows), 2)
        post_events = [e for e in self.comfy.events if e in ("POST /prompt", "POST /free")]
        first_prompt = post_events.index("POST /prompt")
        second_prompt = post_events.index("POST /prompt", first_prompt + 1)
        self.assertIn("POST /free", post_events[first_prompt + 1 : second_prompt])

        # Stage 1 workflow has 3D volumetric framing cues, negative cues, and LoraLoader.
        wf_2d = self.comfy.workflows[0]
        raw_2d = json.dumps(wf_2d)
        self.assertIn("single complete isolated 3D object", raw_2d)
        self.assertIn("rusty", raw_2d)
        self.assertIn("LoraLoader", raw_2d)

    # ---- Long jobs, stage reporting, cancellation after stage 1, and recovery

    def test_long_3d_job_stages_and_cancellation_after_stage_1_skips_stage_2(self):
        self.ollama.add("qwen2.5:7b")
        stage1_started = threading.Event()
        release_stage1 = threading.Event()

        def slow_on_first_prompt(workflow):
            if any(n.get("class_type") == "SaveImage" for n in workflow.values()):
                stage1_started.set()
                release_stage1.wait(5)

        self.comfy.on_prompt = slow_on_first_prompt

        with mock.patch.object(config, "JOB_WAIT_SECONDS", 0.15):
            reply = call(
                server.create_3d(
                    prompt="a ceramic teapot",
                    model="sf3d",
                    quality_model="sdxl",
                )
            )

        self.assertTrue(reply.startswith("RUNNING: image job "))
        self.assertIn("Generating reference image (1/2)", reply)
        self.assertIn("do not call create_3d again", reply)
        job_id = reply.split()[3]
        self.assertTrue(stage1_started.wait(3))

        # Cancel while in stage 1 -> stage 2 MUST NOT run, and Ollama MUST be restored!
        cancel_thread = threading.Thread(target=lambda: call(server.cancel_image_job(job_id)))
        cancel_thread.start()
        time.sleep(0.05)
        release_stage1.set()
        cancel_thread.join(5)

        job = jobs.get(job_id)
        self.assertTrue(job.done.wait(5))
        self.assertEqual(job.status, jobs.CANCELLED)
        self.assertEqual(len(self.comfy.workflows), 1)
        self.assertIn("qwen2.5:7b", self.ollama.loaded)
        self.assertIsNone(state.read())

    def test_recover_engine_recovers_interrupted_3d_session_and_list_workflows_describes_3d(self):
        self.record_models(
            {
                "3d": [
                    {"model": "trellis-2", "precision": "int8"},
                    {"model": "pixal3d", "precision": "int8"},
                ]
            },
            {"3d": "trellis-2"},
        )
        listed = server.list_workflows()
        entries_3d = [m for m in listed if m.get("capability") == "3d"]
        by_name = {m["model"]: m for m in entries_3d}
        self.assertIn("trellis-2", by_name)
        self.assertTrue(by_name["trellis-2"]["default"])
        self.assertTrue(by_name["trellis-2"]["multiview"])
        self.assertEqual(by_name["trellis-2"]["max_references"], 4)
        self.assertEqual(by_name["trellis-2"]["output_type"], "pbr")
        self.assertEqual(by_name["trellis-2"]["formats"], ["glb", "obj", "fbx"])
        self.assertFalse(by_name["pixal3d"]["commercial_use"])
        self.assertIn("NON-COMMERCIAL", by_name["pixal3d"]["license_notice"])

        # Simulate an interrupted 3D session left on disk.
        state.write(
            phase=state.RECOVERY_REQUIRED,
            run_id="deadbeef1234",
            models=[{"provider": "ollama", "name": "qwen2.5:7b"}],
            prompt_id=None,
            reason="interrupted during 3D stage",
        )
        st = get_status()
        self.assertEqual(st["imageengine"]["status"], "recovery_required")

        recovered = call(server.recover_engine())
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(recovered["restored"], ["qwen2.5:7b"])
        self.assertIn("qwen2.5:7b", self.ollama.loaded)
        self.assertIsNone(state.read())
