"""Conventions of the dbt project, checked from its manifest so they cannot erode quietly:
layer naming, documentation, and the tests every model must carry."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from mim.config import DBT_DIR
from mim.dbt_runner import invoke

PREFIXES = {"staging": ("stg_",), "intermediate": ("int_",), "marts": ("dim_", "fct_")}


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    # parsing renders the profile but never connects
    os.environ.setdefault("MIM_TRANSFORMER_URL", "postgresql://mim_transformer@localhost/none")
    invoke("parse", "--quiet")
    return json.loads((DBT_DIR / "target" / "manifest.json").read_text(encoding="utf-8"))


def _models(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return [n for n in manifest["nodes"].values()
            if n["resource_type"] == "model" and n["package_name"] == "menu_inflation"]  # fmt: skip


def _tests_by_model(manifest: dict[str, Any]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for node in manifest["nodes"].values():
        if node["resource_type"] == "test":
            kind = (node.get("test_metadata") or {}).get("name", "singular")
            for parent in node["depends_on"]["nodes"]:
                out.setdefault(parent, set()).add(kind)
    return out


def test_models_live_in_their_layer_and_are_named_for_it(manifest: dict[str, Any]) -> None:
    for model in _models(manifest):
        layer = model["fqn"][1]
        assert layer in PREFIXES, f"{model['name']} is outside staging/intermediate/marts"
        assert model["name"].startswith(PREFIXES[layer]), f"{model['name']} is misnamed for {layer}"
        assert model["schema"] == ("marts_build" if layer == "marts" else layer)


def test_layers_only_read_from_the_layer_below(manifest: dict[str, Any]) -> None:
    for model in _models(manifest):
        layer = model["fqn"][1]
        parents = [p.split(".") for p in model["depends_on"]["nodes"]]
        if layer == "staging":
            assert all(p[0] in ("source", "seed") for p in parents), model["name"]
        else:
            assert all(p[0] != "source" or p[2] == "ops" for p in parents), (
                f"{model['name']} reads a raw source directly; go through staging"
            )
        if layer != "marts":
            assert not any(p[-1].startswith(("dim_", "fct_")) for p in parents), model["name"]


def test_every_model_is_documented_and_tested(manifest: dict[str, Any]) -> None:
    tests = _tests_by_model(manifest)
    unit_tested = {u["depends_on"]["nodes"][0] for u in manifest["unit_tests"].values()}
    for model in _models(manifest):
        assert model["description"].strip(), f"{model['name']} has no description"
        kinds = tests.get(model["unique_id"], set())
        assert kinds & {"unique", "unique_combination_of_columns"}, (
            f"{model['name']} has no uniqueness test"
        )
        if model["fqn"][1] == "marts":
            assert model["config"]["contract"]["enforced"], f"{model['name']} has no contract"
            assert all(c["description"].strip() for c in model["columns"].values()), (
                f"{model['name']} has an undocumented column"
            )
            assert any(c["type"] == "primary_key" for c in model["constraints"]), model["name"]
    # the rules that carry the project each have a unit test
    for name in ("int_capture_items", "int_menu_items__as_of_cursor", "int_item_key_links",
                 "int_item_versions", "fct_item_changes", "fct_shrinkflation_events",
                 "fct_price_index", "fct_inflation_vs_cpi"):  # fmt: skip
        assert f"model.menu_inflation.{name}" in unit_tested, f"{name} has no unit test"


def test_facts_point_at_dimensions_with_relationship_tests(manifest: dict[str, Any]) -> None:
    tests = _tests_by_model(manifest)
    for name in ("dim_item", "dim_item_history", "fct_item_changes", "fct_shrinkflation_events"):
        assert "relationships" in tests[f"model.menu_inflation.{name}"], name
