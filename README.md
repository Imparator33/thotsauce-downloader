# Thotsauce Downloader

**Created by SMG Imparator33**

> **Disclaimer:** This project is an independent tool and is not affiliated with, endorsed by, or associated with thotsauce.ai or its operators in any way. All trademarks and content belong to their respective owners.

A small Windows desktop app for saving videos from thotsauce.ai, preferring 720p when available.

![icon](app_icon_preview.png)

## Features

- Paste a video link and press **Enter** or **Add to Download Queue**. Right-click the URL field to paste a recognized thotsauce.ai link from the clipboard, or the clipboard text when no link is recognized.
- Each link gets its own row with a live progress bar and percentage.
- **Unlimited simultaneous downloads** by default. Use **Settings** to set a cap; extra links wait in the queue and start automatically.
- **Clipboard auto-download is on by default**: copy a thotsauce.ai video link and the app queues it for you. Turn it off under **Settings**.
- Desktop notifications confirm clipboard-triggered downloads and completed videos (can be turned off in Settings).
- The link box stays available while downloads run, so you can queue the next video immediately.
- One per-video action button that changes between **Cancel**, **Retry**, and **Open** depending on the download state.
- **Clear finished** removes completed, failed, and cancelled rows.
- Chrome or Edge opens for the site's security check whenever no valid saved session is available. Sessions can expire, so the browser may be needed again.
- Output goes to `Downloads` by default (or the folder you choose). The choice and quality are saved when changed and when the app closes.
- Downloaded segments are cached. If a download is interrupted, re-adding the same video reuses the cached parts. The queue itself is kept in memory and is not restored after closing the app.

## Requirements

- 64-bit Windows 10/11
- Google Chrome or Microsoft Edge (used when the site's security check is needed)
- FFmpeg on `PATH` (recommended; without it, the app concatenates the stream into an `.mp4` file, but seeking or playback may vary)

The prebuilt `ThotsauceDownloader.exe` bundles the Python runtime and libraries. It does not bundle Chrome/Edge or FFmpeg.

## Run the built app

Run `ThotsauceDownloader.exe` (from the release zip), or `dist\ThotsauceDownloader.exe` after building.

1. Paste a video URL, for example `https://thotsauce.ai/v/VIDEO_ID`.
2. Pick **Best (720p preferred)** or **Small (360p preferred)**.
3. Press **Add to Download Queue** (or Enter).
4. If a browser window opens, complete the security check in it. Downloading starts automatically.

Clipboard auto-download is **on by default**. Copy a link for `thotsauce.ai/v/...` and it is queued using the quality and folder currently shown in the main window. The link already in the clipboard when the app starts or when you turn the option on is ignored until you copy it again. Open **Settings** to turn clipboard auto-download off or change the simultaneous-download limit (default **Unlimited**). A Windows notification appears when the link is queued and when a download finishes.

Right-clicking the video URL field pastes a recognized `thotsauce.ai/v/...` link from the clipboard, or the clipboard text if no link is recognized, replacing anything already there.

The quality choices are preferences, not hard limits. **Best** chooses the highest rendition at or below 720p, falling back to the highest available rendition if none fits. **Small** chooses the highest rendition at or below 360p, falling back to the lowest available rendition. The actual resolution is shown during the download.

## Run from source

Requires Windows and Python 3.10 or newer.

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe app.py
```

Optional command-line mode:

```powershell
.venv\Scripts\python.exe app.py --cli "https://thotsauce.ai/v/VIDEO_ID" -q 720 -o "D:\Videos"
```

`-q best`/`720` prefers the best rendition at or below 720p (falling back to the highest available); `-q small`/`360` prefers the best rendition at or below 360p (falling back to the lowest available).
Use `--force-login` to open the browser security check again.

## Build the EXE

```powershell
.\build.ps1
```

Requires Python 3.10 or newer. This creates `dist\ThotsauceDownloader.exe` with PyInstaller.

## How it works

- A normal Chrome/Edge window is opened under a temporary profile for the site's Cloudflare security check. Once the site sets its `ts_session` cookie, the browser is closed.
- The app calls the site's playback-token endpoint and receives a signed HLS playlist. It downloads the selected H.264/AAC segments concurrently, refreshing the short-lived token as needed.
- Segments are concatenated and remuxed to MP4 with FFmpeg (`-c copy -movflags +faststart`).

The access cookie and settings are stored under `%APPDATA%\ThotsauceDownloader`. Cached segments live under `%LOCALAPPDATA%\ThotsauceDownloader\cache` and are removed after a successful download.

The app relies on the site's current public page/API layout. If the site changes its playback flow, the token or playlist parsing in `downloader.py` may need an update.
