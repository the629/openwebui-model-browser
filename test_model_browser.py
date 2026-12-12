"""Tests for model_browser.py.

reconcile() rewrites what users see in the Open WebUI model picker, through two writes that must
stay consistent: the connection's model_ids and the model row. A fake client records the calls, so
each guarantee is asserted without touching a live instance.
"""

import importlib.util
import os

import pytest

_here = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("model_browser", os.path.join(_here, "model_browser.py"))
mb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mb)


class FakeClient:
    """Records what reconcile() asked for. `model_ids` and rows are the two real side effects."""

    def __init__(self, model_ids=None, rows=None, fail_on=None):
        self.model_ids = list(model_ids or [])
        self.rows = dict(rows or {})
        self.fail_on = set(fail_on or [])
        self.calls = []

    def connection_config(self):
        return {
            "ENABLE_OPENAI_API": True,
            "OPENAI_API_BASE_URLS": ["http://127.0.0.1:8070/v1", "https://openrouter.ai/api/v1"],
            "OPENAI_API_KEYS": ["local-key", "sk-or-v1-test-key"],
            "OPENAI_API_CONFIGS": {"1": {"model_ids": list(self.model_ids)}},
        }

    def openrouter_index(self, cfg):
        for i, u in enumerate(cfg.get("OPENAI_API_BASE_URLS") or []):
            if "openrouter" in str(u).lower():
                return i
        return None

    def all_models(self):
        return [dict(v, id=k) for k, v in self.rows.items()]

    def upsert_model(self, form, existing):
        if form["id"] in self.fail_on:
            raise RuntimeError("boom")
        self.calls.append(("upsert", form["id"], existing))
        self.rows[form["id"]] = {k: form[k] for k in ("name", "meta", "params",
                                                      "base_model_id", "is_active")}
        return {}

    def deactivate_model(self, model_id, record):
        self.calls.append(("deactivate", model_id, None))
        if model_id in self.rows:
            self.rows[model_id]["is_active"] = False
        return {}

    def set_model_ids(self, cfg, idx, ids):
        self.calls.append(("set_model_ids", tuple(ids), None))
        self.model_ids = list(ids)
        return {}


CAT = [
    {"id": "a/one", "name": "A One", "description": "First model.",
     "in_per_mtok": 1.0, "out_per_mtok": 2.0, "vision": True, "file": False},
    {"id": "b/two", "name": "B Two", "description": "Second model.",
     "in_per_mtok": 0.02, "out_per_mtok": 0.2, "vision": False, "file": True},
]


def test_price_segment_matches_the_daily_sync_format():
    """The tooltip format must stay in one place, or two writers fight on every refresh."""
    assert mb.price_segment(2.0, 10.0) == "($2.00/$10.00)"
    assert mb.price_segment(0.02, 0.2) == "($0.02/$0.20)"
    assert mb.price_segment(0, 0) == "(free)"


def test_description_starts_with_the_prefix_the_price_sync_selects_on():
    """The prefix is the selection key, so a model created here must carry it."""
    d = mb.describe(CAT[0])
    assert d.startswith(mb.TIER_LABEL + " ")
    assert "($1.00/$2.00)" in d
    assert "First model." in d


def test_a_new_model_is_created_not_updated():
    c = FakeClient()
    r = mb.reconcile(c, CAT, ["a/one"], managed=[])
    upserts = [x for x in c.calls if x[0] == "upsert"]
    assert upserts and upserts[0][2] is False, "a model with no row must be created"
    assert r["applied"] == ["a/one"] and not r["failed"]


def test_an_existing_model_is_updated_in_place_so_its_extra_meta_survives():
    """A read-modify-write must not drop keys it did not set, e.g. subagents or defaultFeatureIds."""
    c = FakeClient(rows={"a/one": {"name": "A One", "base_model_id": None,
                                   "meta": {"description": "old", "subagents": {"model_ids": ["x"]},
                                            "defaultFeatureIds": ["memory"]},
                                   "params": {"temperature": 0.3}, "is_active": True}})
    mb.reconcile(c, CAT, ["a/one"], managed=[])
    saved = c.rows["a/one"]
    assert saved["meta"]["subagents"] == {"model_ids": ["x"]}, "extra meta must survive"
    assert saved["meta"]["defaultFeatureIds"] == ["memory"]
    assert saved["params"] == {"temperature": 0.3}
    assert "($1.00/$2.00)" in saved["meta"]["description"]


