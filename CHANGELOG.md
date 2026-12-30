# Changelog

Every push to `main` is a release. Add a section here for each new version (newest
first), using [Semantic Versioning](https://semver.org). The release workflow publishes
the matching section as the GitHub release notes.

## [1.4.0] - 2026-12-30

### Added

- **Choose exactly what to make.** The main window now has a **What to make** panel. Pick
  any of the six parts (guitar, vocals, drums, bass, piano, other) to save on their own,
  and any to leave out of the backing track. The menu has the usual choices ready: guitar,
  bass or drums with a backing track, vocals and instrumental, or all six parts. Whatever
  you had chosen before is carried over.
- **File format on the main window**, next to the output folder.
- **Agent access (off by default).** Your own scripts and AI agents can send a song to this
  computer and collect the parts, with a private token for each. It only listens on this
  computer, and can be shared with your other devices through Tailscale. Switch it on under
  Settings → Agents, or run `guitar-remover api serve`. See
  [the guide](https://github.com/j4ckxyz/guitar-remover/blob/main/docs/agent-api.md).
- **Save at the song's own sample rate**, under Settings → General.
- **Cancel All**, and **Details…** on songs that fail.
- In the player: number keys mute a track, Ctrl/⌘ with a number solos it, Ctrl/⌘+E exports
  and Ctrl/⌘+S saves a loop.

### Changed

- Cancelling a song stops it almost at once, instead of after several seconds.
- The quality captions now say what each step really does. The results are the same as before.
- **Export Mix…** no longer follows the player's overall volume, which is only for listening.
  A mix that is too loud is turned down instead of distorting.
- The model is let go of after five minutes without work, to free up memory.
- Adding a whole folder skips the parts Guitar Remover has saved there itself.

### Fixed

- Two different songs with the same name no longer replace each other's files. The second is
  saved as "Song (2)".
- Two similar large files could be mistaken for the same song, giving you the other one's
  parts.
- A damaged remembered song made that song fail every time. It is now separated again.
- Titles containing `;`, `#`, `=` or `\` were copied wrongly to the new files, and songs with
  chapters could be given a chapter's name.
- A few damaged samples in a file could silence the whole song.
- The waveform, loops and sound no longer drift apart on sound cards that only play 48 kHz.
- The player now opens tracks of different lengths, and very short ones.
- Volumes, mutes and position are kept when you remove or bring back the vocals.
- Exporting could overwrite a track that was open in the player. It now refuses.
- A failed save no longer leaves a half-written file behind, and running out of disk space
  is noticed before the work starts.
- Trying a song again keeps its place in the list.
- Model downloads are checked for damage, and an update without checksums is refused.

## [1.3.0] - 2026-10-09

### Added

- **Remove the vocals from songs you have already split.** There are three ways in:
  - **Remove Vocals** in the player. It makes a backing track without the vocals, then
    plays that instead. **Bring Back Vocals** swaps back.
  - **File → Remove Vocals from Split Songs…**, to do several at once.
  - Drop an existing backing track onto the window.

  The new file is saved next to the one you have, as `… - Backing Track (no vocals)`.
  Your guitar track, saved loops and tempo settings are left as they are. The first time
  takes about as long as splitting the song.

### Fixed

- Songs with a full stop in their name (such as "Mr. Brightside") had both files saved
  under the same cut-off name, so the backing track replaced the guitar track. They are
  now named in full.
- Opening the player for a song whose player is already open now shows the new tracks
  when they differ, instead of the old window.

### Changed

- The player window can no longer be made narrower than its top row of buttons.

## [1.2.0] - 2026-10-09

### Added

- **Remove the vocals too**: a tick box on the main window, under the speed and quality
  slider. With it on, the backing track is saved as one file with both the guitar and
  the vocals taken out, so you can play and sing along with the rest of the band. It
  takes no longer, because the vocals are found in the same pass as the guitar. The
  same choice is still in Settings → General.

### Changed

- **Save Again** is quicker: parts that are left out of the backing track are no longer
  loaded from the remembered separation.

## [1.1.0] - 2026-09-19

### Added

- **Remembered separations**: every part of each song you separate is kept (lossless
  FLAC, size limit in Settings → Performance). Changing the file format or vocal
  setting, or pressing **Save Again**, takes seconds instead of re-running the model.
- **Tempo, bars and count-in** in the player: the beat is detected automatically, bar
  numbers and bar lines are drawn on the waveforms, selections snap to bars, and
  **Count-in** plays a bar of clicks before the music. Fix half or double time, beats
  per bar or where bar 1 starts from the tempo menu.
- **Transpose** the player by semitones (♭ / ♯) without changing speed, for example to
  play songs recorded in E♭ tuning on a guitar in standard tuning.
- **Saved loops** per song, shown on the ruler and remembered with your tempo and key
  settings, even if you move or rename the files.
- **Guitar to Tab**: writes out the guitar part as tab (with a choice of tunings) and
  MIDI, using Spotify's Basic Pitch model. Runs locally in a second or two.
- **Updates**: the app checks for new versions and can install them for you (Help →
  Check for Updates…, or automatically when you quit). From a terminal:
  `guitar-remover --update`, `--check-update` or `--version`.

### Changed

- Separation now keeps its working data on disk rather than in memory, so every part can
  be remembered without using more RAM.

## [1.0.0] - 2026-09-19

### Added

- Desktop app for macOS, Windows and Linux that splits songs into a guitar track and a
  backing track with Demucs `htdemucs_6s`, fully offline after a one-off model download.
- Hardware-aware resource planning (Apple GPU, NVIDIA CUDA, AMD ROCm or CPU) with a
  Lighter ↔ Faster setting and memory-sized block processing.
- Speed ↔ quality slider with time estimates learned from your own computer.
- Built-in multitrack player: waveforms, looping, per-track volume, mute and solo, and
  mix export.
- Settings for output folder, format (WAV, FLAC, MP3), vocal removal and advanced model
  options.
- One-command installers (`install.sh`, `install.ps1`) and an automatic release workflow.
