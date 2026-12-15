"""Native CZI/Zarr overview grids keep their position in the base-image camera.

Expected samples come from explicit intersections of source-pixel rectangles,
not twhy's resampler. The CZI integration uses independently written binary data.
"""

import numpy as np
import pytest
from omeify import ImageLevel, ImageMetadata, ImageSource, MultichannelImage, RGBImage

from czi_fixture import Block, write_blocks
from twhy import Viewport, ViewSession, open_image


def area_oracle(pixels, *, shape, scale, offset, viewport, rows, columns):
    """Integrate finite source cells in base coordinates, clipping to the base."""
    planes = pixels[..., None] if pixels.ndim == 2 else pixels
    result = np.full((rows, columns, planes.shape[-1]), np.nan)
    sy, sx = scale
    oy, ox = offset
    for row in range(rows):
        top = viewport.y + row * viewport.height / rows
        bottom = viewport.y + (row + 1) * viewport.height / rows
        for col in range(columns):
            left = viewport.x + col * viewport.width / columns
            right = viewport.x + (col + 1) * viewport.width / columns
            total = np.zeros(planes.shape[-1])
            support = np.zeros_like(total)
            for y in range(planes.shape[0]):
                dy = max(0., min(bottom, oy + (y + 1) * sy, shape[0])
                         - max(top, oy + y * sy, 0.))
                for x in range(planes.shape[1]):
                    dx = max(0., min(right, ox + (x + 1) * sx, shape[1])
                             - max(left, ox + x * sx, 0.))
                    value = planes[y, x]
                    finite = np.isfinite(value)
                    total += np.where(finite, value, 0.) * dx * dy
                    support += finite * dx * dy
            np.divide(total, support, out=result[row, col], where=support > 0)
    return result[..., 0] if pixels.ndim == 2 else result


class ShiftedPyramid(ImageSource):
    """A deliberately different base makes accidental level-zero reads visible."""

    def __init__(self, *, offset=(2.5, -3.25), rgb=False):
        self.base_shape = (33, 51)
        self.scale = (3., 4.)
        self.offset = offset
        y, x = np.indices((11, 13))
        coarse = (11 * y + x * x + 17).astype(np.float64)
        if rgb:
            coarse = np.stack((coarse, coarse / 2, coarse * 2), axis=-1)
        coarse[3, 4] = np.nan
        coarse[6, 8] = np.inf
        self.arrays = (np.zeros((*self.base_shape, *((3,) if rgb else ()))), coarse)
        self.reads = []
        axes = "YXS" if rgb else "YX"
        levels = (ImageLevel(0, axes, self.arrays[0].shape),
                  ImageLevel(1, axes, coarse.shape, downsample_yx=self.scale,
                             offset_yx=offset))
        super().__init__(ImageMetadata(
            axes, self.arrays[0].shape, np.dtype("float64"),
            image_type="rgb" if rgb else "multichannel",
            channel_names=("RGB" if rgb else "Signal",), levels=levels,
        ))

    def _read_region(self, y0, y1, x0, x1, *, level, channels):
        self.reads.append((level, y0, y1, x0, x1))
        return self.arrays[level][y0:y1, x0:x1]


@pytest.mark.parametrize("offset", ((2.5, -3.25), (-2.5, 3.25)))
@pytest.mark.parametrize("rgb", (False, True))
def test_native_shifted_level_matches_base_coordinate_area_oracle(offset, rgb):
    source = ShiftedPyramid(offset=offset, rgb=rgb)
    image_type = RGBImage if rgb else MultichannelImage
    with image_type(source) as image, ViewSession(image) as session:
        viewport = Viewport(-6.25, -5.5, 65.5, 45.25)
        plan = session.plan(viewport, rows=7, columns=10)
        assert plan.level.index == 1
        assert not plan.level.approximate and not source.reads
        samples = session.sample(plan)
        actual = samples.values if rgb else samples.values[0]
        expected = area_oracle(source.arrays[1], shape=source.base_shape,
                               scale=source.scale, offset=offset, viewport=viewport,
                               rows=7, columns=10)
        np.testing.assert_allclose(actual, expected, rtol=1e-13, equal_nan=True)
        assert all(level == 1 for level, *_ in source.reads)
        assert np.isfinite(actual).any() and np.isnan(actual).any()
        # A smaller camera still uses the same transform and a bounded subregion.
        viewport = Viewport(8.5, 7.25, 21., 14.)
        plan = session.plan(viewport, rows=3, columns=4)
        actual = session.sample(plan).values
        expected = area_oracle(source.arrays[1], shape=source.base_shape,
                               scale=source.scale, offset=offset, viewport=viewport,
                               rows=3, columns=4)
        np.testing.assert_allclose(actual if rgb else actual[0], expected, rtol=1e-13)
        assert plan.level.index == 1 and plan.source_samples < source.arrays[1].size


