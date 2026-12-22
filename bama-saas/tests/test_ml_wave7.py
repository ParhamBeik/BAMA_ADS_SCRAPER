"""Tests for the hyperparameter search and where it is (not) scheduled."""
from __future__ import annotations

from unittest.mock import patch

from apps.ml import train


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


def test_the_training_loop_does_not_search_by_default():
    """139 searches from 15 to 22 December 2026 took 149 hours and improved
    nothing, so the loop trains only. ``BAMA_HPO_EVERY`` turns the search on."""
    from pathlib import Path

    script = (Path(__file__).parent.parent / "deploy" / "train.sh").read_text()
    assert 'HPO_EVERY="${BAMA_HPO_EVERY:-0}"' in script
    assert '[ "$HPO_EVERY" -gt 0 ]' in script
    assert "top_models" not in train.TRAINERS
