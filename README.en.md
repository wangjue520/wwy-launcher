# WWY Launcher — One-click ComfyUI & Stable Diffusion WebUI Forge launcher for Windows

[简体中文](README.md) · **English** · [日本語](README.ja.md) · [繁體中文](README.zh-TW.md)

**WWY Launcher** is a free, portable, open-source (MIT) launcher, installer and toolbox for **ComfyUI** and **Stable Diffusion WebUI Forge** (Forge Neo / Forge Classic) on Windows. It is made for people who don't know Python: you don't install Python or Git yourself, everything is set up with one click, and errors come with plain explanations and a "fix it" button.

The interface is available in **English, 日本語, 简体中文 and 繁體中文**. On first start it follows your Windows display language; you can switch any time in **Settings → Language**, and it applies immediately.

> The repository used to be called `forge-webui-launcher`. Old links and the in-app updater of old versions redirect here automatically.

---

## Features

- **No prerequisites** — double-click the `.bat`; it downloads a portable Python 3.13 (hash-verified), creates its own `.venv` and installs dependencies. Your system Python is never touched.
- **One launcher, two back ends** — ComfyUI and Forge WebUI (Neo / Classic); the install type is detected automatically.
- **One-click deploy** — portable Python + Git + source + PyTorch pre-download, all automatic; resumable if the network drops.
- **Multiple instances** — register or deploy several installs and run them at the same time (ports are assigned automatically). With a single instance the extra UI stays hidden.
- **Shared model library** — all instances use one copy of your models (ComfyUI via `extra_model_paths`, WebUI via `--ckpt-dir` etc.); merging de-duplicates by content and can be undone.
- **Version manager / hot update** — update WebUI or ComfyUI, pick any past commit or tag, roll back; only the source changes, the environment is kept.
- **Model downloader** — paste a Civitai or LiblibAI link; resumable downloads with SHA-256 verification, cover image and trigger words saved. Popular models (Hugging Face) are speed-tested across Hugging Face, hf-mirror and **ModelScope**, downloaded over 4–8 connections, switched to another source if they stay slow, and verified at the end.
- **Model manager & LoRA organizer** — sort LoRAs into sub-folders by base model / type, with saved ComfyUI workflows updated to the new paths; undoable.
- **Output gallery** — one index of every instance's images, filterable by date, character, LoRA, model, tag and instance; favorites and multi-select delete.
- **Image info** — read and edit generation parameters from A1111, ComfyUI, NovelAI and more; detect and download missing models; **send to WebUI / ComfyUI** in one click.
- **Extensions / custom nodes** — install popular extensions with the version that fits your branch, check for updates, update all, switch versions or roll back.
- **WD14 tagger and natural-language captioning** in their own environments.
- **LoRA trainer** — deploy and start the [WWY LoRA Trainer](https://github.com/wangjue520/wwy-lora-trainer) like any other instance.
- **Error diagnosis** — known startup errors are recognized and explained, many with a one-click fix.
- **Browser choice** — open WebUI / ComfyUI / trainer pages in the system default browser, a browser you pick (Chrome, Edge, …), or inside the launcher's own window.
- **Network** — detects a running proxy app (Clash, v2rayN, …) and uses it automatically, switching back to a direct connection when it is turned off. Users in mainland China also get GitHub / PyPI / Hugging Face mirrors automatically.
- **Cloud GPU (labs, China only)** — rent a cloud GPU on Xiangongyun and run ComfyUI / Forge Neo / the trainer there from the launcher.
- **Themes** — several UI styles (industrial "Endfield" terminal, neumorphism, liquid glass, …), light and dark.

## Quick start

| | Requirement |
|---|---|
| OS | Windows 10 (1803+) / 11, 64-bit |
| GPU | NVIDIA with 6 GB+ VRAM recommended; 4 GB works in low-VRAM mode; CPU-only works but is slow |
| Disk | at least **25 GB** free (Forge + dependencies ≈ 10 GB, one checkpoint 2–7 GB) |
| Software | **nothing** — Python and Git are downloaded as portable copies |

1. **Download** — on the repository page click **Code → Download ZIP** (or `git clone`), and extract it to a path with **only ASCII characters and no spaces**, e.g. `D:\WWY`. Don't run it from inside the ZIP.
2. **First start** — double-click `启动WWY启动器.bat` ("Start WWY Launcher"). A console window sets up Python and dependencies (1–3 minutes the first time), then the launcher window opens. You may move the `.bat` next to the folder and start it from there.
   - Blank window? Install Microsoft's [WebView2 runtime](https://developer.microsoft.com/microsoft-edge/webview2/).
   - UI too large or small? **Ctrl + mouse wheel**.
3. **Deploy** — open **Deploy**, keep the default **Forge Neo** (or choose ComfyUI), pick an empty folder, and click **Start deploy**. Installing dependencies can take 10 minutes to an hour; the log keeps moving, it is not frozen. Already have an install (for example a portable package)? Skip this and just select its folder on the **Launch** page.
4. **Get a model** — on **Downloads**, paste a [Civitai](https://civitai.com) model link → **Get info** → pick a file → **Download and put in matching folder**. It is saved into the right folder automatically.
5. **Launch** — on **Launch**, click **Launch**. The browser opens when the UI is ready. Stop it with **Stop** in the launcher (this ends the whole process tree cleanly).

## Documentation

- The full manual (configuration files, model folder table, launch arguments, FAQ) is in the Chinese [README](README.md); a browser's page translation works well on it.
- Illustrated tutorial (PDF, Chinese, 56 pages): [教程Tutorial/WWY启动器图文教程.pdf](教程Tutorial/WWY启动器图文教程.pdf)

## Privacy

To get a rough user count, the launcher downloads a tiny file from this repository's `usage-ping` release: once per PC, once per new version, and once per week / month. Nothing else is sent (no IDs, paths or settings). To opt out, add `"usage_ping": false` to `launcher_config.json`.

## Feedback

Bug reports and suggestions are welcome in [Issues](https://github.com/wangjue520/wwy-launcher/issues) — English is fine.

## License

[MIT](LICENSE)

<sub>Keywords: ComfyUI launcher, Forge launcher, Stable Diffusion WebUI Forge installer, SD WebUI one-click installer, portable Stable Diffusion for Windows, AI image generation launcher, Flux / SDXL / Illustrious, LoRA trainer GUI, Civitai downloader, ModelScope, Hugging Face mirror, ComfyUI manager alternative, A1111 launcher</sub>