@pytest.mark.parametrize("rgb", (False, True))
def test_runtime_overview_keeps_shift_and_clipped_finite_support(rgb):
    source = ShiftedPyramid(offset=(-2.5, 3.25), rgb=rgb)
    image_type = RGBImage if rgb else MultichannelImage
    components = 3 if rgb else 1
    with image_type(source) as image, ViewSession(
        image, max_read_pixels=24, overview_cache_mib=1,
    ) as session:
        viewport = Viewport(-4, -5, 62, 44)
        plan = session.plan(viewport, rows=1, columns=1, allow_sampled_overview=True)
        assert plan.level.index == 1 and plan.sampled_overview is not None
        for _ in range(1000):
            if not session.step_overview().pending:
                break
        assert session.overview_ready()
        assert all(level == 1 and (y1 - y0) * (x1 - x0) * components <= 24
                   for level, y0, y1, x0, x1 in source.reads)
        source.reads.clear()
        # Whole-image averaging remains exact after the complete reduction.
        # The second camera's bins align with 2x2 native cells, including edges.
        for camera, rows, columns in ((viewport, 1, 1),
                                      (Viewport(3.25, -2.5, 56, 36), 6, 7)):
            plan = session.plan(camera, rows=rows, columns=columns, allow_sampled_overview=True)
            samples = session.sample(plan)
            assert samples.cached_overview and not source.reads
            expected = area_oracle(source.arrays[1], shape=source.base_shape,
                                   scale=source.scale, offset=source.offset,
                                   viewport=camera, rows=rows, columns=columns)
            np.testing.assert_allclose(samples.values if rgb else samples.values[0],
                                       expected, rtol=1e-13, equal_nan=True)


def test_sparse_overview_stays_within_shifted_level_coverage():
    source = ShiftedPyramid(offset=(7., 10.))
    # Constant values let us check the spatial mask independently of sparse
    # interpolation's deliberately approximate intensities.
    source.arrays[1][:] = 53.
    with MultichannelImage(source) as image, ViewSession(
        image, max_read_pixels=16, overview_cache_mib=0,
    ) as session:
        viewport = Viewport(-2, -3, 60, 42)
        rows, columns = 14, 15
        plan = session.plan(viewport, rows=rows, columns=columns,
                            allow_sampled_overview=True)
        assert plan.level.index == 1 and plan.sampled_overview is not None
        assert plan.source_samples <= 16 and not source.reads
        values = session.sample(plan).values[0]
        ys = viewport.y + (np.arange(rows) + .5) * viewport.height / rows
        xs = viewport.x + (np.arange(columns) + .5) * viewport.width / columns
        inside = ((ys >= 7) & (ys < 33))[:, None] & ((xs >= 10) & (xs < 51))[None, :]
        np.testing.assert_array_equal(np.isfinite(values), inside)
        np.testing.assert_allclose(values[inside], 53., rtol=1e-14)
        # One 4x4 observation is centered in the covered base rectangle
        # X=[10,51), Y=[7,33), then mapped back to native coordinates.
        assert source.reads == [(1, 2, 6, 3, 7)]
        assert sum((y1 - y0) * (x1 - x0) for _, y0, y1, x0, x1 in source.reads) <= 16



def test_sparse_patch_weights_partial_leading_native_pixel():
    source = ShiftedPyramid(offset=(-2.5, 3.25))
    with MultichannelImage(source) as image, ViewSession(
        image, max_read_pixels=4, overview_cache_mib=0,
    ) as session:
        plan = session.plan(Viewport(3.25, -2.5, 40, 6.5), rows=1, columns=6,
                            allow_sampled_overview=True)
        assert plan.level.index == 1 and plan.sampled_overview is not None
        values = session.sample(plan).values[0]
        assert source.reads == [(1, 0, 2, 4, 6)]
        # Native row zero spans base Y=[-2.5, .5), so only 1/6 of its
        # area lies inside the image. Row one has its full 3-pixel support.
        expected = (source.arrays[1][0, 4:6].sum() / 6
                    + source.arrays[1][1, 4:6].sum()) / (2 * (1 + 1 / 6))
        np.testing.assert_allclose(values, expected, rtol=1e-14)

