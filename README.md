# Télé-Québec Downloader v1.0.0

A Windows GUI for discovering and downloading publicly accessible Télé-Québec episodes. It aims to preserve the source streams without re-encoding, while collecting the available audio, subtitles, artwork, and episode metadata into an MKV.

## First run

1. Extract the ZIP into a writable folder.
2. Install Python 3.10 or newer for Windows, including **Tkinter** and **venv**.
3. Double-click `Start_TeleQuebec.cmd`. The launcher creates a local `.venv` if needed and opens the GUI; it does not install the other dependencies itself.
4. Open **Tools & Dependencies…**.
5. Click **Install missing**, wait for the process to finish, then click **Check installed**.

The dependency manager handles:

- Python packages: `requests`, `beautifulsoup4`, `playwright`, and `pillow`.
- Playwright Chromium browser binaries.
- `yt-dlp` for inspecting and retrieving media formats.
- FFmpeg and FFprobe for stream-copy muxing and verification.

Python packages are installed inside `.venv`. The standalone executables are stored beside the application. Internet access is required to install or update these components.

## Basic use

1. Paste one or more Télé-Québec series, season, or episode URLs into the URL box, one URL per line.
2. Click **Add URLs**. For series or season URLs, click **Scan series / season** to inspect the available episodes, or click **Start downloads** to let the application scan automatically.
3. Select the episodes to download. Double-click an episode row to toggle its selection.
4. Choose the output folder.
5. Optionally enter a **Release name** (explained below).
6. Click **Start downloads**.

A direct episode URL is saved in the selected output folder. Series and season downloads are organized as `Show name/Season N (YEAR)/`.

## Release name and filename

The **Release name** field is optional. Enter a name or online handle to identify the release. The same value is used in two places:

- At the end of the output filename, after a hyphen.
- In the MKV container's `ENCODED_BY` metadata field during the final mux.

For example, entering `MyHandle` produces a filename ending in `.WebDL-MyHandle.mkv` and sets `ENCODED_BY=MyHandle`. With no release name, the filename ends in `.WebDL.mkv`.

Leave the field empty to omit the release suffix from the filename and leave the `ENCODED_BY` value empty. Characters that Windows does not allow in filenames are removed from the filename suffix; the metadata field retains the entered value. The setting applies to downloads started with that value. Existing completed files are detected and skipped rather than automatically renamed or retagged just because the field changes.

## Filename and year

The filename is built from the show, season/episode number, episode title, year, detected video/audio codec labels, and the fixed `.WebDL` marker immediately after the audio codec. If a Release name is entered, it follows that marker after a hyphen. For example: `Show.S01E02.Episode.Title.2026.H264.AAC.WebDL-MyHandle.mkv`. If the webpage does not provide a usable year, the filename uses `0000` rather than inventing one.

The available year is generally taken from webpage `datePublished` or `uploadDate`. It may be the publication/upload year, not the original broadcast year. The year source is recorded in the episode metadata and relevant MKV tags.

## Media handling

The application attempts to:

- Discover the player streams and HLS/DASH manifests exposed by the episode page.
- Select the highest-ranked available video rendition.
- Retrieve distinct accessible audio renditions and include them in the MKV.
- Retrieve available subtitles/captions and embed them in the MKV.
- Attach a cover image and an `episode-metadata.json` record when available.
- Use FFmpeg stream copy (`-c copy`) for muxing, without video or audio re-encoding.
- Use FFprobe to check the completed file, including its tracks, metadata, and subtitle dispositions.

The application can only retrieve streams and tracks that the site exposes and that are accessible to the downloader. It cannot guarantee that every language, caption, or alternate rendition is available. The highest resolution means the highest suitable rendition exposed by the source, not necessarily the highest resolution ever broadcast.

Subtitle tracks are embedded but are not marked as default or forced by the final mux. A media player may still apply its own subtitle-selection preferences.

## Troubleshooting

- If the GUI does not start, check `startup.log` beside the launcher. Confirm that Python 3.10+ is installed and that its installation includes Tkinter and venv.
- If dependencies are missing, use **Tools & Dependencies…** and install them from the GUI.
- If an episode fails, review the Activity log. The source page or player format may have changed, or the requested rendition may not be accessible.
- Use **Show browser (troubleshooting)** to make the browser automation visible.
- Do not share unredacted logs or `episode-metadata.json` files publicly without reviewing them first; source metadata can contain temporary media URLs.

## Limitations

This is a best-effort downloader for publicly accessible, non-DRM Télé-Québec content. Website/player changes may affect discovery and downloading. It does not bypass DRM, account authentication, or geographic restrictions.
