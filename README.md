# openwebui-model-browser

Reconcile an OpenRouter model selection with what Open WebUI actually offers.

A model reaches Open WebUI's picker only when **two** things are true, and writing just one of them
silently does nothing:

1. its id is in the OpenRouter connection's `openai.api_configs[i].model_ids`, and
2. a row for it exists in Open WebUI's `model` table.

This module does both, refuses the writes that can destroy a credential, and never removes a model
the user did not ask it to remove. `model_browser.py` is standard library only.

## Status

Extracted from a working private homelab deployment, where it backs a dashboard page that browses
the OpenRouter catalogue and applies a selection to Open WebUI. Developed and tested against
**Open WebUI 0.13.5**. It is not a plugin: it talks to the admin HTTP API from outside, which is the
only way to do this without patching Open WebUI's frontend (see
[FINDINGS.md](FINDINGS.md#7-there-is-no-frontend-plugin-api-0135)).

This repository is a **published snapshot** of that module. The private deployment stays the source
of truth, so the two copies can drift; the tests here are the contract that matters. Treat the API
below as stable and the internals as free to change.

## Install

No dependencies. Python 3.9+.

    cp model_browser.py /your/project/
    pip install pytest && pytest        # 21 tests, no network

## Use

```python
from model_browser import OwuiClient, reconcile

client = OwuiClient("http://127.0.0.1:8080", token="<open-webui-api-token>")

catalogue = [
    {
        "id": "vendor/model",
        "name": "Vendor: Model",
        "description": "What the model does.",
        "in_per_mtok": 0.15,     # None when unknown; a router reports -1, which is not free
        "out_per_mtok": 0.60,
        "vision": True,
        "file": False,
    },
]

result = reconcile(
    client,
    catalogue=catalogue,
    selected=["vendor/model"],
    managed=[],      # ids this tool added previously, so it may remove them later
    removing=[],     # ids the user explicitly asked to remove
)
```

`result` carries `applied`, `removed`, `absent`, `failed`, `unknown_to_catalogue` and
`model_ids_after`, so a caller can report per-model failures instead of failing the whole apply.

`managed` and `removing` are not bookkeeping niceties - without them, unselecting a model deletes
models the user added by hand. See [FINDINGS.md](FINDINGS.md#6-consent-you-cannot-infer-ownership).

## What it refuses to do

- **Destroy a credential.** Open WebUI returns API keys unmasked and stores them verbatim, so the
  config round-trip is safe only while that holds. `assert_keys_not_masked` refuses the write if a
  key ever comes back masked, because writing it back would replace a live key with `sk-...abcd`.
- **Mistake HTML for data.** A wrong admin path returns the SPA with status **200**, not 404, so
  the client raises a named error instead of a bare JSON decode failure.
- **Drop metadata it did not set.** Updates copy the existing `meta` and `params`, so sub-agent
  configuration and feature flags survive.
- **Show an unknown price as free.** Only an exact `0/0` prints `(free)`; `None` prints `?`.

## Findings

[FINDINGS.md](FINDINGS.md) records what was actually measured against Open WebUI - the two-write
requirement, the admin-path traps, the unit traps, how keyed prices differ from the public
catalogue, and why ownership cannot be inferred. If you are building something adjacent, that
document is probably more useful than this code.

## License

MIT. See [LICENSE](LICENSE).
