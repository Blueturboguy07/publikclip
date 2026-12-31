# publikclip

**Long video in. Scored vertical clips out. Connected accounts, campaigns, research, and the clip editor in one desktop app. Everything runs on your machine.**

publikclip is an open-source (AGPL-3.0) desktop app that takes a YouTube URL or a
horizontal video file and produces vertical 9:16 clips, with an optional local
clipping bot (`autoclip/`) for connected YouTube, Instagram, and TikTok (beta)
accounts:

- **One app for the whole workflow** - **Home** (connected accounts, local bot
  Start/Stop, posting switches), **Clips** (approve, hold, drop, retry, queue for
  next slot, or open any clip in the editor), **Campaigns** (work or skip),
  **Research** (what works from your own numbers and studied clips), and the
  **Editor / Studio** (full preview, captions, headline, music & SFX, crop, style
  choice, and "Queue for" account).
- **Smart camera** - active-speaker-tracked crop paths, smoothed motion, hard cuts
  on speaker change, punch-ins fired by actual laughter and vocal energy.
- **Word-accurate captions** - multiple styles, karaoke highlighting, prosodic
  emphasis (loud words get loud styling), `[laughs]` tags from real laughter detection.
- **A virality score you can audit** - never a bare number: every clip ships with
  its subscores, which detectors fired, and every adjustment applied. LLM humor
  scores get discounted when no actual laughter corroborates them.
- **Music & SFX** - a local, CC-licensed library (import your own or pull from
  Freesound/Jamendo), auto-suggested from a genre/mood/energy brief derived
  from what is being said and how it sounds, with manual placement always
  available and music ducked under speech automatically.
- **Optional real-outcomes loop** - connect your own accounts and track how your
  clips actually perform.