def test_uncovered_coarse_camera_uses_finer_available_pixels():
    source = ShiftedPyramid(offset=(12., 16.))
    with MultichannelImage(source) as image, ViewSession(image) as session:
        plan = session.plan(Viewport(0, 0, 12, 6), rows=1, columns=2)
        assert plan.level.index == 0
        np.testing.assert_array_equal(session.sample(plan).values, 0.)
        assert source.reads and all(level == 0 for level, *_ in source.reads)



def test_coarse_runtime_cache_does_not_hide_uncovered_finer_camera():
    source = ShiftedPyramid(offset=(12., 16.))
    source.arrays[0][:] = 91.
    with MultichannelImage(source) as image, ViewSession(
        image, max_read_pixels=16, overview_cache_mib=1,
    ) as session:
        for _ in range(1000):
            if not session.step_overview().pending:
                break
        assert session.overview_ready()
        assert source.reads and all(level == 1 for level, *_ in source.reads)
        source.reads.clear()
        # This camera lies in the base pixels missing from the coarse grid.
        # Its small budget requires sparse sampling, where a global coarse
        # cache would otherwise win and replace the valid base pixels with NaN.
        plan = session.plan(Viewport(0, 0, 12, 6), rows=1, columns=2,
                            allow_sampled_overview=True)
        assert plan.level.index == 0 and plan.sampled_overview is not None
        sampled = session.sample(plan)
        assert not sampled.cached_overview
        np.testing.assert_allclose(sampled.values, 91.)
        assert source.reads and all(level == 0 for level, *_ in source.reads)

@pytest.mark.parametrize("offset,coarse_shape", (((4, 8), (12, 16)), ((0, 3), (17, 25))))
def test_real_czi_negative_scene_origin_and_shifted_pyramid(
    tmp_path, monkeypatch, offset, coarse_shape,
):
    """The actual czifile decoder must read the stored overview, never level zero."""
    from omeify.io.czi import CziSource

    y, x = np.indices((32, 48))
    base = np.stack((x + 20, y + 50, x + y + 100), axis=-1).astype(np.uint8)
    # Cover both a shifted subset and a rounded overview extending past the
    # right/bottom base edges (as in real CZI mosaics). Independent intensities
    # prevent accidental level-zero downsampling from passing the comparison.
    cy, cx = np.indices(coarse_shape)
    coarse = np.stack((cx + 100, cy + 120, cx + cy + 150), axis=-1).astype(np.uint8)
    path = tmp_path / "shifted.czi"
    write_blocks(path, [
        Block(base, xy=(-90, 30)),
        Block(coarse, xy=(-90 + offset[1], 30 + offset[0]),
              logical_yx=tuple(2 * n for n in coarse_shape), pyramid_type=1),
    ], pixel_size=(.5, .5))
    with open_image(path) as image, ViewSession(image, max_read_pixels=2000) as session:
        assert image.levels[1].offset_yx == offset
        assert image.levels[1].downsample_yx == (2., 2.)
        assert len(session.info.levels) == 2
        reads = []
        original = CziSource.read_plane_region

        def record(self, *args, **kwargs):
            reads.append((args, kwargs))
            assert kwargs["level"] == 1, "A zoomed-out CZI must not decode base tiles"
            return original(self, *args, **kwargs)

        monkeypatch.setattr(CziSource, "read_plane_region", record)
        viewport = Viewport(0, 0, 48, 32)
        plan = session.plan(viewport, rows=8, columns=12)
        assert plan.level.index == 1 and plan.source_samples <= coarse.size
        assert plan.sampled_overview is None
        samples = session.sample(plan)
        expected = area_oracle(coarse, shape=base.shape[:2], scale=(2., 2.), offset=offset,
                               viewport=viewport, rows=8, columns=12)
        np.testing.assert_array_equal(samples.values, expected)
        assert reads
