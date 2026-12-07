# render

Renders frames of a `.blend` scene with Blender on the GPU: Cycles (default) or Eevee (parameter `engine`). Every
frame is an output; the pack makes a JPEG preview of each (at most 1024 px), which `get_output` and the result page
show.

## What you need

- [Blender](https://www.blender.org/download/) 4.2 or newer, and a GPU Cycles can use (NVIDIA: OptiX or CUDA; AMD: HIP;
  Intel: oneAPI; Apple: Metal).
- For Eevee: a GPU with OpenGL 4.3 or Vulkan, and on Windows a worker that runs in a signed-in user's session (the
  tray or a terminal). A worker running as a service without a desktop has no Eevee; Cycles still works. The check
  renders one small Eevee frame: `environment` says `Eevee on OpenGL` (or Vulkan) or `Eevee unavailable`, and
  `fornax doctor render` gives the reason.
- Its path in `worker.yaml`. On Windows give `blender.exe` itself, not `blender-launcher.exe`: the launcher starts
  Blender and ends at once, so the worker could neither follow nor stop the render.
- ffmpeg with the libx264 encoder, for `video` (the same `tools.ffmpeg` as tts); `fornax doctor render` says when it
  is missing.

      tools:
        blender: C:\Program Files\Blender Foundation\Blender 4.5\blender.exe     # Linux: /usr/bin/blender
        ffmpeg: C:\ffmpeg\bin\ffmpeg.exe                                          # Linux: /usr/bin/ffmpeg

On Linux, Eevee needs a GPU context too. A worker running as a system service has no display: Blender then needs a
GPU driver with EGL, or a display it can open (an X server, a virtual one too). Without either, the check says
`Eevee unavailable` and `fornax doctor render` gives the reason; Cycles needs neither.

## Install

    fornax types install render
    fornax doctor render

There is no setup step: the pack only checks Blender's version, the GPU and ffmpeg, and tries Eevee.

## Safety

Blender always runs with `--disable-autoexec` (scripts and drivers inside the scene never run) and
`--factory-startup` (no add-ons or startup files of this PC). `render.py` refuses to render anything but the input
file itself.

Scenes must be self-contained: pack external data (File > External Data > Pack Resources) before submitting. A scene
is refused as invalid input, before anything renders, when it still uses an unpacked external file (image, linked
library, movie clip, sound, volume, cache file or font), has image, movie or sound strips in its video sequencer, or
has a node that runs code or reads a file by path: an OSL script node, an IES texture in external mode, or a geometry
Import node (OBJ, PLY, STL, CSV, Text, VDB). Freestyle in Python scripting mode is refused too. Before rendering, File
Output nodes of the compositor are muted, and in every scene the sequencer and Cycles' Open Shading Language are
switched off, so a scene cannot read files of this PC, write outside the job's output folder or run its own code.

## Parameters

`engine` (`cycles` or `eevee`, default `cycles`), `frame_start` (required), `frame_end` (default `frame_start`),
`samples` (default 128 with Cycles, 64 with Eevee), `format` (`png` or `jpg`).
`video` (default `false`: also `video.mp4`, H.264), `fps` (default 24), `crf` (default 18). With video, at most 499
frames and at least 2.
At most 500 frames per job; split a long animation into several jobs with the same `group`.
An Eevee job on a worker whose `environment` says `Eevee unavailable` fails at once (invalid input) and tells to use
`cycles`. The log ends with the time per frame of either engine.

## Smoke test

    blender -b --factory-startup --python scripts/make_test_scene.py -- test.blend

makes a small three-frame scene to submit as a job.

    blender -b --factory-startup --python scripts/make_test_scene.py -- motion.blend --motion

makes a 150-frame logo intro (1080p, 30 fps) to compare both engines.
