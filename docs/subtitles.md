# English subtitles

[Home](../README.md) · [Operation](operations.md)

Bazarr owns automatic English subtitle searches/downloads; Jellyfin owns the user's playback selection. Both acquisition policy and playback selection are explicit, including new imports and existing media.

## Configure or recover

Inputs: the healthy native apps, existing Bazarr/provider credentials, the media disk, and the intended Jellyfin user. Start at `http://bazarr.local` and `http://jellyfin.local` on the home LAN. Preserve native settings/online database backups before bulk edits. Application UI/API settings are the live owner; no credentials belong in this repository.

1. In Bazarr Settings → Languages, enable English and select/create the **English** profile. Request full English subtitles, forced off, no audio-language exclusion and no cutoff that could substitute Croatian. Current profile ID is 2. The prior Croatian/English profile remains selectable; existing sidecars are preserved.
2. Enable that profile as the default for both new movies and new series. Defaults do not change old entries: bulk-assign the profile to existing movies and shows too. Verify the profile on all current entries after assigning it.
3. Keep Sonarr/Radarr integrations and live event synchronization enabled, with deferred searches off and no monitored-only/tag exclusions. This includes restored unmonitored records with existing media without changing their Arr download monitoring. Native catalog synchronization is hourly; wanted-subtitle retries run every six hours for movies and episodes.
4. Keep the canonical Bazarr matching, embedded-subtitle, and provider settings:
   - **Minimum scores:** `minimum_score_movie: 70` and `minimum_score: 85`. Valid different-source movie releases score around `73%`, while wrong-year collisions score `51%`–`67.8%`; exact TV episodes score `86%+`, while wrong-episode matches sit around `84.7%`.
   - **Ignore image-only embedded tracks:** `ignore_pgs_subs: true` and `ignore_vobsub_subs: true` so Blu-ray PGS or DVD VobSub streams do not satisfy the English requirement or block text `.en.srt` downloads.
   - **Providers:** keep `subf2m` enabled (free, no-auth; requires a non-empty standard browser `user_agent` and `verify_ssl: true`) alongside the other tested providers (`yifysubtitles`, `gestdown`, `titlovi`, etc.). Keep `subtitlecat` disabled because it serves machine-translated and unreliable tracks. If `opensubtitlescom` is enabled, keep its account username and password configured privately in Bazarr's runtime settings (never in Git). Use Wanted to inspect unresolved English requirements and System → Tasks to run missing-subtitle searches immediately. A green provider state does not prove a match exists for every release.
5. In Jellyfin's intended user's subtitle settings, select **English**, **Always Play**, and turn off remembering prior subtitle selections. Current API values are `SubtitleLanguagePreference=eng`, `SubtitleMode=Always`, `RememberSubtitleSelections=false`. Reload the client/reopen playback so it requests new defaults.
6. Check both subtitle availability and playback. Existing embedded English text tracks satisfy Bazarr's English requirement; a Croatian track cannot. Jellyfin must identify the subtitle as English and select it by default.

## Arrival import, validation, and audio sync

1. On Radarr and Sonarr `Download`/`Upgrade` events, [ensure-infuse-compat.py](../studio/ensure-infuse-compat.py):
   - Writes transcode output to a non-video temporary extension (`.<stem>.infuse-compat.tmp` with explicit `-f mp4`) on the same filesystem before atomic `os.replace`, preventing Bazarr and Jellyfin file watchers from probing incomplete files mid-conversion.
   - Checks the download folder for a full release-matched English `.srt`, then falls back to embedded `eng`-tagged text tracks and finally untagged (`und`/empty language) text tracks validated for UTF-8 encoding, English text, minimum cue count (`>=50` movies / `>=25` TV), and duration ratio (`0.65 <= last_cue / video_duration <= 1.15`).
   - Strips torrent/site promos (`osdb.link`, `Ripped by:`, `opensubtitles`, `YTS.MX`, zero-duration email credit cues), ASS override tags, and broken HTML before writing `<stem>.en.srt`, and removes any redundant unlabeled `<stem>.srt` alongside it so Jellyfin and Infuse do not display duplicate tracks.
   - Always notifies Bazarr (`scan-disk`) and Jellyfin (`Library/Refresh`) after any conversion or subtitle import, and immediately triggers Bazarr `search-missing` for that movie or series when no external English `.srt` exists (for example, PGS-only Blu-ray conversions).
