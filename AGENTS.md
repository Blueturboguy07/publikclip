# publikclip for agents

The desktop shell is `app/` (Tauri 2, React); the pipeline is `pipeline/` (Python, uv).
The publik module is `app/src-tauri/src/publik.rs`; its Tauri window and the status
commands are `app/src-tauri/src/publik_gate.rs`.

## publik API
- Base URL: https://publikhq.com/api/v1 (OpenAI Chat Completions, Responses, Anthropic Messages)
- Models: publik-fast, publik-balanced, publik-smart only; never a vendor model name
- Sign in with publik: the publik module's gate runs at start-up, before the first screen; it also sends usage telemetry
- Key: per-install `pk_` from POST /installs, stored at the publik credential path; env PUBLIK_API_KEY / PUBLIK_API_BASE_URL override
- App token: publik-app-token.txt (public by design, committed) or PUBLIK_APP_TOKEN
- 402: show error.message plus error.top_up_url only
- Never print or log a key
- Docs: https://publikhq.com/llms.txt, https://publikhq.com/developers, https://publikhq.com/skills/api.md

## Own-agent path (`autoclip app next`)

Any agent can set up and run the posting bot from an empty `AUTOCLIP_HOME` without guessing commands. Every `autoclip app <verb>` command prints one JSON object on stdout and exits `0`.

Start with:

```bash
autoclip app next
```

`autoclip app next` is strictly read-only (never creates files or takes locks) and returns `stage`, `human_required`, `why_human`, exact `commands` to run next, and `all_steps` from an empty home to a running bot:

1. **Browser check / one-time install (agent):** `autoclip app browser-status`, and if `ready` is `false`, `autoclip app browser-install` (priority: Chrome -> Edge on Windows -> Playwright Chromium).
2. **Choose AI engine (agent):** `autoclip app set-llm --engine claude` (`publik`, `claude`, `gemini`, or `ollama`).
3. **Connect account (human signs in once in the visible browser window):** `autoclip app account-signin-start --platform youtube` (or `instagram`, `tiktok`; pass `--id <id>` to re-auth an existing row), then poll `autoclip app account-signin-status --session <session_id>`. If `status` is `pick_channel` (YouTube with several channels), run `autoclip app account-signin-pick --session <session_id> --channel-id <UC...>`. Passwords never pass through `autoclip`.
4. **Headless session check (agent):** `autoclip app account-check --id <account_id>`.
5. **Confirm posting once with the human, then enable:** `autoclip app account-set --id <account_id> --posting true` (new accounts always start with `posting: false`).
6. **Start or stop bot (agent):** `autoclip app bot-start`, `autoclip app status`, `autoclip app bot-stop`.

For isolated testing with zero real platforms or accounts, point `AUTOCLIP_HOME` at a temp dir and set `AUTOCLIP_LOGIN_URL_YOUTUBE`, `AUTOCLIP_LOGIN_URL_INSTAGRAM`, or `AUTOCLIP_LOGIN_URL_TIKTOK` to local fake sign-in pages.
