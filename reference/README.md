# Projects that shaped Video Composer

Thanks to the editors, developers and maintainers who shared their work. Before building Video Composer, we wanted to answer three questions. How do you keep a whole moment in a short cut? How do you find it in hours of footage? And how can someone change the result in a desktop editor?

## What we reviewed

The file links below point to the 13 repository snapshots recorded on December 25, 2026. We read selected files, including editing guides, source code and tests. We did not install the third-party skills or run their scripts. The local tests used installed copies of OpenShot, FFmpeg and ffprobe with synthetic footage.

### Editing a story

| Project | Files reviewed | What we learned or compared |
| --- | --- | --- |
| [denyakortunov/family-travel-editor](https://github.com/denyakortunov/family-travel-editor) | [Story](https://github.com/denyakortunov/family-travel-editor/blob/ae4063a79f273173da222225e8dc55eb44ea1d9a/skills/family-travel-editor/references/story.md) · [Camera motion](https://github.com/denyakortunov/family-travel-editor/blob/ae4063a79f273173da222225e8dc55eb44ea1d9a/skills/family-travel-editor/references/camera-motion.md) · [Preservation](https://github.com/denyakortunov/family-travel-editor/blob/ae4063a79f273173da222225e8dc55eb44ea1d9a/skills/family-travel-editor/references/preservation.md) | Keep the setup, action and reaction together. A deliberate pan can tell the story. Protect the parts of an edit a person already likes. |
| [kmilo93sd/agent-video-editor](https://github.com/kmilo93sd/agent-video-editor) | [Vlog recipe](https://github.com/kmilo93sd/agent-video-editor/blob/8e32c0aff64c445ef1e2b87bc04408a34d68c973/skills/editing-videos/recipes/vlog.md) | Use a wide shot to establish the place, move in for the action and let the movement finish before cutting. |
| [EditAtlas/skills](https://github.com/EditAtlas/skills) | [Media picker](https://github.com/EditAtlas/skills/blob/e14eb35bf1f165e7b49c4239345d275394dbaa41/skills/media-picker/SKILL.md) · [Video check](https://github.com/EditAtlas/skills/blob/e14eb35bf1f165e7b49c4239345d275394dbaa41/skills/video-check/SKILL.md) · [Editable export](https://github.com/EditAtlas/skills/blob/e14eb35bf1f165e7b49c4239345d275394dbaa41/skills/editable-export/SKILL.md) | Compare similar shots for stability and repetition. Inspect cuts for black frames, freezes and unexpected silence. |
| [natyang1234/auto-edit-video-skill](https://github.com/natyang1234/auto-edit-video-skill) | [Revision tests](https://github.com/natyang1234/auto-edit-video-skill/blob/e4f7f746e4fd7a1aa63056e10f72fab58b7ef861/skills/auto-edit-video/tests/test_revision_history.py) · [Export tests](https://github.com/natyang1234/auto-edit-video-skill/blob/e4f7f746e4fd7a1aa63056e10f72fab58b7ef861/skills/auto-edit-video/tests/test_qa_video.py) | Keep a way back to an earlier edit and associate each quality check with the exact movie it verified. |
| [ohadts/Local-ai-video-editor](https://github.com/ohadts/Local-ai-video-editor) | [Family Trip AI Editor pipeline](https://github.com/ohadts/Local-ai-video-editor/blob/21823de29a7904153be592162b3e5fa870914616/pipeline.py) | Compare ways to split a trip into segments, rank them and save intermediate results for the next pass. |
| [zeonagames/video-editagent](https://github.com/zeonagames/video-editagent) | [video-use overview](https://github.com/zeonagames/video-editagent/blob/87f00c6b9b4199dadf3c3b7a75bf818f3df0695e/README.md) | Start with a folder and a request in chat. Keep project notes between editing passes and review the render. |

### Finding a moment

| Project | Files reviewed | What we learned or compared |
| --- | --- | --- |
| [Breakthrough/PySceneDetect](https://github.com/Breakthrough/PySceneDetect) | [Adaptive detector](https://github.com/Breakthrough/PySceneDetect/blob/889a6e7e1128b263186bad2ca2a0b78c7d6c672e/scenedetect/detectors/adaptive_detector.py) · [Tests](https://github.com/Breakthrough/PySceneDetect/blob/889a6e7e1128b263186bad2ca2a0b78c7d6c672e/tests/test_detectors.py) | A moving camera complicates scene detection. A long continuous recording can contain several highlights without a single hard cut. |
| [WyattBlue/auto-editor](https://github.com/WyattBlue/auto-editor) | [Editing skill](https://github.com/WyattBlue/auto-editor/blob/7583341dc7d3947d613eb41f9544fe3bb7755c47/skills/auto-editor/SKILL.md) · [Motion analysis](https://github.com/WyattBlue/auto-editor/blob/7583341dc7d3947d613eb41f9544fe3bb7755c47/src/analyze/motion.nim) | Compare silence and movement as trimming cues. A quiet stretch can still contain the best shot. |
| [fpierfed/mediasearch](https://github.com/fpierfed/mediasearch) | [Frame sampling](https://github.com/fpierfed/mediasearch/blob/8ded9d820584aae58fe4f5d0a012f65712994bb9/mediasearch/frames.py) · [Search](https://github.com/fpierfed/mediasearch/blob/8ded9d820584aae58fe4f5d0a012f65712994bb9/mediasearch/search.py) | Explore local searches by text or image on Apple silicon and preserve timestamps for separate moments in the same video. |
| [rbtbuilds/scene-search](https://github.com/rbtbuilds/scene-search) | [Scene Search overview](https://github.com/rbtbuilds/scene-search/blob/d2bd903ac1ba5449b30452a4a278f8f79c7c901b/README.md) | A matching frame can locate a skier by a tree. Check the surrounding sequence to tell whether the skier passed behind it. |

### Keeping the timeline editable

| Project | Files reviewed | What we learned or compared |
| --- | --- | --- |
| [OpenShot/openshot-qt](https://github.com/OpenShot/openshot-qt) | [Editor overview](https://github.com/OpenShot/openshot-qt/blob/48a66d7a8d5611584d97bac8729efb2cf2957843/README.md) | We tested the installed editor’s [command-line interface](https://www.openshot.org/static/files/user-guide/agent_cli.html) and [libopenshot](https://github.com/OpenShot/libopenshot) by saving a project, reopening it, changing a clip and exporting the result. |
| [thrivepro/openshot-mcp](https://github.com/thrivepro/openshot-mcp) | [Batch operations](https://github.com/thrivepro/openshot-mcp/blob/c78e985b02e9db3cf8968f308a87782d48786dd1/src/openshot_mcp/tools/batch.py) · [Smoke tests](https://github.com/thrivepro/openshot-mcp/blob/c78e985b02e9db3cf8968f308a87782d48786dd1/tests/test_smoke.py) · [Notice](https://github.com/thrivepro/openshot-mcp/blob/c78e985b02e9db3cf8968f308a87782d48786dd1/NOTICE) | Compare how an MCP server groups edits, checks the project revision and reports failures from the editor. |
| [alecray/openshot-mcp](https://github.com/alecray/openshot-mcp) | [Project handling](https://github.com/alecray/openshot-mcp/blob/c462af8d4ae40a596163f77eccc510771880871a/src/openshot_mcp/project.py) | Compare writing project data directly with editing through OpenShot. Check whether the saved project changed on disk before applying an edit. |

Video Composer uses OpenShot’s own CLI to build and export the timeline. Neither MCP server is required.

## Other tools and models in the research

- **Media tools.** [FFmpeg filters](https://ffmpeg.org/ffmpeg-filters.html) and [ffprobe](https://ffmpeg.org/ffprobe.html) informed the frame, timing and audio checks. The original Mac tests used the [Jellyfin build](https://github.com/jellyfin/jellyfin-ffmpeg). [Homebrew](https://formulae.brew.sh/formula/ffmpeg) is another installation option.
- **Agent workflow.** We tested the command-line workflow with [OpenAI Codex](https://github.com/openai/codex). We also looked at [Ollama vision](https://docs.ollama.com/capabilities/vision) and [Qwen3-VL](https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct) for future local model support.
- **Outfits and tracking.** We considered [SigLIP 2](https://huggingface.co/google/siglip2-base-patch16-256) for image retrieval, [SegFormer for clothing](https://huggingface.co/mattmdjaga/segformer_b2_clothes) for garment regions and [SAM 3](https://github.com/facebookresearch/sam3) with its [community MLX port](https://github.com/MedMLX/sam3-mlx) for following a subject. The preview uses [Apple Vision](https://developer.apple.com/documentation/vision/vndetecthumanrectanglesrequest/upperbodyonly) and clothing colors. It cannot confirm identity.
- **Timeline exchange.** [OpenTimelineIO](https://github.com/AcademySoftwareFoundation/OpenTimelineIO) came up in the initial search. We have no saved source snapshot or test result for it.

## Optional tools added later

The motion check uses [OpenCV](https://github.com/opencv/opencv) and [NumPy](https://numpy.org/). The ambience helper uses [Silero VAD](https://github.com/snakers4/silero-vad) through [faster-whisper](https://github.com/SYSTRAN/faster-whisper) to suggest stretches of camera audio with little detected speech. Listen before sharing.

## Credits and licensing

The MIT license covers Video Composer. The release links to the upstream projects and leaves their code, skills and model weights out of the archive. Each project has its own terms. We could not confirm a license in the saved material for `ohadts/Local-ai-video-editor` or `zeonagames/video-editagent`. Check the upstream terms before reusing any material.
