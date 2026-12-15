"""CZI frontend routing and required real-reader integration.

Synthetic binary inputs use the independent fixture builder, not a mock decoder.
The ingress and array-backed frontend cases test routing separately from decoding.
The real integration cases require Omeify 0.25+ / czifile and never skip its absence.
"""
from __future__ import annotations

import sys
from types import ModuleType

import numpy as np
import pytest
import tifffile
from click.testing import CliRunner
from PIL import Image as PILImage

from czi_fixture import Block, write_blocks, write_czi
from twhy import TextRenderer, ViewSession, Viewport, open_image
from twhy.cli import main
from twhy.image_document import ImageDocument
from twhy.image_input import image_kind
from twhy.ome_navigation import dataset_options


def _no_eager_decode(*args, **kwargs):
    raise AssertionError("CZI must not go through Pillow or an eager RAM pyramid")


@pytest.mark.parametrize("suffix", (".czi", ".CZI", ".bin"))
def test_ingress_magic_routes_to_czi_reader(tmp_path, monkeypatch, suffix):
    path = tmp_path / f"image{suffix}"
    path.write_bytes(b"ZISRAWFILE" + bytes(80))
    assert image_kind(path) == "czi"
    assert dataset_options(path, "czi", series=2) == {"input_type": "czi", "series": 2}
    calls = []
    sentinel = object()

    class Reader:
        def __init__(self, path_arg, **options):
            calls.append((path_arg, options))

        def __enter__(self):
            return sentinel

        def __exit__(self, *args):
            calls.append("closed")

    module = ModuleType("omeify")
    module.CZIReader = Reader
    monkeypatch.setitem(sys.modules, "omeify", module)
    monkeypatch.setattr("twhy.image_input.image_pyramid", _no_eager_decode)
    monkeypatch.setattr(PILImage, "open", _no_eager_decode)
    with open_image(path, series=2, z_index=1, t_index=0) as image:
        assert image is sentinel
    assert calls == [(path, {"series": 2, "z": 1, "t": 0}), "closed"]


def test_ingress_first_plane_and_document_discover_czi_scenes(tmp_path, monkeypatch):
    """Exercise frontend dataset selection/ownership, not CZI decoding."""
    from omeify import AxisInfo, ImageDataset

    path = tmp_path / "stack.czi"
    path.write_bytes(b"ZISRAWFILE" + bytes(80))
    values = np.arange(2 * 3 * 4 * 5, dtype=np.uint16).reshape(2, 3, 4, 5)
    calls = []

    def dataset(source, **kwargs):
        calls.append((source, kwargs))
        return ImageDataset.from_array(values, axes="TZYX", axis_info=(
            AxisInfo("T", 2, "time"), AxisInfo("Z", 3, "space"),
        ))

    class Inspector:
        def __init__(self, source, *, detail):
            assert source == path and detail == 0
            self.report = {"series": [{"scene_coordinate": 3}, {"scene_coordinate": 8}]}

    # Use the real public array dataset, with a test double only for ingress.
    import omeify
    monkeypatch.setattr(omeify, "open_dataset", dataset)
    monkeypatch.setattr(omeify, "CziInspector", Inspector, raising=False)
    with open_image(path, first_plane=True) as image:
        np.testing.assert_array_equal(image.asarray(), values[0, 1])
    doc = ImageDocument(path)
    item = doc.initialize()
    try:
        assert doc.is_dataset and doc.count == 2 and item.position == (0, 1, 0)
        assert all(options == {"input_type": "czi", "series": 0} for _, options in calls)
        sibling = doc.load_plane(0, z_index=2, t_index=1)
        try:
            assert sibling.dataset is item.dataset and len(calls) == 2
            np.testing.assert_array_equal(sibling.image.asarray(), values[1, 2])
        finally:
            sibling.release()
    finally:
        item.release()
        doc.close()


def test_ingress_czi_suffix_is_not_a_format_override(tmp_path):
    path = tmp_path / "actually-png.czi"
    PILImage.new("RGB", (4, 5)).save(path, format="PNG")
    assert image_kind(path) == "raster"


@pytest.mark.parametrize("options", ({"group": "0"}, {"page": 1}, {"frame": 0},
                                     {"background": (255, 255, 255)}))
def test_ingress_rejects_unrelated_options_before_decoding(tmp_path, options):
    path = tmp_path / "sample.czi"
    path.write_bytes(b"ZISRAWFILE")
    with pytest.raises(ValueError):
        ImageDocument(path, **options)
    for first in (False, True):
        with pytest.raises(ValueError):
            with open_image(path, first_plane=first, **options):
                pass


@pytest.fixture
def stack(tmp_path):
    t, c, z, y, x = np.indices((3, 2, 5, 32, 48))
    first = (6000*t + 2000*c + 200*z + 3*y + x).astype(np.uint16)
    second = first[:1, :1, :1, :16, :24].copy() + 1000
    path = tmp_path / "scenes.CZI"
    # Native scene IDs are neither contiguous nor in directory order.
    write_czi(path, {12: second, 3: first}, channel_names=("DNA", "Marker"),
              tile_shape=(16, 16), start={"X": -30, "Y": 14, "Z": 5, "T": 7})
    return path, first, second


