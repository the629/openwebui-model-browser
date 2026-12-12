# Findings: getting OpenRouter models into the Open WebUI picker

Measured against a self-hosted **Open WebUI 0.13.5** instance. Dates are given because catalogue
sizes move daily. Where a file and line are cited, the line number is for that version.

## 1. Two writes, and one alone is silently useless

`GET /api/models` offers a model only when **both** exist:

- its id in `openai.api_configs[i].model_ids` for the OpenRouter connection, and
- a row in the `model` table (the workspace overlay: description, capabilities, access, is_active).

Measured 2026-12-09:

| Model | `model` row | in `model_ids` | Offered by `/api/models` |
|---|---|---|---|
| `google/gemini-3.8-flash` | yes | **no** | **no** |
| `anthropic/claude-sonnet-5.5` | yes | yes | yes |

Writing only the row produces a model nobody can select. Writing only `model_ids` produces a
routable model with no tooltip and no access control. This is the fact the module is built around.

## 2. The admin path is `/openai`, not `/api/v1/openai`

The OpenRouter connection config lives on the `openai` router, mounted at `/openai`
(`main.py:824`). A wrong prefix does not return 404: the SPA fallback answers **200 with
`index.html`**, which then fails as `JSONDecodeError: Expecting value: line 1 column 1`. That error
reads like a broken client and is actually a wrong URL.

Model creation has the same trap: `/api/v1/models/create`, not `/models/create`.

## 3. Config round-trips are safe today, and that is load-bearing

`GET /openai/config` returns `OPENAI_API_KEYS` **unmasked** (`routers/openai.py:229`), and
`POST /openai/config/update` stores whatever it is given, verbatim. That combination is what makes a
read-modify-write of `model_ids` safe at all.

It is also the one unrecoverable failure mode. If the GET ever starts masking, a naive round-trip
writes `sk-...abcd` over the real key and locks every user out of the paid models. So the check
belongs at **read** time, before any decision to write - a write is not the only path that carries a
bad value back.

## 4. Two unit traps

- `model.updated_at` is in **seconds**. Writing milliseconds silently reorders the picker.
- `meta.background_image_url = ""` is a **422** ("must reference an internal file"). Omit the key
  rather than sending an empty string; the update endpoint restores it from the stored row, and
  create accepts it absent.

## 5. Prices: the public catalogue is the wrong source

`GET /api/v1/models` **with** an API key returns an account-scoped answer. Provider restrictions
(ZDR routing, allow/deny lists) remove endpoints, so the effective price is the cheapest *permitted*
endpoint, not the public headline.

Measured 2026-12-09 on one account: **264 keyed models vs 475 public**. Across the 21 rows actually
in that picker, public and keyed differed on **2, both times understating**:

| Model | Public | Keyed |
|---|---|---|
| `qwen/qwen4-35b-a3b` | 0.024 / 0.144 | 0.06 / 0.36 |
| `z-ai/glm-5.3-flash` | 0.042 / 0.184 | 0.105 / 0.34 |

A price taken from the public catalogue can therefore be wrong in the encouraging direction. Use the
keyed response, and still treat it as the account headline rather than a per-provider quote: ZDR
endpoints for one model in that set spanned 0.03-0.12.

A router pseudo-model reports `pricing = -1`, meaning **variable**, not free. Normalise that to
`None` and print unknown.

## 6. Consent: you cannot infer ownership

The obvious removal rule - "remove whatever is no longer selected" - deletes models the user added
by hand. Measured 2026-12-09: **all 21** models in the picker had been added manually, so a
`managed`-set policy had zero authority and could never remove anything.

The rule that works is two-tier:

- remove ids this tool added (`managed`), and
- remove unmanaged ids **only** when the user explicitly queued them (`removing`).

The click is the authorisation. Keep the two sets mutually exclusive: a request carrying both is a
**400**, refusing rather than guessing which intent wins for a destructive write. A removal that
fails stays queued so the next apply retries it.

## 7. There is no frontend plugin API (0.13.5)

Open WebUI exposes backend extension points - Functions of type `Filter`, `Pipe`, `Action`, `Tool` -
which load at startup, so any change needs a container restart. It exposes no hook for adding an
admin page or a catalogue panel to the SPA.

Consequence: a browse-and-select UI cannot be a plugin without patching the frontend source and
rebasing that patch on every upstream release. An external page calling the admin API needs no
patches at all. That is why this is a library rather than a plugin.

## 8. Upstream contributions

An unsolicited pull request was closed by the project's contribution bot within a minute. Their
template requires a checkbox asserting that a maintainer asked for the change. Treat the issue
tracker as the place for bug reports, and plan on feature work staying local.

## Reproducing

These are one account, one version, one date. Re-derive before relying on them: the catalogue moves
daily, and `/api/v1/models` answers differently with and without a key.
