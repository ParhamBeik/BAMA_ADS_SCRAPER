"""Tests for Wave 7 train_top_models ML availability guard."""
from __future__ import annotations

from unittest.mock import patch

from apps.ml import train


def test_train_top_models_refuses_cleanly_when_ml_unavailable():
    with patch.object(train.registry, "ML_AVAILABLE", False), patch.object(
        train.registry, "ML_UNAVAILABLE_REASON", "ml paused"
    ):
        res = train.train_top_models()
    assert res["trained"] is False
    assert res["reason"] == "ml_unavailable"


def test_run_hpo_search_refuses_when_ml_unavailable():
    with patch.object(train.registry, "ML_AVAILABLE", False), patch.object(
        train.registry, "ML_UNAVAILABLE_REASON", "ml paused"
    ):
        res = train.run_hpo_search(max_trials=2)
    assert res["trained"] is False
    assert res["reason"] == "ml_unavailable"


def test_best_hparams_persists_only_monotonic_improvements(tmp_path, settings):
    settings.ML_ARTIFACT_DIR = tmp_path
    cfg1 = {
        "learning_rate": 0.03, "num_leaves": 63, "min_child_samples": 20,
        "colsample_bytree": 0.8, "reg_lambda": 1.0,
    }
    cfg2 = {
        "learning_rate": 0.02, "num_leaves": 95, "min_child_samples": 30,
        "colsample_bytree": 0.7, "reg_lambda": 2.0,
    }
    assert train.save_best_hparams("price", cfg1, 0.120) is True
    assert train.load_best_hparams("price") == cfg1
    # Worse loss must not overwrite
    assert train.save_best_hparams("price", cfg2, 0.150) is False
    assert train.load_best_hparams("price") == cfg1
    # Strictly better loss overwrites
    assert train.save_best_hparams("price", cfg2, 0.095) is True
    assert train.load_best_hparams("price") == cfg2


def test_hpo_cadence_wired_in_pipeline():
    from apps.jobs import pipeline

    assert "ml_hpo" in pipeline.JOBS
    assert pipeline.CADENCES["hpo"] == ("ml_hpo",)
    assert pipeline.STEP_ORDER.index("ml_train") < pipeline.STEP_ORDER.index("ml_score")
