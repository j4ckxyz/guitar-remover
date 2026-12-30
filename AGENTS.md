# AGENTS.md

Guidance for AI coding agents (and humans) working on Guitar Remover.

## Versioning and releases (mandatory)

**Every push to `main` is a release, and must carry a new version.** CI rejects a push
that doesn't, and the local pre-push hook blocks it before it leaves your machine.

For every change you push to `main`:

1. Bump `__version__` in `src/guitar_remover/__init__.py`. This is the only place the
   version lives: `pyproject.toml`, the macOS bundle and the About box all read it.
   Follow [Semantic Versioning](https://semver.org):
   - **PATCH** (1.0.0 → 1.0.1): bug fixes, docs, build or CI changes, dependency bumps
   - **MINOR** (1.0.1 → 1.1.0): new features or settings, backwards compatible
   - **MAJOR** (1.1.0 → 2.0.0): breaking changes (removed features, settings or output
     names that break existing setups)
2. Add a `## [X.Y.Z] - YYYY-MM-DD` section at the top of `CHANGELOG.md`, using `### Added`,
   `### Changed` and `### Fixed` subsections. Write it for users, not developers. It becomes
   the GitHub release notes.
3. Run `python tools/check_version.py --remote` and make sure it passes.
4. Commit the version bump and changelog entry in the same push as the change. If you
   push several commits at once, one bump covering them all is enough.

Never:

- create or push `v*` tags by hand (the release workflow does it)
- reuse, decrease or skip-check a version
- edit or delete published releases
- bypass the hook with `git push --no-verify`

What happens on push (`.github/workflows/release.yml`):

1. **check**: version gate, pyflakes, pytest.
2. **build**: macOS (arm64 `.dmg`), Windows (x64 `.zip`, CPU) and Linux (x86_64
   `.tar.gz`, CPU), each with a smoke test.
3. **release**: tag `vX.Y.Z` on the pushed commit, then a GitHub release with the three
   files and the changelog section.

Pull requests run the **check** job only. If a build fails before the **release** job,
no tag exists yet, so push the fix with the same version (the check still passes). Once
`vX.Y.Z` is tagged, every further push needs a higher version.

Enable the hook once per clone: `git config core.hooksPath .githooks`

The README's download links point at `releases/latest/download/<file>`, so asset names
must stay exactly:

- `Guitar-Remover-macOS-arm64.dmg`
- `Guitar-Remover-Windows-x64.zip`
- `Guitar-Remover-Linux-x86_64.tar.gz`

## What this is

A native desktop app (macOS, Windows, Linux) that splits songs into a guitar track and a
backing track with Demucs (`htdemucs_6s` by default), entirely locally. It has a
built-in multitrack player. Written in Python 3.12 with PySide6 (Qt 6) and PyTorch.

```
src/guitar_remover/
  __init__.py    APP_NAME and __version__ (single source of truth)
  hardware.py    hardware detection → ResourcePlan (device, threads, block size)
  models.py      model catalogue, downloads with progress, loading
  separator.py   block-wise separation engine and output writing
  playback.py    real-time mixer for the player (pure mix() function + PortAudio stream,
                 count-in pre-roll)
  stem_cache.py  remembered separations: every part as FLAC, keyed by content + settings
  analysis.py    tempo/beat/bar detection (NumPy only) and click synthesis
  pitch.py       transpose via Signalsmith Stretch (python-stretch)
  transcribe.py  Basic Pitch (ONNX, bundled in data/) → notes → tab fingering → MIDI
  songdata.py    per-song JSON: saved loops, tempo corrections, transpose
  updater.py     GitHub release check, download + SHA-256 verify, helper-script swap
  audio_io.py    decode/encode through bundled FFmpeg (imageio-ffmpeg)
  settings.py    QSettings with typed DEFAULTS
  output_index.py  which song owns which output folder ("Song (2)" for a namesake)
  worklock.py    one separation at a time, across processes (app and `api serve`)
  runner.py      QThread job queue (torch is imported here, off the UI thread), shared by
                 the window's songs and agents' jobs
  api/           agent access, off by default: config (limits, private files), tokens,
                 jobs, server (HTTP), openapi, service (start/stop), cli
  app.py         entry point, platform styling, --selftest, --export-icon
  ui/            main_window, player, transcription, settings_dialog, agents_tab, widgets, icon
tools/           check_version.py (release gate)
packaging/       PyInstaller spec, build scripts, Linux desktop entry
install.sh / install.ps1   one-command installers (release download, else uv source install)
```

## Development

```sh
uv venv -p 3.12 && uv pip install --torch-backend auto -e . pytest pyflakes pyinstaller pillow
.venv/bin/guitar-remover                                  # run the app
.venv/bin/python -m pyflakes src tests tools packaging/*.py
.venv/bin/python -m pytest tests                          # add TEST_SONG=song.mp3 for engine tests
.venv/bin/python tests/ui_smoke.py SONG OUT_DIR [light|dark]   # drives the UI, saves screenshots
packaging/build_macos.sh                                  # or build_linux.sh / build_windows.ps1
"packaging/dist/Guitar Remover.app/Contents/MacOS/GuitarRemover" --selftest SONG OUT_DIR
```

- Test changes by running them: engine changes with `tests/run_headless.py` (it has a
  memory watchdog) and UI changes with `tests/ui_smoke.py`, looking at the screenshots in
  both light and dark mode.
- Development machines may have only 8 GB of RAM. Keep test runs sequential, use the
  Fastest quality preset, and never run several separations in parallel.
- Don't play audio out loud in tests. Set the player's master volume to 0 (as `ui_smoke.py` does).
- `tests/fakes.py` has a pretend engine and `test_player.py` a pretend sound card: most
  tests need no model, network or sound. `tests/api_smoke.py` runs agent access with the
  real model over loopback, and stops it again.
- Test songs, downloaded models (`.models-cache/`) and build output are git-ignored. Never
  commit audio files, model weights or personal file paths.

## Code and UI conventions

- **Native, not web**: Qt widgets only, no web views or Electron-style wrappers. Use the
  platform style (macOS native, `windows11`, Fusion on Windows 10 and Linux), and
  `theme_icon()` for icons (SF Symbols, Fluent or the freedesktop theme).
- **Light and dark mode**: custom-painted widgets must take colours from `QPalette`
  (including `Accent`) and repaint on palette change. Don't hard-code light or dark colours;
  track colours in the player are the only fixed palette.
- **Intuitive over technical**: people pick "Faster ↔ Better" or "Lighter ↔ Faster" and
  never type thread counts or segment sizes. Numeric tuning belongs in Settings → Advanced.
  Every default must work well without changes.
- **Efficient and safe on small machines**: work stays off the UI thread, songs are
  processed in memory-sized blocks (`hardware.plan_resources`), and caches are freed after
  each job. Block processing must stay aligned to the window stride (see
  `Separator._separate`); its output is verified identical to a single pass.
- **User-facing text and docs**: British English (colour, behaviour, licence as a noun,
  practise as a verb), no em dashes, plain words over jargon. Say "backing track", "guitar",
  "part", not "stem" or "inference", except in Advanced settings.
- Match the existing style: type hints, `from __future__ import annotations`, small
  functions, comments only where the why isn't obvious. Keep pyflakes clean.
- New dependencies: add them to both `requirements.txt` and `pyproject.toml`, and check that
  the PyInstaller build still bundles them (`--selftest` on the built app exercises
  separation, tempo, transpose and the tab model).
- Separation engine: `Separator.run` checks the cache first; on a miss `_separate` fills
  disk-backed buffers (one per part). Anything that changes model output (model, shifts,
  overlap, window length) must be part of `stem_cache.make_key`; bump `CACHE_VERSION` if
  the stored format or engine maths change.
- `JobConfig.vocals_only` is for a track that is already split (a saved backing track):
  the vocals come out, the result is saved next to it as `… (no vocals)`, and no other
  file is rewritten. Saved loops and tempo are keyed by the guitar file's content, so
  never rewrite a guitar track the user already has.
- Agent access (`api/`, guide in `docs/agent-api.md`): it binds to 127.0.0.1 and nothing
  else, and that must not become a setting. Check the token before reading a body, answer
  the same for "not yours" and "doesn't exist", never let a request's text become a path,
  and never log tokens or song names. Uploads are decoded with `untrusted=True`. New limits
  and error codes go in the guide (a test compares them). Never run `tailscale serve` or
  `funnel` from the app or a test.
- Updater: release asset names and `SHA256SUMS.txt` are what `updater.py` looks for; keep
  them in sync with the release workflow. Test swaps locally by serving a fake release
  JSON and pointing `GR_UPDATE_API` at it (never test against real users' installs).
- Transcription screenshots and tests use original synthetic melodies, never real songs.

## Platform notes

- **macOS**: Apple Silicon only (PyTorch has no Intel Mac builds). GPU is MPS; keep
  `PYTORCH_ENABLE_MPS_FALLBACK=1` set before torch is imported (`app.py`).
- **Windows**: GitHub release builds are CPU-only (CUDA exceeds the 2 GB asset limit);
  NVIDIA users get CUDA through `install.ps1` → uv source install.
- **Linux**: needs `libxcb-cursor0` and `libportaudio2` on the system; release builds on
  Ubuntu 22.04 for glibc compatibility. AMD GPUs work through ROCm builds of PyTorch
  (`hardware.gpu_vendor`).
