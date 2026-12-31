# usage-meters

Plan usage meters for **Anthropic**, **OpenAI** (Codex) and **Google** (Antigravity) in the [Hermes Desktop](https://github.com/NousResearch/hermes-agent) status bar.

![Status bar with the three meters](docs/status-bar.png)

Each account gets one double ring:

- **outer ring**: the last-5-hours window, in the provider's colour (Anthropic `#DF735C`, Google `#4285F4`, OpenAI `#C4C7CC`);
- **inner ring**: the weekly window, in a darker shade of the same colour;
- both turn red at 90% or more.

When more than one live OAuth account is registered in Hermes for **Anthropic** or **OpenAI**, one meter is shown per account side by side in Hermes priority order, and the top of that provider's popover (and tooltip) shows each account's saved name from Hermes. Providers with a single account keep the compact header without an account name. Google stays single-account (`agy`).

The number next to the ring is the 5-hour percentage. Hover for a tooltip (percentage used, when it resets, weekly usage). Click for the full panel, one bar per window (5 h, weekly, per model):

![Usage panel](docs/popover.png)

A meter hides itself when its provider is not connected (or `agy` is not installed).

## A failed query is never shown as usage

- A value that cannot be read shows as **—**, never as 0 % or 100 %.
- After an error or a rate limit (HTTP 429) the last good value stays, dimmed and marked as old; `Retry-After` is honoured.
- A value whose window has already reset is dropped.

## Where the data comes from

| Provider | Source | Credential |
|---|---|---|
| Anthropic | `agent.account_usage.fetch_account_usage("anthropic")`; the response body is parsed by the plugin | the OAuth account already connected in Hermes |
| OpenAI | `fetch_account_usage("openai-codex")` | the Codex sign-in already done in Hermes |
| Google | `agy -p "/usage" --output-format json` (official CLI, headless mode) | the sign-in of `agy` itself |

The plugin never stores or logs a token or a cookie: credentials are resolved by Hermes (Anthropic, OpenAI) and by `agy` (Google), and the requests are made by them. For Google it follows Google's rules for using Antigravity from other tools: only the headless `-p` CLI, no internal APIs, no modified binary, no account pooling. `agy -p "/usage"` opens no conversation and spends no tokens.

## Why the plugin parses Anthropic's response itself

`GET api/oauth/usage` reports percentages from 0 to 100 (`"utilization": 1.0` is **1 %**). Hermes currently treats any value `<= 1` as a fraction and multiplies it by 100, so 1 % used reads as **100 %** ([hermes-agent#146280](https://github.com/NousResearch/hermes-agent/issues/146280)). The plugin takes the same response Hermes fetched and reads it without guessing the scale, from `limits[]` (which also carries per-model weekly limits) and the flat fields; if the two disagree, the window is shown as unknown. `/usage` and `hermes usage` are not affected by this plugin.

To get that response it subclasses `agent.account_usage._UsageAttempt`, a **private** Hermes object the body passes through (the access token is a parameter of that method; the plugin only forwards it to Hermes). If a Hermes update removes it, the plugin falls back to Hermes's normalized numbers and shows an exact `100` as unknown.

## Disclosures

What you may want to know before installing:

- **Network.** Through Hermes: the Anthropic OAuth usage endpoint and the ChatGPT/Codex usage endpoint. Through `agy`: whatever Google's CLI calls for `/usage`. The plugin makes no other network calls and sends no telemetry.
- **Shell command.** It runs `agy -p "/usage" --output-format json` (about 7 s, ~4 s of CPU) in `~/.hermes/plugin-data/usage-meters/`. Nothing else is executed.
- **Background work.** One short-lived thread per metered account refreshes an in-memory cache: Anthropic at most every 3 min, OpenAI every 90 s, Google every 5 min. The manual refresh button has a 15 s floor. Nothing is written to disk.
- **Multi-account discovery.** Reads the profile's credential pool through the public `agent.credential_pool` API for Anthropic and OpenAI (read-only queries when more than one account is present). Dead rows and API keys are skipped; duplicate Codex principals and duplicate tokens are counted once. Google is never pooled.
- **Status-bar height.** The desktop half injects one CSS rule that raises the app's status bar from `1.25rem` to `1.75rem` so the double rings fit. It is removed when the plugin is disabled. The SDK has no hook for the status-bar height yet.
- **Multi-profile gateways.** In a multiplexed gateway, the background thread enters the profile's credential scope through the public `agent.secret_scope` API before asking Hermes for usage.
- **No self-updater.** The plugin never fetches updates or replaces its own files. For manual clones, `scripts/update.sh` is an optional standalone helper that you run yourself.

## Install

From a clone (development):

```bash
git clone https://github.com/Grekto-dev/hermes-usage-meters ~/hermes-usage-meters
ln -s ~/hermes-usage-meters ~/.hermes/plugins/usage-meters
hermes plugins enable usage-meters
```

Then, in the desktop app: **Hermes Market → Plugins → ⋯ → Reload local plugins**, and switch **Usage meters** on (the desktop half is opt-in).

Requires Hermes `>=1.0.3`. `hermes plugins validate` warns about the private import described above.

## Updating

For manual git clones, run the standalone updater script:

```bash
~/hermes-usage-meters/scripts/update.sh --check   # check without modifying files
~/hermes-usage-meters/scripts/update.sh           # fast-forward pull, validate, and reload
```

Flags: `--check`, `--skip-validate`, `--skip-reload`, `--help`.

The script only performs fast-forward pulls (`git merge --ff-only`), refuses dirty or diverged checkouts, and tells you if `hermes gateway restart` is needed to load backend API changes. The plugin itself never runs this script.

## Tests

```bash
HERMES_HOME=$HOME/.hermes ~/.hermes/tools/python-3.14.9*/bin/python3 -I tests/test_plugin_api.py
# against your real accounts (prints percentages only):
HERMES_HOME=$HOME/.hermes ~/.hermes/tools/python-3.14.9*/bin/python3 -I tests/live_backend.py
hermes plugins validate .
```

## Layout

```
plugin.yaml              manifest
__init__.py              no-op register() (no tools or hooks)
dashboard/plugin_api.py  backend: /api/plugins/usage-meters/{usage,refresh}
desktop/plugin.js        status-bar rings, tooltip and panel (plugin SDK only)
scripts/update.sh        optional manual updater for git clones (never run by the plugin)
tests/fixtures/          real (trimmed) Anthropic response at 0.9 % used
```

## Languages

The UI follows the app language: English, Portuguese (`pt`, `pt-BR`) and Spanish are bundled.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
