"""Tests for Wave 7 train_top_models ML availability guard."""
from __future__ import annotations

from unittest.mock import patch

from apps.ml import train


def test_train_top_models_refuses_cleanly_when_ml_unavailable():
    with patch.object(train.registry, "ML_AVAILABLE", False), patch.object(
        train.registry, "ML_UNAVAILABLE_REASON", "ml paused"
    ):
        res = train.train_top_models()
    assert res["status"] == "refused"
    assert res["reason"] == "ml_unavailable"
