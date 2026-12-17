"""Stored CZI overviews guide base-pixel contrast without stage coordinates."""
from __future__ import annotations

import numpy as np
import pytest

from czi_fixture import Block, write_blocks
from czifile import CziSubBlockSegmentData
from omeify import open_dataset
from twhy import ContrastConfig, ContrastEstimator


@pytest.mark.parametrize("pixel_size", (None, (.5, .75)))
def test_shifted_czi_dataset_pyramid_guides_contrast_without_stage_origin(
    tmp_path, monkeypatch, pixel_size,
):
    path = tmp_path / "shifted-guide.czi"
    base = (np.arange(128 * 128).reshape(128, 128) % 100).astype(np.uint16)
    guide = np.full((32, 32), 1000, dtype=np.uint16)
    guide[8, 8] = 50000
    # Native coordinates are translated together; the overview's relative
    # edge offset is Y=16, X=32, independent of an unknown physical origin.
    write_blocks(path, [
        Block(base, xy=(-100, 200)),
        Block(guide, xy=(-68, 216), logical_yx=(128, 128), pyramid_type=1),
    ], pixel_size=pixel_size)
    decoded = []
    original = CziSubBlockSegmentData.data

    def record(block, *args, **kwargs):
        decoded.append(block.directory_entry.pyramid_type)
        return original(block, *args, **kwargs)

    monkeypatch.setattr(CziSubBlockSegmentData, "data", record)
    config = ContrastConfig(draws=8, tile_size=16, max_base_samples=2048,
                            survey_reads=1, survey_samples=4096,
                            survey_tile_size=64, bootstrap_replicates=0)
    with open_dataset(path, input_format="czi") as dataset:
        assert all(level.axis(name).origin is None for level in dataset.levels
                   for name in "YX")
        job = ContrastEstimator(dataset, config=config)
        try:
            assert decoded == []  # Relative-geometry discovery stays metadata-only.
            job.step()
            assert decoded == [1]  # First guidance read uses the stored overview.
            # Overview pixel (8,8) maps to base-center coordinates (49.5,65.5),
            # in base tile (3,4), not the unshifted tile (2,2).
            scores = job._grid.scores.reshape(job._grid.group_shape)
            assert scores[0, 0, 3, 4] == 50000
            assert scores[0, 0, 2, 2] != 50000
            while job.step():
                pass
            result = job.result
            assert result.survey_level == 1
            assert "unmapped_pyramid_levels_not_used_for_guidance" not in result.warnings
            assert result._values.max() < 100  # Guidance never enters the histogram.
            assert result.sampled_samples == 2048
            assert dataset.is_open
            assert all(level.axis(name).origin is None for level in dataset.levels
                       for name in "YX")
        finally:
            job.close()
        assert dataset.is_open
