# Headroom

**A GPU and render dashboard for post-production workstations.**

Headroom shows, on one page (desktop or phone), what your machine is doing: GPU load and VRAM,
ComfyUI and LM Studio, Flame / Backburner renders, Blender renders, DaVinci Resolve exports,
incoming SFTP deliveries and free disk space. It also gives you the buttons you need when VRAM is
full: stop ComfyUI, free its models, eject the LM Studio model, save and quit Resolve. And it shares
the GPUs between apps: ComfyUI steps aside when a Backburner or Blender render starts, and hot-folder
jobs wait until the machine is free.

Designed for the phone as much as for the desktop: add it to your home screen and keep an eye on your
renders from the client room, the couch or anywhere on your private network (Tailscale).

Built by a Flame artist for a real finishing suite (Linux, two NVIDIA GPUs, Flame, Resolve,
ComfyUI and Blender on the same machine).

![Headroom on a desktop: two NVIDIA GPUs, ComfyUI, LM Studio, Backburner, SFTP and storage](screenshots/desktop.png)

## Features

| Card | What you get |
|---|---|
| 🎮 **GPU** | Load, VRAM, temperature, fan, power, clocks and throttling, for every NVIDIA GPU. Processes per GPU in the GPU Inspector. |
| 🎨 **ComfyUI** | Queue and running job, ⏹️ Stop, free VRAM, Discord message when a render finishes. |
| 🧠 **LM Studio** | Model loaded in VRAM, ⏏️ Eject. Optional fallback server when the main one does not answer. |
| 🔥 **Backburner** | Flame render queue and render nodes (Wiretap), errors and finished jobs. |
| 🧊 **Blender** | Frame progress and time left (with the Headroom Bridge add-on), ⏸️ Pause, safe stop of command-line renders. |
| 🎬 **DaVinci Resolve** | VRAM used, open project, Deliver progress, 💾 Save & Quit to free the GPU. |
| 🗄️ **SFTP** | Watched upload folder: new files and image sequences, ffprobe check (codec, size, frame rate, missing frames), grouped Discord messages, 🎞️ Pocket Dailies preview. |
| 🛡️ **Fail2Ban** | Number of banned IPs (SSH). |
| 💿 **Storage** | Free space of one partition (`DISK_PATH`, by default the SFTP upload folder) and Discord alert above a threshold. |

Also: 🌙 night queue (hot-folder jobs that wait for the machine to be idle), ComfyUI interrupted
automatically when a Backburner or Blender render starts (optional), "Keep the screen on" for a phone on the desk, English / French
interface (FR / EN selector), header clocks for several time zones.

## Requirements

- Linux (developed on Rocky Linux) with one or more NVIDIA GPUs and their driver
- Python 3.10 or newer
- Optional, used when present: `ffmpeg` / `ffprobe`, Autodesk Flame (Wiretap tools),
  Blender, DaVinci Resolve (Studio, for external scripting), ComfyUI, LM Studio, `fail2ban-client`

## Installation

```bash
git clone https://github.com/loic-bouineau/headroom.git
cd headroom
python3 -m pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`: at least set `ADMIN_PASS` (the dashboard refuses every connection without it).
Every other setting is explained in `.env.example`. The defaults expect everything on the same machine;
the ones you are most likely to change are `COMFYUI_URL`, `LMSTUDIO_URL`, `BACKBURNER_HOST` and
`WATCH_DIRECTORY` (the SFTP upload folder).

Start Headroom:

```bash
./run_headroom.sh
```

Then open `http://127.0.0.1:5000` and log in with `ADMIN_USER` / `ADMIN_PASS`.

### Hot folders, night queue, delivery QC (optional)

```bash
cp pipeline_config.example.json pipeline_config.json
```

- `hotfolders`: images dropped into `in_dir` are sent to a ComfyUI workflow (`workflow_json`, saved with
  **Workflow → Export (API)**), results land in `out_dir`. With `"wait_for_idle": true` the job waits until the
  machine is idle (night queue). Set `"enabled": true` to switch a hot folder on. If the workflow has several
  image inputs, put the node number of the one to fill in `image_node_id` (empty = the first Load Image node).