2. In Bazarr Settings → Subtitles → Synchronization (`subsync`), keep:
   - `use_subsync: true`
   - `gss: false` (Golden Section Search searches arbitrary speed factors up to `1.10x` and corrupts sparse-dialogue tracks)
   - `no_fix_framerate: false` (enables discrete cinema/TV ratios — `24/23.976`, `25/23.976`, `25/24` — without arbitrary `gss` warping)
   - `max_offset_seconds: 120`
   - `quality_max_offset_seconds: 60` (maximum value accepted by Bazarr's validator `[5, 10, 15, 20, 30, 45, 60]`)
   - `use_subsync_movie_threshold: false`, `use_subsync_threshold: false` (sync every Bazarr-downloaded track)
   - `general.subzero_mods: common,OCR_fixes`
3. Verify or apply the canonical Bazarr settings and audit the media library with [reconcile-subtitles.py](../studio/reconcile-subtitles.py):

   ```sh
   python3 ~/.local/share/media-server/reconcile-subtitles.py --check
   python3 ~/.local/share/media-server/reconcile-subtitles.py --apply
   python3 ~/.local/share/media-server/reconcile-subtitles.py --audit
   ```

   - `--check` verifies live Bazarr settings read-only and exits non-zero on drift.
   - `--apply` writes private `0600` before/after snapshots under `~/.local/share/media-server/checks/reconcile-subtitles/`, posts the canonical settings to Bazarr, and reads them back to verify.
   - `--audit` (optionally repeated `--dir <path>`) checks every movie and TV video for missing `.en*.srt`, duplicate unlabeled `<stem>.srt`, invalid UTF-8, non-English/mojibake text, too few cues (`<50` movie / `<25` TV), and duration-ratio mismatches (`<0.65` or `>1.15`).
4. When diagnosing bad subtitles on a playing title:
   - Check the active Jellyfin session (`GET /Sessions` with `Authorization: MediaBrowser Token="..."`) to get the exact file path and playback timestamp.
   - Check the hardlinked download folder first for a bundled `.srt` before trusting a provider upload.
   - Sample audio at start, middle, and end. Constant error is an offset; error growing linearly (`~1s` per 15 min) is a `24.000 ↔ 23.976 fps` (`1.001x`) mismatch; a jump at the end is a wrong cut.
   - After editing an `.srt`, refresh the item in Jellyfin (`POST /Items/<id>/Refresh`) and verify the updated file's mtime and timestamps on disk.
   - **Infuse Apple TV cache:** Infuse caches per-movie subtitle **Time Offset** and locally downloaded OpenSubtitles tracks inside the Apple TV app (invisible to Jellyfin). After replacing a server `.en.srt`, confirm Infuse's subtitle **Time Offset** is reset to `0.0s` and that the selected track is the server `English` sidecar rather than a cached local download.

Outputs are native settings, assigned profiles and normal `.en.srt` sidecars when downloads succeed. Policy, provider and playback receipts plus before-change settings/database snapshots stay private on Studio.

Failure/resume: if a title remains Wanted, inspect its profile, actual file path, English track detection, provider throttle/health and matching score. Retry through Bazarr's task UI; do not relax match quality blindly or treat a Croatian subtitle as English. Restore configuration/database snapshots only with the affected app stopped. Provider availability and matching releases are external constraints; retries cannot guarantee a subtitle that has not been published. Speech-to-text generation is a separate, unconfigured fallback with its own compute requirements.

References: [Bazarr language profiles and defaults](https://wiki.bazarr.media/Additional-Configuration/Settings/Languages/), [provider settings](https://wiki.bazarr.media/Additional-Configuration/Settings/Providers/), [Jellyfin subtitle-mode behavior](https://github.com/jellyfin/jellyfin-web/blob/master/src/strings/en-us.json).
