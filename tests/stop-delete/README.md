# Stop and delete: tests at the real app

`rules.test.mjs`, `page.test.mjs` and `pipeline.test.mjs` start the real app (debug build), look
at its real page and press its real buttons. They need a Mac with a person signed in at the
screen, and open small windows. The rules are in `docs/INVARIANTS.md`; each has one test with its
id, generated input and a fixed seed.

| File | What stands in | What is real |
| --- | --- | --- |
| `rules.test.mjs` | the pipeline (`fake_uv.py`: trees of rude processes) | the app's commands, `ps`, the disk |
| `page.test.mjs` | the pipeline, the system's own dialogs | the page and the app |
| `pipeline.test.mjs` | the network (it is dead) | the page, the app, the pipeline, ffmpeg |
| `restyle.test.mjs` | the pipeline | the page and the app: the way back to an old style |
| `update.test.mjs` | the pipeline, the installer, the system's question | the app, with the update path of Windows |

`update.test.mjs` needs its own build, which `build_as_windows.mjs` makes from a copy: the Windows
branches of `src/updates.rs` compiled on a Mac, and an updater plugin that ends the app as on
Windows (hook, installer, `std::process::exit(0)`). It proves the order: first the app's work ends,
then the installer starts. It cannot prove what only Windows has: that `taskkill` ends uv, Python
and ffmpeg, that Windows lets go of `uv.exe` in time, and the real installer. Without the build
the file is skipped.

FILE-1, FILE-2, STOP-5, STOP-7, WAIT-1 and WAIT-2 are in `pipeline/tests/test_stop_anywhere.py`
and `pipeline/tests/test_transcribe_waits.py` (pytest). A cancelled restyle or camera change is in
`test_restyle_cancel.py`, the word data in `test_word_data_waits.py`, and every other download of a
run in `test_first_use_waits.py`.

```sh
# one time: a build with its own bundle id, that asks the test for its page
cd app && npm ci && mkdir -p dist src-tauri/resources && touch dist/index.html
cd src-tauri && TAURI_CONFIG='{"identifier":"com.publikhq.publikclip.stoptest","build":{"devUrl":"http://localhost:14391"}}' cargo build --locked
cd ../../pipeline && uv sync --group dev --group pipeline     # for pipeline.test.mjs

cd ../tests/stop-delete
PUBLIKCLIP_FFMPEG=/path/to/ffmpeg-with-subtitles node --test --test-concurrency=1 '*.test.mjs'

# one time, for update.test.mjs: a second build (an empty folder, about 1 GB)
STOPTEST_APP_AS_WINDOWS=$(node build_as_windows.mjs /tmp/as-windows) node --test update.test.mjs
```

`STOPTEST_APP` names another build of the app, `STOPTEST_KEEP=1` keeps the folders of a test.
Ports 14391, 14392 and 14393 must be free. Each test has its own home; `~/.publikclip` is never touched.
`PUBLIKCLIP_SLOW_TESTS=1` adds the WAIT-1 tests in real time (about 10 minutes) to the pytest run.
