# publikclip

**Long video in. Scored vertical clips out. Everything runs on your machine.**

publikclip is an open-source (AGPL-3.0) desktop app that takes a YouTube URL or a
horizontal video file and produces vertical 9:16 clips with:

- **Smart camera** — active-speaker-tracked crop paths, smoothed motion, hard cuts
  on speaker change, punch-ins fired by actual laughter and vocal energy
- **Word-accurate captions** — multiple styles, karaoke highlighting, prosodic
  emphasis (loud words get loud styling), `[laughs]` tags from real laughter detection
- **A virality score you can audit** — never a bare number: every clip ships with
  its subscores, which detectors fired, and every adjustment applied. LLM humor
  scores get discounted when no actual laughter corroborates them.
- **Music & SFX** — a local, CC-licensed library (import your own or pull from
  Freesound/Jamendo), auto-suggested from a genre/mood/energy brief derived
  from what's being said and how it sounds, with manual placement always
  available and music ducked under speech automatically
- **Optional real-outcomes loop** — connect your own Instagram (via your own Meta
  app, no middleman) and the scorer calibrates against how your clips actually perform

Every model — speech recognition, forced alignment, diarization, laughter
detection, audio tagging, face detection, active-speaker detection — runs
locally. The only network calls are the video download, 2–3 small LLM calls
(publik API by default — no key to paste; or bring your own Gemini key, or run
fully local via Ollama at reduced scoring quality) and a small usage count
(see [Usage counts](#usage-counts)).

## Status

Working end to end: hour-long podcast in, rendered/captioned/scored 9:16 clips
out, validated on real footage. The Instagram feedback loop ships in-app
(sync, clip↔Reel matching, snapshot history, automatic score calibration).
Builds are currently unsigned — install from source below, or follow the
guided install at [publikhq.com/publikclip](https://publikhq.com/publikclip).

Runs on macOS (Apple silicon) and Windows 10/11 x64. The Windows path is
validated on every push by the `windows` workflow: env resolve, full test
suite, NSIS build, silent install, and a launch of the installed app on a
clean VM.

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
  publik with publik API or straight to Google with your own Gemini key. With
  Ollama nothing leaves the computer.

## Remove publikclip

- macOS: move publikclip from Applications to the Trash, then delete the
  `.publikclip` folder in your home folder (models, tools and jobs, about 5 GB).
  In Finder, press Shift-Command-G and type `~/.publikclip`.
- Windows: Settings > Apps > publikclip > Uninstall. Tick "Delete the
  application data" to remove the `.publikclip` folder in your user folder too.

## Music & SFX

Every clip gets its own music/sfx track, backed by a local library at
`~/.publikclip/audio/` (files copied in, plus an index of tags/bpm/licence).
The library starts empty — fill it from your own files, or pull
Creative-Commons tracks from Freesound/Jamendo straight from the app.

- **Local import** — Library tab → **files**/**folder** opens a native
  picker. Kind (music vs. sfx) and tags are derived automatically; bpm is
  detected for music.
- **Online CC sources** — the Online tab searches Freesound (sound effects)
  and Jamendo (music), CC0-only by default. Both need a free API key, saved
  once in the app: [freesound.org/apiv2/apply](https://freesound.org/apiv2/apply/)
  and [devportal.jamendo.com](https://devportal.jamendo.com/) — the panel
  shows the signup link inline when a key is missing.
- **Suggestions** — **suggest audio** scores your library against the
  clip's music brief (genre/mood/bpm/energy) and the event timeline (cut
  boundaries, laughs), and proposes one music bed plus a few sfx stings.
  Suggested items show dashed on the track; accept one with its ✓, or
  delete it — nothing is ever auto-accepted.
- **Manual placement** — drag any library item onto the audio track,
  drag its edges to trim, drag its body to move it. Select an item for
  gain, fade in/out, loop, and duck controls.
- **Ducking** — music tagged to duck sidechains under speech automatically
  at render time (light/medium/heavy, from the clip's brief) so dialogue
  always stays legible; sfx never ducks.
- **Licence policy** — CC0 by default; a CC-BY item requires opting in
  ("allow attribution" in the Online tab) and is never silent about it — a
  `credits.txt` is written next to every rendered clip that uses one,
  listing its attribution. NC and ND licences are never fetched, full stop.

## Sign in with publik

publikclip opens with Sign in with publik. The first window asks you to sign
in in your browser; the app opens at once when you are signed in, with no pay
screen: scoring runs on publik API. When your publik usage is at zero, the app
shows publik's message and one link to get a plan. To use your own key (your
Gemini key, or Ollama) instead, click **Use my own key** under brain & keys at
any time. The publik module that does this is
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

## Report a Bug

The round button at the top right of each screen, and "Report a Bug" on the app's icon (on a Mac the Help menu and
the Dock menu, on Windows the Help menu and the taskbar menu), open a page that goes to publik. The page shows
everything that it sends: your text, the screenshots you add, your email address if you give it, the version, the
system, the pages you opened and the type of the last errors. No video, transcript, file name or link is added to it.

## Updates

publikclip updates itself. It checks `https://publikhq.com/api/updates/publikclip/latest.json`
10 s after launch and once a day, downloads the new version in the background, checks its
signature, and asks before it restarts. "Check for Updates…" is in the publikclip menu (macOS)
and in the Help menu (Windows), next to "publikclip Help". `PUBLIK_NO_AUTO_UPDATE=1` turns the automatic checks off.
A build from source updates to the next official release too. Details: [docs/updates.md](docs/updates.md).

## Layout

```
pipeline/   Python package — the entire processing pipeline + CLI
app/        Tauri v2 desktop shell (React UI, Python sidecar)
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

The app downloads its speech/audio models (~4–5 GB) on first run with a
progress UI, and fetches a caption-capable static ffmpeg automatically if the
machine has none. Scoring runs on publik API by default; your own Gemini API
key or a local Ollama model (reduced scoring quality) are one tap away in
onboarding.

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
cd pipeline && uv sync --group dev --group pipeline && uv run pytest
uv run publikclip run "https://www.youtube.com/watch?v=..."

# pick the brain per run: --llm publik (default) | gemini | ollama
# publik API from a terminal, no GUI: PUBLIK_API_KEY=pk_live_... (optional
# PUBLIK_API_BASE_URL, default https://publikhq.com/api/v1); own key:
# PUBLIKCLIP_GEMINI_API_KEY=AIza...

# app
cd app && npm install && npm run tauri dev
```

## License

AGPL-3.0-or-later. Portions adapted from other open-source projects — see
`VENDORED-LICENSES.md` for the full provenance list.