Every local model (speech recognition, forced alignment, diarization, laughter
detection, audio tagging, face detection, active-speaker detection) runs on your
computer. The only network calls are video downloads, 2-3 small LLM calls
(Publik usage by default, or your own Claude Code, Gemini key, or local Ollama),
and a small usage count (see [Usage counts](#usage-counts)).

## Status

Version 0.3.0 combines the clip editor and pipeline with the local posting bot,
account controls, campaign picker, and research view in one desktop app.
First-run onboarding lets you pick an AI engine (Publik usage, your own Claude
Code, your own Gemini key, or local Ollama) and connect accounts; it is always
skippable and never blocks the editor.

Runs on macOS (Apple silicon) and Windows 10/11 x64. Both platforms are built
and checked on pull requests by the `macos` and `windows` workflows (pipeline
tests, selected bot tests, app bundle/installer build, Rust unit tests, and
smoke launch). Builds from source are unsigned; see
[publikhq.com/publikclip](https://publikhq.com/publikclip) for official releases.

**Needs a Mac with Apple silicon.** There is no Intel Mac build: the speech
pipeline needs PyTorch 2.8 (whisperX 3.8.6, pyannote-audio 4), and PyTorch
publishes no macOS Intel (x86_64) wheel after 2.2.2.

## Time, cost and disk

- A run takes about 2 to 4 minutes for each minute of video on a computer with
  no graphics chip. The first run also downloads about 5 GB of models and tools,
  one time.
- Scoring one video with publik API (the JUDGE step) costs about $0.13 to $0.17
  of publik balance at publik's price for `publik-vision` (about $0.25 to $0.33
  from January 1, 2027). The cost does not grow with the video's length. Each AI
  call holds up to about $0.05 more while it works, so the app asks for about
  $0.22 of balance before a run starts. The clip view shows the real charge after
  a run. Everything else runs on your computer for free.
- What leaves the computer: the JUDGE step sends parts of the transcript and small
  still frames (5 to 12 for each of the 12 best moments) to the AI model, through
  publik with publik API, your own Claude Code, or straight to Google with your
  own Gemini key. With Ollama nothing leaves the computer.

## Remove publikclip

- macOS: move publikclip from Applications to the Trash, then delete the
  `.publikclip` folder in your home folder (models, tools and jobs, about 5 GB).
  In Finder, press Shift-Command-G and type `~/.publikclip`.
- Windows: Settings > Apps > publikclip > Uninstall. Tick "Delete the
  application data" to remove the `.publikclip` folder in your user folder too.

## Music & SFX

Every clip gets its own music/sfx track, backed by a local library at
`~/.publikclip/audio/` (files copied in, plus an index of tags/bpm/licence).
The library starts empty: fill it from your own files, or pull
Creative-Commons tracks from Freesound/Jamendo straight from the app.

- **Local import** - Library tab -> **files**/**folder** opens a native
  picker. Kind (music vs. sfx) and tags are derived automatically; bpm is
  detected for music.
- **Online CC sources** - the Online tab searches Freesound (sound effects)
  and Jamendo (music), CC0-only by default. Both need a free API key, saved
  once in the app: [freesound.org/apiv2/apply](https://freesound.org/apiv2/apply/)
  and [devportal.jamendo.com](https://devportal.jamendo.com/). The panel
  shows the signup link inline when a key is missing.
- **Suggestions** - **suggest audio** scores your library against the
  clip's music brief (genre/mood/bpm/energy) and the event timeline (cut
  boundaries, laughs), and proposes one music bed plus a few sfx stings.
  Suggested items show dashed on the track; accept one with its checkmark, or
  delete it. Nothing is ever auto-accepted.
- **Manual placement** - drag any library item onto the audio track,
  drag its edges to trim, drag its body to move it. Select an item for
  gain, fade in/out, loop, and duck controls.
- **Ducking** - music tagged to duck sidechains under speech automatically
  at render time (light/medium/heavy, from the clip's brief) so dialogue
  always stays legible; sfx never ducks.
- **Licence policy** - CC0 by default; a CC-BY item requires opting in
  ("allow attribution" in the Online tab) and is never silent about it: a
  `credits.txt` is written next to every rendered clip that uses one,
  listing its attribution. NC and ND licences are never fetched, full stop.

## Sign in with publik

publikclip opens with Sign in with publik. The first window asks you to sign
in in your browser; the app opens at once when you are signed in, with no pay
screen: scoring runs on publik API. When your publik usage is at zero, the app
shows publik's message and one link to get a plan. To use your own AI engine
(Claude Code, your Gemini key, or Ollama) instead, pick it in onboarding or
under AI settings at any time. The publik module that does this is
`app/src-tauri/src/publik.rs` (from
[publikhq.com/sdk/publik.rs.md](https://publikhq.com/sdk/publik.rs.md)); its
window is `app/src-tauri/src/publik_gate.rs` and `app/gate.html`. This
computer's publik key lives in the publik credential file
(`~/Library/Application Support/publik/apps/publikclip.json` on macOS,
`%LOCALAPPDATA%\publik\apps\publikclip.json` on Windows), mode 0600; the
pipeline reads it from there.

## Usage counts

The publik module counts signed-in users. After the sign-in it sends two usage
events to publik: `app_opened` once per launch and `active_session` every 30
minutes while the app runs. An event holds the app name and version, the
operating system, the CPU type and a random install ID, and it carries this
computer's publik key. No video, transcript, file name or prompt is sent. Turn
it off with `DO_NOT_TRACK=1` in the environment.
Details: [publikhq.com/skills/telemetry.md](https://publikhq.com/skills/telemetry.md).

## Autoclip

`autoclip/` is the local posting bot the app runs on your computer: it works
through clipping campaigns, clips with this pipeline, keeps editable job folders
so you can open any bot clip in the editor and send edits back cleanly, and
posts to the accounts you connect.

- **Off by default**: the bot does not run until you click Start, and it posts
  only for an account where you have explicitly turned posting on.
- **Browser sign-in**: connecting an account opens a visible browser window with
  that account's own profile so you sign in yourself. The app never asks for,
  sees, stores, or logs passwords or codes.
- **TikTok (beta)**: TikTok posting and view tracking are marked beta in the app
  and have not yet been tested against the live TikTok website.
- **Separate Python environment**: `autoclip/` has its own `pyproject.toml` and
  `uv.lock`.

## Report a Bug

The round button at the top right of each screen, and "Report a Bug" on the app's icon (on a Mac the Help menu and
the Dock menu, on Windows the Help menu and the taskbar menu), open a page that goes to publik. The page shows
everything that it sends: your text, the screenshots you add, your email address if you give it, the version, the
system, the pages you opened and the type of the last errors. No video, transcript, file name or link is added to it.

## Updates

publikclip updates itself. It checks `https://publikhq.com/api/updates/publikclip/latest.json`
10 s after launch and once a day, downloads the new version in the background, checks its
signature, and asks before it restarts. "Check for Updates..." is in the publikclip menu (macOS)
and in the Help menu (Windows), next to "publikclip Help". `PUBLIK_NO_AUTO_UPDATE=1` turns the automatic checks off.
A build from source updates to the next official release too. Details: [docs/updates.md](docs/updates.md).

## Layout

```
pipeline/   Python package: the entire processing pipeline + CLI
autoclip/   Local campaign clipping bot + app bridge (separate uv project)
app/        Tauri v2 desktop shell (React UI, Rust bridge, Python sidecars)
```

## Install from source (macOS)

You need four tools: git, [Node](https://nodejs.org), [Rust](https://rustup.rs),
and [uv](https://docs.astral.sh/uv/). Then:

```sh
git clone https://github.com/Blueturboguy07/publikclip.git
cd publikclip/app
npm install
npx tauri build --bundles app
ditto src-tauri/target/release/bundle/macos/publikclip.app /Applications/publikclip.app
open /Applications/publikclip.app
```

The app downloads its speech/audio models (~4-5 GB) on first run with a
progress UI, and fetches a caption-capable static ffmpeg automatically if the
machine has none. Scoring runs on publik API by default; Claude Code, your own
Gemini API key, or a local Ollama model (reduced scoring quality) are one tap
away in onboarding.

## Install from source (Windows)

You need [Rust](https://rustup.rs), the Visual Studio **Desktop development
with C++** build tools, [Node](https://nodejs.org), git, and
[uv](https://docs.astral.sh/uv/) (`winget install --id astral-sh.uv -e`).
Then, in PowerShell:

```powershell
git clone https://github.com/Blueturboguy07/publikclip.git
cd publikclip\app
npm.cmd install
node_modules\.bin\tauri.cmd build --bundles nsis
# run the installer it produces:
Start-Process (Get-ChildItem src-tauri\target\release\bundle\nsis -Filter *-setup.exe).FullName
```

First run behaves the same as on macOS: models download behind a progress
bar, and a caption-capable static ffmpeg is fetched automatically.

## Development

```sh
# pipeline
cd pipeline && uv sync --group dev --group pipeline && uv run python -m pytest
uv run publikclip run "https://www.youtube.com/watch?v=..."

# pick the brain per run: --llm publik (default), claude, gemini, or ollama
# publik API from a terminal, no GUI: PUBLIK_API_KEY=pk_live_... (optional
# PUBLIK_API_BASE_URL, default https://publikhq.com/api/v1); own key:
# PUBLIKCLIP_GEMINI_API_KEY=AIza...

# autoclip bot tests (CI subset is listed in autoclip/ci-tests.txt)
cd autoclip && uv run --frozen python -m pytest -q -p no:cacheprovider $(grep -v '^#' ci-tests.txt | tr -d '\r')

# app
cd app && npm install && npm run tauri dev
```

## License

AGPL-3.0-or-later. Portions adapted from other open-source projects; see
`VENDORED-LICENSES.md` for the full provenance list.