def test_apply_writes_both_places_because_one_alone_is_not_offered():
    """Measured: a row without a model_ids entry is NOT offered by /api/models."""
    c = FakeClient(model_ids=[])
    mb.reconcile(c, CAT, ["a/one"], managed=[])
    assert any(x[0] == "upsert" for x in c.calls), "model row must be written"
    assert any(x[0] == "set_model_ids" for x in c.calls), "model_ids must be written"
    assert "a/one" in c.model_ids


def test_unselecting_removes_it_from_both_places():
    c = FakeClient(model_ids=["a/one"], rows={"a/one": {"name": "A One", "meta": {},
                                                        "is_active": True}})
    r = mb.reconcile(c, CAT, [], managed=["a/one"])
    assert r["removed"] == ["a/one"]
    assert c.rows["a/one"]["is_active"] is False, "removal hides the row, it does not delete it"
    assert "a/one" not in c.model_ids


def test_it_will_not_remove_an_id_it_does_not_manage():
    """Unselecting must not strip ids added by hand in Open WebUI's admin UI."""
    c = FakeClient(model_ids=["a/one", "hand/added"])
    r = mb.reconcile(c, CAT, [], managed=["a/one"])
    assert "hand/added" in c.model_ids, "an unmanaged id must survive"
    assert r["removed"] == ["a/one"]


def test_an_explicit_removal_may_drop_a_hand_added_model():
    """Measured 2026-12-09: all 21 live picker ids were hand-added, so `managed` was empty and the
    tool could remove none of them. Clicking Remove is the consent that makes removal possible."""
    c = FakeClient(model_ids=["hand/added", "keep/me"])
    r = mb.reconcile(c, CAT, [], managed=[], removing=["hand/added"])
    assert r["removed"] == ["hand/added"]
    assert "hand/added" not in c.model_ids
    assert "keep/me" in c.model_ids, "a model nobody clicked Remove on must survive"


def test_an_explicit_removal_of_something_not_in_the_picker_is_harmless():
    c = FakeClient(model_ids=["a/one"])
    r = mb.reconcile(c, CAT, [], managed=[], removing=["never/there"])
    assert r["removed"] == []
    assert c.model_ids == ["a/one"]


def test_selected_wins_over_removing_so_a_contradiction_cannot_delete_a_wanted_model():
    c = FakeClient(model_ids=["a/one"], rows={"a/one": {"name": "A One", "meta": {},
                                                        "is_active": True}})
    r = mb.reconcile(c, CAT, ["a/one"], managed=[], removing=["a/one"])
    assert r["removed"] == []
    assert "a/one" in c.model_ids


def test_a_removal_is_not_reported_done_when_the_connection_write_fails():
    """A deactivated row still in model_ids is still offered, so calling it removed would clear the
    retry queue for something users can still see."""
    class BadIds(FakeClient):
        def set_model_ids(self, cfg, idx, ids):
            raise RuntimeError("config write failed")

    c = BadIds(model_ids=["a/one"], rows={"a/one": {"name": "A One", "meta": {},
                                                    "is_active": True}})
    r = mb.reconcile(c, CAT, [], managed=[], removing=["a/one"])
    assert r["removed"] == [], "a failed config write must not be reported as a removal"
    assert [f["id"] for f in r["failed"]] == ["(connection model_ids)"]


def test_a_queued_removal_for_an_absent_model_is_reported_so_it_can_be_cleared():
    """An id that is not in the picker cannot be removed, so it must be reported as absent -
    otherwise it stays queued forever and the card reads "Undo" with nothing to undo."""
    c = FakeClient(model_ids=["a/one"])
    r = mb.reconcile(c, CAT, [], managed=[], removing=["never/there"])
    assert r["removed"] == []
    assert r["absent"] == ["never/there"]
    assert c.model_ids == ["a/one"]


