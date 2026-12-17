"""Omeify working views retain their own coordinates, pixels and calibration."""

import numpy as np
import pytest
from omeify import open_image

from twhy import Viewport, ViewSession, estimate_contrast


@pytest.mark.parametrize("select", [
    pytest.param(lambda image: image.crop(0, 20, 0, 37), id="top-left"),
    pytest.param(lambda image: image.crop(7, 52, 13, 82), id="offset"),
    pytest.param(lambda image: image.at_level(1), id="stored"),
    pytest.param(lambda image: image.resample(scale=(0.75, 1.5)), id="resampled"),
])
def test_display_and_contrast_share_the_working_raster(mif, select):
    with open_image(mif[0]) as image, select(image) as view:
        height, width = view.spatial_shape
        expected = view[0].read_region(0, height, 0, width)
        with ViewSession(view) as session:
            assert session.info.shape == view.spatial_shape
            assert session.info.pixel_size == view.pixel_size.to_tuple()
            assert len(session.info.levels) == 1
            plan = session.plan(Viewport(3, 2, width - 3, height - 2),
                                rows=height - 2, columns=width - 3)
            np.testing.assert_array_equal(session.sample(plan).values[0], expected[2:, 3:])
        result = estimate_contrast(view)
        assert result.exact and result.population_samples == expected.size
        counts, _ = np.histogram(expected, bins=result.bin_edges)
        np.testing.assert_allclose(result.probability, counts / expected.size)
        assert image.is_open and view.is_open


def test_sparse_and_cached_rgb_overviews_stay_on_selected_level(rgb):
    with open_image(rgb[0]) as image, image.at_level(1) as view, ViewSession(
        view, max_read_pixels=240,
    ) as session:
        height, width = view.spatial_shape
        plan = session.plan(Viewport(0, 0, width, height), rows=1, columns=1,
                            allow_sampled_overview=True)
        assert plan.sampled_overview is not None
        assert plan.source_samples <= session.max_read_pixels
        stored = rgb[1][1]
        ((y0, y1, x0, x1),) = plan.sampled_overview.regions
        expected = stored[y0:y1, x0:x1].mean(axis=(0, 1))
        np.testing.assert_allclose(session.sample(plan).values[0, 0], expected)
        for _ in range(100):
            if not session.step_overview().pending:
                break
        cached = session.sample(plan)
        assert cached.cached_overview
        np.testing.assert_allclose(cached.values[0, 0], stored.mean(axis=(0, 1)))