@pytest.mark.parametrize("pixel_size", (None, (0., 0.)))
def test_real_czi_uncalibrated_mosaic_reads_and_snapshot(tmp_path, monkeypatch, pixel_size):
    from omeify import CZIReader

    expected = np.arange(17*19, dtype=np.uint16).reshape(17, 19) * 10
    path = tmp_path / "mosaic.data"
    write_czi(path, expected, axes="YX", pixel_size=pixel_size,
              start={"X": -31, "Y": 64}, tile_shape=(8, 9))
    original = path.read_bytes()
    monkeypatch.setattr("twhy.image_input.image_pyramid", _no_eager_decode)
    monkeypatch.setattr(PILImage, "open", _no_eager_decode)
    with open_image(path) as image, ViewSession(image) as session:
        assert isinstance(image, CZIReader) and image.pixel_size is None
        assert session.info.pixel_size is None and session.info.pixel_aspect == 1
        assert image.axis_info("Z") is None and image.axis_info("T") is None
        np.testing.assert_array_equal(image.read_region(3, 16, 5, 18), expected[3:16, 5:18])
    assert not image.is_open
    result = CliRunner().invoke(main, [str(path), "--snapshot", "--rows", "8", "--columns", "20"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert len(result.stdout.splitlines()) == 8 and path.read_bytes() == original
    with pytest.raises(ValueError):
        with open_image(path, z_index=0):
            pass


@pytest.mark.parametrize("dtype", (np.uint8, np.uint16))
def test_real_czi_rgb_regional_native_pyramid_and_window(tmp_path, dtype):
    y, x = np.indices((32, 48))
    base = np.stack((x+1, y+30, x+y+80), axis=-1).astype(dtype)
    if dtype == np.uint16:
        base *= 200
    coarse = base[::2, ::2].copy()
    path = tmp_path / "rgb.czi"
    write_blocks(path, [Block(base), Block(coarse, logical_yx=base.shape[:2], pyramid_type=1)],
                 pixel_size=(.5, .5))
    with open_image(path) as image, ViewSession(image, max_read_pixels=1500) as session:
        assert image.image_type == "rgb" and image.channel_count == 1
        assert image.dtype == np.dtype(dtype) and session.info.is_rgb
        assert len(image.levels) == 2 and image.levels[1].downsample_yx == (2, 2)
        np.testing.assert_array_equal(image.read_region(2, 12, 4, 18), base[2:12, 4:18])
        np.testing.assert_array_equal(image.read_region(1, 4, 2, 8, level=1), coarse[1:4, 2:8])
        plan = session.plan(Viewport(0, 0, 48, 32), rows=8, columns=12)
        assert plan.level.index == 1 and not plan.level.approximate
        samples = session.sample(plan)
        style = session.prepare_styles(samples)[0]
        assert style.window.lower == 0 and style.window.upper == np.iinfo(dtype).max
        frame = session.render(samples, styles=(style,), renderer=TextRenderer(mode="blocks"),
                               rows=4, columns=12)
        assert frame.characters.shape == (4, 12)


def test_real_czi_stack_defaults_strict_indices_and_series_lifetime(stack):
    path, first, second = stack
    with pytest.raises(ValueError):
        with open_image(path):
            pass
    with open_image(path, first_plane=True) as image:
        np.testing.assert_array_equal(image.asarray(), first[0, :, 2])
    with open_image(path, z_index=4, t_index=2) as image:
        np.testing.assert_array_equal(image.asarray(), first[2, :, 4])
    doc = ImageDocument(path, z_index=4, t_index=2)
    item = doc.initialize()
    owner = item.dataset
    try:
        assert doc.count == 2 and item.position == (0, 4, 2)
        sibling = doc.load_plane(0, z_index=1, t_index=1)
        try:
            assert sibling.dataset is owner
            np.testing.assert_array_equal(sibling.image.asarray(), first[1, :, 1])
        finally:
            sibling.release()
        other = doc.load(1)
        try:
            assert other.position == (1, 0, 0)
            np.testing.assert_array_equal(other.image.asarray().reshape(second.shape[-2:]),
                                          second[0, 0, 0])
            assert other.dataset is not owner
            doc.activate(other)
            assert owner.is_open  # Old item still owns a reference during handoff.
        finally:
            other.release()
    finally:
        item.release()
        doc.close()
    assert not owner.is_open


def test_real_czi_snapshot_matches_same_tiff_plane(stack, tmp_path):
    path, first, _ = stack
    tiff = tmp_path / "reference.ome.tiff"
    tifffile.imwrite(tiff, first, ome=True, photometric="minisblack", metadata={
        "axes": "TCZYX", "PhysicalSizeX": .5, "PhysicalSizeY": .75,
        "Channel": {"Name": ["DNA", "Marker"]},
    })
    common = ["--snapshot", "--columns", "20", "--rows", "8", "--mode", "blocks",
              "--ansi", "--channel", "0", "--channel", "1", "--lower", "0", "--upper", "20000",
              "--z-index", "2", "--t-index", "1"]
    outputs = [CliRunner().invoke(main, [str(source), *common]) for source in (path, tiff)]
    assert all(r.exit_code == 0 for r in outputs), [(r.output, r.exception) for r in outputs]
    assert outputs[0].stdout == outputs[1].stdout and "CZI plane" in outputs[0].stderr


@pytest.fixture(params=("real", "array_frontend"))
def viewer_stack(stack, request, monkeypatch):
    """Test identical navigation behavior with real CZI and an array oracle.

    The array lane tests frontend wiring only; the real lane always decodes CZI.
    """
    if request.param == "array_frontend":
        import omeify
        from omeify import AxisInfo, ImageDataset, PixelSize

        def open_array(path, *, input_type, series):
            assert path == stack[0] and input_type == "czi"
            data = stack[series + 1]
            return ImageDataset.from_array(
                data, axes="TCZYX", pixel_size=PixelSize(.5, .75, "µm"),
                channel_names=("DNA", "Marker")[:data.shape[1]],
                axis_info=(AxisInfo("T", data.shape[0], "time"),
                           AxisInfo("Z", data.shape[2], "space")),
            )

        class Inspector:
            def __init__(self, path, *, detail):
                assert path == stack[0] and detail == 0
                self.report = {"series": [{"scene_coordinate": 3}, {"scene_coordinate": 12}]}

        monkeypatch.setattr(omeify, "open_dataset", open_array)
        monkeypatch.setattr(omeify, "CziInspector", Inspector, raising=False)
    return stack


async def test_czi_keyboard_navigation_and_scene_reset(viewer_stack):
    from test_viewer import send
    from test_zt_navigation import browsing_stack

    path, _, _ = viewer_stack
    async with browsing_stack(path, channels=(0, 1), channel_colors={1: "cyan"}) as (
        nav, viewer, pipe, _, task
    ):
        owner = nav.active.dataset
        assert nav.axes == ("Z", "T", "series") and viewer.playback.available
        assert not viewer.playback.playing
        await send(pipe, "+", viewer, task)
        camera, windows = viewer.viewport, tuple(viewer.windows)
        colors = tuple(viewer.channel_colors)
        await send(pipe, "]", viewer, task)
        assert nav.active.position == (0, 1, 0) and nav.active.dataset is owner
        assert viewer.viewport == camera and tuple(viewer.windows) == windows
        assert tuple(viewer.channel_colors) == colors
        await send(pipe, "d", viewer, task)
        await send(pipe, "]", viewer, task)
        assert nav.active.position == (0, 1, 1) and nav.active.dataset is owner
        await send(pipe, "d", viewer, task)
        await send(pipe, "]", viewer, task)
        assert nav.active.position == (1, 0, 0) and nav.axes == ("series",)
        assert viewer.selected_channels == (0,) and len(viewer.windows) == 1
        assert not owner.is_open
        await send(pipe, "[", viewer, task)
        assert nav.active.position == (0, 2, 0)


async def test_czi_scalar_startup_contrast(viewer_stack, monkeypatch):
    from test_contrast_viewer import contrast_view
    from test_viewer import eventually

    # A generous cooperative budget avoids timing sensitivity on loaded CI.
    monkeypatch.setattr("twhy.viewer.viewer.STARTUP_CONTRAST_SECONDS", 30.)
    async with contrast_view(viewer_stack[0], automatic=True, window=None) as (viewer, nav, pipe, _, task):
        assert nav.document.kind == "czi" and len(viewer.contrast.startup_results) == 2
        windows = tuple(viewer.windows)
        pipe.send_text("H")
        await eventually(lambda: 0 in viewer.contrast.results, task)
        assert tuple(viewer.windows) == windows


def test_real_czi_http_stages_under_existing_limit(tmp_path):
    from test_remote_input import serve

    path = tmp_path / "remote.czi"
    pixels = np.arange(8*12, dtype=np.uint16).reshape(8, 12)
    write_czi(path, pixels, axes="YX")
    with serve(tmp_path) as url:
        address = url + "/remote.czi?token=private-value"
        with open_image(address) as image:
            np.testing.assert_array_equal(image.asarray(), pixels)
        result = CliRunner().invoke(main, [address, "--snapshot", "--max-remote-mib", "0.000001"])
        assert result.exit_code != 0 and "exceeds --max-remote-mib" in result.output
        assert "private-value" not in result.output


async def test_czi_time_playback(viewer_stack):
    from test_playback import browsing
    from test_viewer import eventually

    async with browsing(viewer_stack[0], fps=7) as (_, nav, viewer, pipe, task):
        assert viewer.playback.kind == "time" and not viewer.playback.playing
        assert nav.active.position == (0, 2, 0)
        owner = nav.active.dataset
        camera, windows = viewer.viewport, tuple(viewer.windows)
        pipe.send_text("P")
        for t in (1, 2, 0):
            await eventually(lambda: nav.active.t_index == t and not viewer.busy, task)
        assert nav.active.z_index == 2 and nav.active.dataset is owner
        assert viewer.viewport == camera and tuple(viewer.windows) == windows
