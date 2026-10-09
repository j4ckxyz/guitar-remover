# Changelog

Every push to `main` is a release. Add a section here for each new version (newest
first), using [Semantic Versioning](https://semver.org). The release workflow publishes
the matching section as the GitHub release notes.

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
