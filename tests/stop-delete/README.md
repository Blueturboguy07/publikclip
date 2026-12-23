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

FILE-1, FILE-2, STOP-5, STOP-7, WAIT-1 and WAIT-2 are in `pipeline/tests/test_stop_anywhere.py`
and `pipeline/tests/test_transcribe_waits.py` (pytest).

```sh
# one time: a build with its own bundle id, that asks the test for its page
cd app && npm ci && mkdir -p dist src-tauri/resources && touch dist/index.html
cd src-tauri && TAURI_CONFIG='{"identifier":"com.publikhq.publikclip.stoptest","build":{"devUrl":"http://localhost:14391"}}' cargo build --locked
cd ../../pipeline && uv sync --group dev --group pipeline     # for pipeline.test.mjs

cd ../tests/stop-delete
PUBLIKCLIP_FFMPEG=/path/to/ffmpeg-with-subtitles node --test --test-concurrency=1 '*.test.mjs'
```

`STOPTEST_APP` names another build of the app, `STOPTEST_KEEP=1` keeps the folders of a test.
Port 14391 and 14392 must be free. Each test has its own home; `~/.publikclip` is never touched.
`PUBLIKCLIP_SLOW_TESTS=1` adds the WAIT-1 test in real time (about 3 minutes) to the pytest run.