- `qc_rules`: codecs, size and frame rate expected for SFTP deliveries (`0` = not checked).
- `auto_dailies`: small watermarked MP4 made from each finished render.

### Blender add-on

In Blender: **Edit → Preferences → Add-ons → Install…**, pick `headroom_blender.py`, then enable
**Headroom Bridge**. The Blender card then shows frame progress and time left.

### DaVinci Resolve

In Resolve: **Preferences → System → General → External scripting using: Local**.
If Resolve is not installed in `/opt/resolve`, set `RESOLVE_SCRIPT_API` and `RESOLVE_SCRIPT_LIB` in `.env`.

### Fail2Ban counter (optional)

Skip this part if you do not use Fail2Ban, or if you are not comfortable editing `sudo` rules: the card then
simply shows 0 (you can also hide it in the modules panel ⚙️).

Headroom reads the number of banned IPs with `sudo -n fail2ban-client status sshd`. Allow only that command:

```bash
echo "$USER ALL=(root) NOPASSWD: /usr/bin/fail2ban-client status sshd" | sudo tee /etc/sudoers.d/headroom-fail2ban
sudo chmod 440 /etc/sudoers.d/headroom-fail2ban && sudo visudo -cf /etc/sudoers.d/headroom-fail2ban
```

## Security

Headroom controls processes on your machine (stop, pause, quit). Keep it on your local network or
behind a VPN (Tailscale, WireGuard…). **Do not expose it directly to the internet.**
`FLASK_HOST=127.0.0.1` (the default) only accepts connections from the machine itself.

**Phone access with Tailscale (recommended):** keep `FLASK_HOST=127.0.0.1` and share Headroom with your
tailnet only (HTTPS, nothing opened on your router):

```bash
tailscale serve --bg 5000
```

Then open `https://<machine>.<tailnet>.ts.net` on your phone (add it to the home screen for a full-screen app).
`tailscale serve status` must say **(tailnet only)**. Never use `tailscale funnel` for Headroom: it publishes
the page to the whole internet.

Built-in protections: after 10 wrong passwords in 10 minutes an address waits 10 minutes (`AUTH_MAX_FAILS`);
behind `tailscale serve`, the visitor's real address is used for this and for the log (`TRUSTED_PROXY`); the
page cannot be shown inside another website; Discord messages never ping `@everyone`.

## Languages

Texts live in `lang/<code>.json`. To add a language, copy `lang/en.json` to `lang/xx.json` and
translate the values: no code to change. It then appears in the language selector.

## Pro modules (not included)

Headroom is the public part of a larger private AI pipeline for finishing, running fully on site:

- **Moodboard & storyboard agent**: from a brief and a moodboard of reference images to an asset
  library (characters, sets, props) reused from shot to shot, a shot list, ComfyUI video renders,
  automatic QC by a local vision model, shot editing by chat, and a multi-take timeline in Resolve
  and Flame (ready to conform), with the agent's chat right inside Flame (right-click on a shot).
- **VFX Conform**: from the edit to the plates, QC, clean plates and mattes, and back to the timeline in Resolve
  and Flame.

Demo (2 min): https://youtu.be/FJAe6dbYWOo

They are available as on-site installation for studios, agencies and production companies.
Contact: **loic.bouineau.vfx@gmail.com**

## About

Built by a Flame artist (finishing / VFX) with AI assistance, and tested every day on a real
finishing workstation.

## Support

Headroom is free and its source code is available. The best support is to use it, report bugs in the
[Issues](../../issues) and tell other artists about it.

## License

[PolyForm Perimeter 1.0.0](LICENSE). © 2026 Loïc Bouineau.

In plain words (the [LICENSE](LICENSE) file is what counts):
- **Free to use, including for paid work** in your studio or as a freelancer, and free to modify for your own needs.
- **You may not sell Headroom** or use it to build a product that competes with it.
- Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).

Autodesk, Flame and Backburner are trademarks of Autodesk, Inc. DaVinci Resolve is a trademark of
Blackmagic Design. Blender is a trademark of the Blender Foundation. NVIDIA is a trademark of NVIDIA
Corporation. Headroom is an independent project, not affiliated with or endorsed by these companies.
