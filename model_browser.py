"""Reconcile the OpenRouter model selection with what Open WebUI actually offers.

Drop-in module: standard library only, and the only I/O is `OwuiClient`. Import it from a
dashboard, a CLI, or a cron job; `reconcile()` is the whole policy and the tests here pin it.

THE ONE FACT THAT DRIVES THE DESIGN (measured against Open WebUI 0.13.5)

A model reaches the picker only when BOTH of these are true:

  1. its id is in the OpenRouter connection's `openai.api_configs[i].model_ids`, and
  2. a row for it exists in the `model` table (the workspace overlay: description, capabilities,
     access grants, is_active).

Measured proof, not inference: `google/gemini-3.8-flash` had a `model` row but was absent from
`model_ids`, and `GET /api/models` did NOT offer it. `anthropic/claude-sonnet-5.5` had both and WAS
offered. So a tool that writes only the model row produces a row nobody can select, and a tool that
writes only `model_ids` produces a routable model with no tooltip or access control.

WHY THE API AND NOT SQLITE

`POST /api/v1/openai/config/update` writes `OPENAI_API_KEYS` verbatim, and `GET
/api/v1/openai/config` returns the raw stored values with no masking (verified in
`routers/openai.py:229`). So a read-modify-write round-trip cannot corrupt the credential - which is
the failure this design has to avoid, because that key is the only access to the paid models.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

OPENROUTER_URL_HINT = "openrouter"
# Stamped on every description this tool writes, and doubles as the selection key for anything else
# that maintains these rows - keep it stable once models are in the picker. "ZDR" is OpenRouter's
# zero-data-retention routing; adjust the label to suit your own deployment.
TIER_LABEL = "Cloud (OpenRouter, ZDR)."


def price_segment(in_per_mtok, out_per_mtok) -> str:
    """`($0.02/$0.20)` per million tokens.

    Keep this the only producer of the price string. If a nightly sync also writes prices (say into
    `meta.description`), import this function instead of re-implementing the format - two
    implementations drift and then overwrite each other on every refresh.

    `None` means unknown, not free.
    """
    def money(v):
        if v is None:
            return "?"
        if v >= 0.01:
            return "%.2f" % v
        if v > 0:
            return ("%.6f" % v).rstrip("0")
        return "0.00"

    # Only an exact zero pair is free. `None` means unknown - a router pseudo-model reports
    # pricing -1 and normalise maps that to None - and `not None` is truthy, so the old form
    # wrote "(free)" for a model whose price was simply not known.
    if in_per_mtok == 0 and out_per_mtok == 0:
        return "(free)"
    return "($%s/$%s)" % (money(in_per_mtok), money(out_per_mtok))


def describe(model: dict) -> str:
    """The tooltip text: tier label, price, then the catalogue description.

    Every description starts with `TIER_LABEL`, which makes that prefix a selection key: any other
    tool that maintains these rows (a nightly price refresh, for instance) can find exactly the
    models this one manages by matching it, with no extra bookkeeping.
    """
    desc = (model.get("description") or "").strip().replace("\n", " ")
    if len(desc) > 400:
        desc = desc[:397].rstrip() + "\u2026"
    seg = price_segment(model.get("in_per_mtok"), model.get("out_per_mtok"))
    return ("%s %s %s" % (TIER_LABEL, seg, desc)).strip()


def model_form(model: dict, existing: dict | None) -> dict:
    """The POST body for /api/v1/models/model/update.

    Fields are copied from `existing` when it is there, so a read-modify-write cannot silently reset
    capabilities, knowledge or params. `meta` keeps its extra keys because ModelMeta is
    extra='allow' - verified with a round-trip that produced zero diffs outside the description.
    """
    meta = dict((existing or {}).get("meta") or {})
    meta["description"] = describe(model)
    caps = dict(meta.get("capabilities") or {})
    # Only assert what the catalogue actually states.
    caps["vision"] = bool(model.get("vision"))
    caps["file_upload"] = bool(model.get("file"))
    caps["citations"] = True
    meta["capabilities"] = caps
    # Do NOT default the image fields to "": ModelMeta validates them as URLs / internal file refs,
    # and an empty string is a 422 ("Invalid background image URL: must reference an internal
    # file"). Measured 2026-12-09 on the first apply attempt. Omitting the key is safe because the
    # update endpoint restores it from the stored row, and create accepts it absent.
    for k in ("profile_image_url", "background_image_url"):
        if meta.get(k) == "":
            meta.pop(k)
    return {
        "id": model["id"],
        "name": (existing or {}).get("name") or model.get("name") or model["id"],
        "base_model_id": None,
        "meta": meta,
        "params": (existing or {}).get("params") or {},
        "is_active": True,
    }


def assert_keys_not_masked(cfg: dict) -> None:
    """Refuse to proceed if any stored key looks truncated or masked.

    `get_openai_config` returns raw values today (verified: routers/openai.py:229 does no masking),
    so this should never fire. It exists because the one unrecoverable failure here is writing a
    masked string over a live credential: `POST /openai/config/update` stores OPENAI_API_KEYS
    verbatim, so the round-trip would replace the real key with 'sk-...abcd' and lock every user
    out of the paid models.

    Checked at READ time, before any decision to write, because a write is not the only path that
    could carry a bad value back.
    """
    for k in (cfg.get("OPENAI_API_KEYS") or []):
        if not k:
            continue
        if "..." in k or "\u2026" in k or set(k) == {"*"} or "***" in k:
            raise RuntimeError(
                "refusing to write: an Open WebUI API key came back masked (%r). Writing it back "
                "would destroy the credential; fix the read path instead." % (k[:6] + "..."))


class OwuiClient:
    """Minimal Open WebUI admin client. Reads the API token from the caller; never stores it."""

    def __init__(self, base_url: str, token: str, timeout: float = 25.0):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def _call(self, path: str, payload=None, method="GET"):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self._token)
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = resp.read()
        if not body:
            return {}
        # A wrong path does not 404 in this app: the SPA fallback answers 200 with index.html.
        # Measured 2026-12-09 on /api/v1/openai/config. Decoding that as JSON yields a confusing
        # "Expecting value: line 1 column 1", so name the real cause instead.
        if body.lstrip()[:1] not in (b"{", b"["):
            raise RuntimeError(
                "Open WebUI returned non-JSON for %s - the path is probably wrong (the SPA "
                "fallback serves HTML with status 200)" % path)
        return json.loads(body)

    # ---- connection config (the model_ids half) ----
    # NOTE the path: the openai router is mounted at '/openai' (main.py:824), NOT under /api/v1.
    # Measured 2026-12-09: /api/v1/openai/config returns the SPA HTML with status 200, so a wrong
    # prefix fails as a JSON decode error rather than a 404 - which is easy to misread as a bug
    # in the client.
    def connection_config(self) -> dict:
        return self._call("/openai/config")

    def openrouter_index(self, cfg: dict) -> int | None:
        urls = cfg.get("OPENAI_API_BASE_URLS") or []
        for i, u in enumerate(urls):
            if OPENROUTER_URL_HINT in str(u).lower():
                return i
        return None

    def set_model_ids(self, cfg: dict, idx: int, ids: list[str]) -> dict:
        """Write back the WHOLE config with one entry's model_ids replaced.

        The keys are returned unchanged because get_openai_config does no masking; the assertion
        refuses the write if that ever changes.
        """
        assert_keys_not_masked(cfg)
        keys = list(cfg.get("OPENAI_API_KEYS") or [])
        cfgs = dict(cfg.get("OPENAI_API_CONFIGS") or {})
        entry = dict(cfgs.get(str(idx)) or {})
        entry["model_ids"] = sorted(set(ids))
        cfgs[str(idx)] = entry
        body = {
            "ENABLE_OPENAI_API": cfg.get("ENABLE_OPENAI_API"),
            "OPENAI_API_BASE_URLS": cfg.get("OPENAI_API_BASE_URLS") or [],
            "OPENAI_API_KEYS": keys,
            "OPENAI_API_CONFIGS": cfgs,
        }
        return self._call("/openai/config/update", body, "POST")

    # ---- model rows (the overlay half) ----
    def all_models(self) -> list[dict]:
        out = self._call("/api/v1/models/all")
        return out if isinstance(out, list) else (out.get("data") or [])

    def upsert_model(self, form: dict, existing: bool) -> dict:
        path = "/api/v1/models/model/update" if existing else "/api/v1/models/create"
        return self._call(path, form, "POST")

    def deactivate_model(self, model_id: str, record: dict) -> dict:
        """Hide a model from the picker without deleting it, so the choice is reversible."""
        form = {
            "id": record["id"],
            "name": record.get("name") or record["id"],
            "base_model_id": record.get("base_model_id"),
            "meta": record.get("meta") or {},
            "params": record.get("params") or {},
            "is_active": False,
        }
        return self._call("/api/v1/models/model/update", form, "POST")


def reconcile(client: OwuiClient, catalogue: list[dict], selected: list[str],
              managed: list[str], removing=None) -> dict:
    """Make the picker match `selected`.

    `managed` is the set of ids this tool added, so unselecting may remove them. Without it,
    unselecting would also strip ids added by hand in Open WebUI's own admin UI - which is not this
    tool's to undo.

    `removing` is the set the user explicitly asked to remove. In a real deployment every model in
    the picker was hand-added, so `managed` was empty and that rule alone could never remove
    anything. The explicit request is the consent: an unmanaged id may be dropped, but only when it
    was named, never inferred.
    """
    by_id = {m["id"]: m for m in catalogue}
    cfg = client.connection_config()
    # Read-time check: before deciding anything, refuse a config whose keys look masked. Placing it
    # here means it fires even when no write would have been attempted.
    assert_keys_not_masked(cfg)
    idx = client.openrouter_index(cfg)
    if idx is None:
        return {"error": "no OpenRouter connection found in Open WebUI", "applied": [],
                "removed": [], "failed": []}

    current_ids = list(((cfg.get("OPENAI_API_CONFIGS") or {}).get(str(idx)) or {})
                       .get("model_ids") or [])
    rows = {m.get("id"): m for m in client.all_models()}

    applied, removed, failed = [], [], []
    wanted = [i for i in selected if i in by_id]
    missing_from_catalogue = [i for i in selected if i not in by_id]

    # 1. Write the model rows (overlay) for everything selected.
    for mid in wanted:
        try:
            client.upsert_model(model_form(by_id[mid], rows.get(mid)), existing=mid in rows)
            applied.append(mid)
        except Exception as e:  # noqa: BLE001
            failed.append({"id": mid, "error": "%s: %s" % (type(e).__name__, e)})

    # 2. Remove: what this tool manages and the user has un-ticked, plus anything the user
    # explicitly clicked Remove on. `selected` wins over `removing` so a contradictory state can
    # never delete a model someone is asking to keep (the server keeps the two lists exclusive).
    # The ids whose ROW was deactivated, and the ids that will actually leave model_ids. They are
    # separate because a model is only really removed when BOTH succeed: a deactivated row that is
    # still in model_ids stays offered, and a model dropped from model_ids whose row write failed
    # would be reported gone while still routable. `removed` is therefore only populated after the
    # connection write, below - otherwise a failed config write leaves the caller thinking the
    # removal is done and clearing it from the retry queue.
    row_dropped = []
    to_drop = []
    for mid in list(managed or []) + list(removing or []):
        if mid in current_ids and mid not in selected and mid not in to_drop:
            to_drop.append(mid)
    for mid in to_drop:
        try:
            if mid in rows:
                client.deactivate_model(mid, rows[mid])
            row_dropped.append(mid)
        except Exception as e:  # noqa: BLE001
            failed.append({"id": mid, "error": "remove: %s: %s" % (type(e).__name__, e)})

    # 3. Only then touch model_ids, and only for models whose row write SUCCEEDED.
    # Measured 2026-12-09: the first apply attempt wrote model_ids for a model whose row create had
    # failed with 422, leaving it routable-but-invisible. Adding an id is only safe once its overlay
    # exists, so `wanted` is filtered down to `applied` here. The same care applies in reverse: only
    # ids whose row write succeeded are dropped from model_ids.
    config_ok = True
    new_ids = sorted(set(current_ids) | set(applied))
    new_ids = [i for i in new_ids if i not in row_dropped]
    try:
        if new_ids != sorted(current_ids):
            client.set_model_ids(cfg, idx, new_ids)
    except Exception as e:  # noqa: BLE001
        config_ok = False
        failed.append({"id": "(connection model_ids)", "error": "%s: %s" % (type(e).__name__, e)})

    # A queued removal for an id that is not in the picker cannot act on anything: report it so the
    # caller can clear it from the queue instead of re-asking forever.
    absent = [i for i in list(removing or []) if i not in current_ids and i not in selected]

    removed = list(row_dropped) if config_ok else []
    return {"applied": applied, "removed": removed, "absent": absent, "failed": failed,
            "unknown_to_catalogue": missing_from_catalogue,
            "model_ids_after": new_ids}