def test_an_unknown_price_is_not_reported_as_free():
    """None means unknown, not zero: a router pseudo-model reports pricing -1, which normalise maps
    to None. `not None` is truthy, so the old form wrote "(free)" for a price nobody knew."""
    assert mb.price_segment(None, None) == "($?/$?)"
    assert mb.price_segment(0, 0) == "(free)"
    assert mb.price_segment(0.02, 0.2) == "($0.02/$0.20)"


def test_a_model_missing_from_the_catalogue_is_reported_not_invented():
    c = FakeClient()
    r = mb.reconcile(c, CAT, ["a/one", "gone/model"], managed=[])
    assert r["applied"] == ["a/one"]
    assert r["unknown_to_catalogue"] == ["gone/model"]
    assert "gone/model" not in c.model_ids


def test_one_failure_does_not_abort_the_rest():
    c = FakeClient(fail_on={"a/one"})
    r = mb.reconcile(c, CAT, ["a/one", "b/two"], managed=[])
    assert r["applied"] == ["b/two"]
    assert [f["id"] for f in r["failed"]] == ["a/one"]


def test_the_connection_write_refuses_a_masked_key():
    """The credential is the only access to the paid models: never write a masked value over it."""
    class Masked(FakeClient):
        def connection_config(self):
            cfg = super().connection_config()
            cfg["OPENAI_API_KEYS"] = ["local-key", "sk-...abcd"]
            return cfg

    c = Masked()
    with pytest.raises(RuntimeError):
        mb.reconcile(c, CAT, ["a/one"], managed=[])


def test_no_openrouter_connection_is_an_error_not_a_silent_success():
    class NoConn(FakeClient):
        def openrouter_index(self, cfg):
            return None

    r = mb.reconcile(NoConn(), CAT, ["a/one"], managed=[])
    assert r.get("error") and not r.get("applied")


def test_a_wrong_path_reports_the_path_not_a_json_decode_error(monkeypatch):
    """OWUI's SPA fallback answers 200 with HTML for unknown paths.

    Measured 2026-12-09: /api/v1/openai/config returned index.html with status 200, and the raw
    json error ("Expecting value: line 1 column 1") pointed at nothing useful. The client now says
    which path was wrong.
    """
    class FakeResp:
        def read(self):
            return b"<!doctype html><html></html>"
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: FakeResp())
    c = mb.OwuiClient("http://x", "tok")
    with pytest.raises(RuntimeError) as e:
        c.connection_config()
    assert "/openai/config" in str(e.value)
    assert "non-JSON" in str(e.value)


def test_an_empty_image_url_is_omitted_not_sent_as_blank():
    """ModelMeta validates these as URLs / internal files; "" is a 422, not "no image".

    Measured 2026-12-09 on the first real apply: {"msg": "Value error, Invalid background image URL:
    must reference an internal file."} - and the failure left the model in model_ids with no row.
    """
    form = mb.model_form({"id": "a/one", "name": "A", "description": "d",
                          "in_per_mtok": 1.0, "out_per_mtok": 2.0}, None)
    assert "background_image_url" not in form["meta"]
    assert "profile_image_url" not in form["meta"]


def test_existing_image_urls_are_preserved_when_they_are_real():
    """A model that already has an image must not lose it to the safety check above."""
    form = mb.model_form({"id": "a/one", "name": "A", "description": "d",
                          "in_per_mtok": 1.0, "out_per_mtok": 2.0},
                         {"meta": {"profile_image_url": "https://example.com/x.png"}})
    assert form["meta"]["profile_image_url"] == "https://example.com/x.png"


def test_a_failed_row_write_does_not_add_the_id_to_model_ids():
    """Measured 2026-12-09: model_ids was written for a model whose row create failed with 422.

    That state is routable-but-invisible: the model is offered by the connection while having no
    overlay, so nobody can select it and no tooltip exists. The id may only be added once the row
    exists.
    """
    c = FakeClient(model_ids=[], fail_on={"a/one"})
    r = mb.reconcile(c, CAT, ["a/one"], managed=[])
    assert r["applied"] == []
    assert "a/one" not in c.model_ids, "an id without an overlay row must not be added"
    assert [f["id"] for f in r["failed"]] == ["a/one"]
