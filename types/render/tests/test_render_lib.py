import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from render_lib import DEFAULT_SAMPLES, EEVEE_REFUSED, ENVIRONMENT_MAX, MAX_FRAMES, InvalidParams, backend_label, check_args, eevee_engine_id, eevee_ready, eevee_text, encoding_line, engine_of, environment_line, ffmpeg_version, first_file_strip, first_refused_node, frame_name, frames, gpu_backend, gpu_settings, has_libx264, outputs_entry, outputs_json, preview_name, preview_size, probe_result, progress_line, refused_node, samples_for, script_args, timing_line, video_args, video_entry  # noqa: E402


class ScriptArgs(unittest.TestCase):
    def test_reads_the_arguments_after_the_double_dash(self):
        a = script_args(["blender", "-b", "--python", "render.py", "--", "--params", "p.json", "--scene", "s.blend", "--out", "o", "--ffmpeg", "f"])
        self.assertEqual((a.params, a.scene, a.out, a.ffmpeg), ("p.json", "s.blend", "o", "f"))

    def test_refuses_missing_arguments(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            script_args(["blender", "--", "--params", "p.json"])


class Frames(unittest.TestCase):
    def test_one_frame_by_default(self):
        self.assertEqual(frames({"frame_start": 7}), [7])

    def test_a_range(self):
        self.assertEqual(frames({"frame_start": 1, "frame_end": 3}), [1, 2, 3])

    def test_an_end_before_the_start_is_invalid(self):
        with self.assertRaises(InvalidParams):
            frames({"frame_start": 5, "frame_end": 4})

    def test_too_many_frames_are_invalid(self):
        self.assertEqual(MAX_FRAMES, 500)  # the worker's 1000-file output limit, two files per frame
        with self.assertRaises(InvalidParams):
            frames({"frame_start": 0, "frame_end": MAX_FRAMES})
        self.assertEqual(len(frames({"frame_start": 0, "frame_end": MAX_FRAMES - 1})), MAX_FRAMES)


class Names(unittest.TestCase):
    def test_frame_and_preview_names(self):
        self.assertEqual(frame_name(1, "png"), "frame_0001.png")
        self.assertEqual(frame_name(12345, "jpg"), "frame_12345.jpg")
        self.assertEqual(preview_name(1), "previews/frame_0001.jpg")


class PreviewSize(unittest.TestCase):
    def test_the_longer_side_becomes_1024_and_nothing_is_enlarged(self):
        self.assertEqual(preview_size(1920, 1080), (1024, 576))
        self.assertEqual(preview_size(1080, 1920), (576, 1024))
        self.assertEqual(preview_size(800, 600), (800, 600))
        self.assertEqual(preview_size(4000, 1), (1024, 1))


class OutputsAndProgress(unittest.TestCase):
    def test_outputs_entry(self):
        self.assertEqual(
            outputs_entry(1920, 1080, 3, 128, "previews/frame_0003.jpg", "cycles"),
            {"meta": {"frame": 3, "width": 1920, "height": 1080, "samples": 128, "engine": "cycles"}, "preview": "previews/frame_0003.jpg"},
        )

    def test_progress_line_is_the_workers_format(self):
        self.assertEqual(json.loads(progress_line(1, 4, 10)), {"progress": 0.25, "message": "frame 10 (1/4)"})


class RefusedNodes(unittest.TestCase):
    def test_osl_script_nodes_are_refused_in_any_mode(self):
        self.assertEqual(refused_node("ShaderNodeScript", "INTERNAL"), "OSL script node")
        self.assertEqual(refused_node("ShaderNodeScript", "EXTERNAL"), "OSL script node")

    def test_only_an_external_ies_texture_is_refused(self):
        self.assertEqual(refused_node("ShaderNodeTexIES", "EXTERNAL"), "external IES texture node")
        self.assertIsNone(refused_node("ShaderNodeTexIES", "INTERNAL"))

    def test_geometry_import_nodes_are_refused(self):
        for idname in ("GeometryNodeImportOBJ", "GeometryNodeImportPLY", "GeometryNodeImportSTL", "GeometryNodeImportCSV", "GeometryNodeImportText", "GeometryNodeImportVDB"):
            self.assertEqual(refused_node(idname, None), "geometry Import node")

    def test_ordinary_nodes_pass(self):
        for idname in ("ShaderNodeTexImage", "ShaderNodeBsdfPrincipled", "CompositorNodeOutputFile", "GeometryNodeMeshCube", "NodeGroupInput"):
            self.assertIsNone(refused_node(idname, None))

    def test_the_first_refused_node_of_a_tree(self):
        self.assertIsNone(first_refused_node([]))
        self.assertIsNone(first_refused_node([("ShaderNodeTexIES", "INTERNAL"), ("ShaderNodeOutputMaterial", None)]))
        self.assertEqual(
            first_refused_node([("ShaderNodeBsdfDiffuse", None), ("GeometryNodeImportOBJ", None), ("ShaderNodeScript", "INTERNAL")]),
            "geometry Import node",
        )


class FileStrips(unittest.TestCase):
    def test_image_movie_and_sound_strips_read_files(self):
        self.assertEqual(first_file_strip(["SCENE", "MOVIE", "IMAGE"]), "movie")
        self.assertEqual(first_file_strip(["IMAGE"]), "image")
        self.assertEqual(first_file_strip(["SOUND"]), "sound")

    def test_other_strips_pass(self):
        self.assertIsNone(first_file_strip([]))
        self.assertIsNone(first_file_strip(["SCENE", "COLOR", "TEXT", "META", "CROSS"]))


class EnvironmentLine(unittest.TestCase):
    def test_blender_version_device_and_gpus(self):
        self.assertEqual(environment_line("5.2.2 LTS", "OPTIX", ["Fake GPU", "Other GPU"]),
                         "fornax-environment: Blender 5.2.2 LTS, Cycles on OPTIX (Fake GPU, Other GPU)")


class GpuSettings(unittest.TestCase):
    def test_denoising_on_the_gpu_and_persistent_data(self):
        scene = SimpleNamespace(cycles=SimpleNamespace(use_denoising=True, denoising_use_gpu=False), render=SimpleNamespace(use_persistent_data=False))
        self.assertEqual(gpu_settings(scene), ["denoising on the GPU", "persistent data"])
        self.assertTrue(scene.cycles.denoising_use_gpu)
        self.assertTrue(scene.render.use_persistent_data)

    def test_a_scene_with_denoising_off_says_so(self):
        # Deferred 0.14.2: the setting is made either way, but the log says what the render does.
        scene = SimpleNamespace(cycles=SimpleNamespace(use_denoising=False, denoising_use_gpu=False), render=SimpleNamespace(use_persistent_data=False))
        self.assertEqual(gpu_settings(scene), ["denoising off", "persistent data"])
        self.assertTrue(scene.cycles.denoising_use_gpu)

    def test_a_blender_without_gpu_denoising_still_keeps_persistent_data(self):
        scene = SimpleNamespace(cycles=SimpleNamespace(), render=SimpleNamespace(use_persistent_data=False))
        self.assertEqual(gpu_settings(scene), ["persistent data"])
        self.assertFalse(hasattr(scene.cycles, "denoising_use_gpu"))
        self.assertTrue(scene.render.use_persistent_data)


class Video(unittest.TestCase):
    def test_a_video_needs_at_least_two_frames(self):
        with self.assertRaisesRegex(InvalidParams, "a video needs at least 2 frames: set frame_end"):
            frames({"frame_start": 1, "video": True})
        self.assertEqual(frames({"frame_start": 1, "frame_end": 2, "video": True}), [1, 2])

    def test_with_video_at_most_499_frames(self):
        # 499 frames + 499 previews + video.mp4 = 999 files; the worker takes at most 1000.
        self.assertEqual(len(frames({"frame_start": 1, "frame_end": 499, "video": True})), 499)
        with self.assertRaisesRegex(InvalidParams, "with video, at most 499 frames per job"):
            frames({"frame_start": 1, "frame_end": 500, "video": True})
        self.assertEqual(len(frames({"frame_start": 1, "frame_end": 500})), 500)

    def test_video_args(self):
        out = os.path.join("o", "out")
        self.assertEqual(video_args("ffmpeg", out, 7, "png", 30, 20), [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-framerate", "30", "-start_number", "7", "-i", os.path.join(out, "frame_%04d.png"),
            "-vf", "premultiply=inplace=1,pad=ceil(iw/2)*2:ceil(ih/2)*2,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,"
                   "setparams=color_primaries=bt709:color_trc=iec61966-2-1:colorspace=bt709:range=tv",
            "-c:v", "libx264", "-crf", "20", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", os.path.join(out, "video.mp4"),
        ])

    def test_a_percent_sign_in_the_data_path_is_escaped_in_the_input_pattern_only(self):
        # ffmpeg reads the -i pattern's "%04d"; a '%' of the worker's folder would be taken for a pattern too.
        out = os.path.join("var", "lib", "fornax-test 100%", "jobs", "a%d")
        args = video_args("ffmpeg", out, 1, "png", 24, 18)
        self.assertEqual(args[args.index("-i") + 1],
                         os.path.join("var", "lib", "fornax-test 100%%", "jobs", "a%%d", "frame_%04d.png"))
        self.assertEqual(args[-1], os.path.join(out, "video.mp4"))  # an output file name is not a pattern

    def test_png_frames_are_premultiplied_and_jpg_frames_have_no_alpha(self):
        # Blender writes PNG with straight alpha: without premultiplying, a 25 % white edge would come out full white.
        jpg = video_args("ffmpeg", "o", 1, "jpg", 24, 18)
        self.assertIn(os.path.join("o", "frame_%04d.jpg"), jpg)
        self.assertTrue(jpg[jpg.index("-vf") + 1].startswith("pad="))
        png = video_args("ffmpeg", "o", 1, "png", 24, 18)
        self.assertTrue(png[png.index("-vf") + 1].startswith("premultiply=inplace=1,pad="))

    def test_video_entry_has_even_sizes_and_no_preview(self):
        self.assertEqual(video_entry(24, 48, 18, 1081, 2339), {"meta": {"fps": 24, "frames": 48, "crf": 18, "width": 1082, "height": 2340}})

    def test_outputs_json_lists_the_video_first_then_the_frames_in_order(self):
        frames_ = {"frame_0001.png": {"meta": {"frame": 1}}, "frame_0002.png": {"meta": {"frame": 2}}}
        video = video_entry(24, 2, 18, 4, 4)
        self.assertEqual(list(outputs_json(frames_, video)), ["video.mp4", "frame_0001.png", "frame_0002.png"])
        self.assertEqual(outputs_json(frames_, video)["video.mp4"], video)
        self.assertEqual(list(outputs_json(frames_, None)), ["frame_0001.png", "frame_0002.png"])

    def test_encoding_line(self):
        self.assertEqual(json.loads(encoding_line()), {"progress": 1.0, "message": "encoding the video"})


class FfmpegCheck(unittest.TestCase):
    def test_check_args(self):
        self.assertEqual(check_args(["blender", "-b", "--python", "check.py", "--", "--ffmpeg", "f"]).ffmpeg, "f")

    def test_version_and_libx264(self):
        self.assertEqual(ffmpeg_version("ffmpeg version 9.0.2-example Copyright (c) 2000-2026\nbuilt with gcc"), "9.0.2-example")
        self.assertIsNone(ffmpeg_version("not ffmpeg"))
        encoders = "Encoders:\n V..... = Video\n ------\n V....D libx264              libx264 H.264 / AVC\n V....D libx265  x265"
        self.assertTrue(has_libx264(encoders))
        self.assertFalse(has_libx264("Encoders:\n V....D libx265  x265\n V....D libx264rgb  x"))

    def test_environment_line_with_ffmpeg(self):
        self.assertEqual(environment_line("5.2.2 LTS", "OPTIX", ["Fake GPU"], "9.0.2"),
                         "fornax-environment: Blender 5.2.2 LTS, Cycles on OPTIX (Fake GPU); ffmpeg 9.0.2")


class Engine(unittest.TestCase):
    def test_eevee_engine_id_in_5x_and_4x(self):
        self.assertEqual(eevee_engine_id(["BLENDER_EEVEE", "BLENDER_WORKBENCH", "CYCLES"]), "BLENDER_EEVEE")
        self.assertEqual(eevee_engine_id(["BLENDER_WORKBENCH", "BLENDER_EEVEE_NEXT"]), "BLENDER_EEVEE_NEXT")
        self.assertIsNone(eevee_engine_id(["BLENDER_WORKBENCH", "CYCLES"]))

    def test_engine_of_params_as_the_server_fills_them(self):
        self.assertEqual(engine_of({"frame_start": 1, "engine": "cycles"}), "cycles")
        self.assertEqual(engine_of({"frame_start": 1, "engine": "eevee"}), "eevee")
        self.assertEqual(engine_of({"frame_start": 1}), "cycles")  # a v2 job file

    def test_an_unknown_engine_is_invalid_not_eevee(self):
        for engine in ("workbench", "BLENDER_EEVEE", "Cycles", ""):
            with self.subTest(engine=engine), self.assertRaises(InvalidParams) as caught:
                engine_of({"frame_start": 1, "engine": engine})
            self.assertEqual(str(caught.exception), "engine must be cycles or eevee")

    def test_samples_for(self):
        self.assertEqual(DEFAULT_SAMPLES, {"cycles": 128, "eevee": 64})
        self.assertEqual(samples_for({"engine": "cycles"}), 128)
        self.assertEqual(samples_for({"engine": "eevee"}), 64)
        self.assertEqual(samples_for({}), 128)
        self.assertEqual(samples_for({"engine": "eevee", "samples": 16}), 16)
        self.assertEqual(samples_for({"engine": "cycles", "samples": 512}), 512)

    def test_timing_line(self):
        self.assertEqual(timing_line("eevee", 150, 98.24), "render: 150 frame(s) with Eevee in 98.2 s (0.65 s per frame)")
        self.assertEqual(timing_line("cycles", 1, 3.75), "render: 1 frame(s) with Cycles in 3.8 s (3.75 s per frame)")
        self.assertEqual(timing_line("cycles", 0, 0.0), "render: 0 frame(s) with Cycles in 0.0 s (0.00 s per frame)")

    def test_a_blender_without_eevee_is_refused_before_the_probe(self):
        probed = []

        def probe():
            probed.append(True)
            return "OPENGL", None
        self.assertEqual(eevee_ready(["BLENDER_WORKBENCH", "CYCLES"], probe), (None, None, "this Blender has no Eevee"))
        self.assertEqual(probed, [])  # the probe costs a Blender of its own
        self.assertEqual(eevee_ready(["BLENDER_EEVEE", "CYCLES"], probe), ("BLENDER_EEVEE", "OPENGL", None))
        self.assertEqual(probed, [True])

    def test_a_failing_probe_gives_its_reason(self):
        self.assertEqual(eevee_ready(["BLENDER_EEVEE_NEXT"], lambda: (None, "the test render gave no result")),
                         (None, None, "the test render gave no result"))

    def test_the_refusal_names_the_way_out(self):
        self.assertEqual(EEVEE_REFUSED, 'Eevee does not work on this worker (list_job_types says "Eevee unavailable"); use engine cycles')


class EeveeEnvironment(unittest.TestCase):
    def test_backend_labels(self):
        self.assertEqual([backend_label(b) for b in ("OPENGL", "VULKAN", "METAL", "OTHER")], ["OpenGL", "Vulkan", "Metal", "OTHER"])

    def test_eevee_text(self):
        self.assertEqual(eevee_text("OPENGL"), "Eevee on OpenGL")
        self.assertEqual(eevee_text(None), "Eevee unavailable")

    def test_a_backend_query_that_fails_after_a_good_render_still_means_eevee_works(self):
        def refuses():
            raise SystemError("GPU functions for drawing requires the gpu module to be initialized")
        self.assertEqual(gpu_backend(lambda: "VULKAN"), "VULKAN")
        self.assertEqual(gpu_backend(refuses), "UNKNOWN")
        self.assertEqual(gpu_backend(lambda: ""), "UNKNOWN")
        self.assertEqual(eevee_text(gpu_backend(refuses)), "Eevee on an unknown GPU backend")

    def test_probe_result_takes_the_last_line(self):
        self.assertEqual(probe_result("Blender 5.2.2\nfornax-eevee: VULKAN\n  fornax-eevee: OPENGL  \nSaved: x"), "OPENGL")
        self.assertIsNone(probe_result("Blender 5.2.2\nSaved: x"))
        self.assertIsNone(probe_result("fornax-eevee: "))
        self.assertIsNone(probe_result(""))

    def test_environment_line_with_eevee(self):
        self.assertEqual(environment_line("5.2.2 LTS", "OPTIX", ["Fake GPU"], "9.0.2", "Eevee on OpenGL"),
                         "fornax-environment: Blender 5.2.2 LTS, Cycles on OPTIX (Fake GPU); ffmpeg 9.0.2; Eevee on OpenGL")
        self.assertEqual(environment_line("5.2.2 LTS", "OPTIX", ["Fake GPU"], "9.0.2", "Eevee unavailable"),
                         "fornax-environment: Blender 5.2.2 LTS, Cycles on OPTIX (Fake GPU); ffmpeg 9.0.2; Eevee unavailable")

    def test_a_long_gpu_list_is_shortened_eevee_stays(self):
        names = [f"Example Vendor Graphics Card Number {i} With A Long Name" for i in range(6)]
        line = environment_line("5.2.2 LTS", "OPTIX", names, "9.0.2-full_build-example", "Eevee unavailable")
        text = line[len("fornax-environment: "):]
        self.assertEqual(len(text), ENVIRONMENT_MAX)
        self.assertTrue(text.startswith("Blender 5.2.2 LTS, Cycles on OPTIX (Example Vendor"))
        self.assertTrue(text.endswith("...); ffmpeg 9.0.2-full_build-example; Eevee unavailable"))

    def test_a_short_line_is_not_touched(self):
        line = environment_line("5.2.2 LTS", "OPTIX", ["Fake GPU"], "9.0.2", "Eevee on OpenGL")
        self.assertNotIn("...", line)


if __name__ == "__main__":
    unittest.main()
