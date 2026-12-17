"""End-to-end microscopy routing with small, independently written files."""

import struct

import numpy as np
import pytest
import tifffile
from click.testing import CliRunner

from twhy import open_image
from twhy.cli import main
from twhy.image_document import ImageDocument


def _snapshot(path, *options):
    result = CliRunner().invoke(main, [
        str(path), "--snapshot", "--columns", "16", "--rows", "8", *options,
    ])
    assert result.exit_code == 0, (result.output, result.exception)
    assert len(result.stdout.splitlines()) == 8


@pytest.mark.parametrize("bigtiff", [False, True])
def test_plain_tiff_without_suffix_uses_regional_reads(tmp_path, monkeypatch, bigtiff):
    path = tmp_path / "pixels.data"
    values = np.arange(48 * 64, dtype=np.uint16).reshape(48, 64)
    tifffile.imwrite(path, values, bigtiff=bigtiff, tile=(16, 16), metadata=None)

    def forbid_full_page(*args, **kwargs):
        pytest.fail("Regional read unexpectedly decoded an entire TIFF page")

    monkeypatch.setattr(tifffile.TiffPage, "asarray", forbid_full_page)
    with open_image(path) as image:
        assert image.input_format == "tiff" and image.pixel_size is None
        np.testing.assert_array_equal(image.read_region(12, 20, 8, 32), values[12:20, 8:32])
    _snapshot(path)


def test_qptiff_mixed_series_keep_their_pixel_semantics(tmp_path):
    path = tmp_path / "panel.tif"
    # Full-resolution signals, RGB thumbnail, reduced signals, RGB macro and label.
    pages = [(32, False)] * 3 + [(12, True)] + [(16, False)] * 3 + [(8, True), (7, True)]
    with tifffile.TiffWriter(path, bigtiff=True) as writer:
        for i, (size, color) in enumerate(pages):
            shape = (size, size, 3) if color else (size, size)
            writer.write(
                np.full(shape, i, np.uint8), metadata=None, tile=(16, 16),
                photometric="rgb" if color else "minisblack",
                software="PerkinElmer-QPI" if not i else False,
                description=f"<PerkinElmer-QPI-ImageDescription><Name>Signal {i}</Name>"
                            "</PerkinElmer-QPI-ImageDescription>",
            )
    doc = ImageDocument(path)
    first = doc.initialize()
    try:
        assert doc.count == 4
        assert first.image.input_format == "qptiff"
        assert first.image.image_type == "multichannel"
        assert first.image.channel_names == ("Signal 0", "Signal 1", "Signal 2")
        assert len(first.image.levels) == 2
        thumbnail = doc.load(1)
        try:
            assert thumbnail.image.image_type == "rgb"
            assert thumbnail.image.shape == (12, 12, 3)
            np.testing.assert_array_equal(thumbnail.image.read_region(2, 4, 3, 7), 3)
        finally:
            thumbnail.release()
        # The original series must remain live across a preloaded series.
        np.testing.assert_array_equal(first.image.read_region(0, 1, 0, 1)[:, 0, 0], [0, 1, 2])
    finally:
        first.release()
        doc.close()
    _snapshot(path, "--series", "1")
    _snapshot(path, "--input-format", "qptiff", "--channel", "2")


def _write_ndpi(path, planes, *, name=None):
    """Write scrambled focus positions using NDPI's extended TIFF directory links."""
    with tifffile.TiffWriter(path, byteorder="<") as writer:
        for z, offset in ((2, 500), (0, -500), (1, 0)):
            tags = [(271, "s", 0, "Hamamatsu", False), (65420, "I", 1, 1, False),
                    (65421, "f", 1, 20., False), (65424, "i", 1, offset, False),
                    (65441, "I", 1, 17 if name else 0, False)]
            if name:
                tags.append((65434, "s", 0, name, False))
            writer.write(planes[z], photometric="minisblack" if name else "rgb",
                         metadata=None, rowsperstrip=8, extratags=tags)
    # Retain existing pixel and tag offsets, append IFDs with 64-bit links
    # and one zero high word per tag. All ASCII strings here exceed four bytes.
    raw = bytearray(path.read_bytes())
    link, pos = 4, struct.unpack_from("<I", raw, 4)[0]
    while pos:
        count = struct.unpack_from("<H", raw, pos)[0]
        end = pos + 2 + 12 * count
        entries = raw[pos:end]  # The new first link overlaps the original IFD.
        struct.pack_into("<Q", raw, link, len(raw))
        raw.extend(entries)
        link = len(raw)
        raw.extend(bytes(8 + 4 * count))
        pos = struct.unpack_from("<I", raw, end)[0]
    path.write_bytes(raw)


@pytest.mark.parametrize("manifest", [False, True])
def test_ndpi_and_ndpis_focus_navigation(tmp_path, manifest):
    data = np.arange(3 * 32 * 48 * 3, dtype=np.uint8).reshape(3, 32, 48, 3)
    data += np.arange(3, dtype=np.uint8)[:, None, None, None]
    if manifest:
        data = data.astype(np.uint16) * 257  # 16-bit fluorescence, acquisition mode 17
        _write_ndpi(tmp_path / "a.ndpi", data[..., 0], name="First")
        _write_ndpi(tmp_path / "b.ndpi", data[..., 1], name="Second")
        # Without a manifest the selected intensity image stands on its own.
        with open_image(tmp_path / "a.ndpi", z_index=0) as channel:
            assert channel.channel_names == ("First",)
            np.testing.assert_array_equal(channel.asarray()[0], data[0, ..., 0])
        path = tmp_path / "signals.ndpis"
        path.write_text("[NanoZoomer Digital Pathology Image Set]\nNoImages=2\n"
                        "Image0=b.ndpi\nImage1=a.ndpi\n", encoding="utf-8")
        expected = np.moveaxis(data[..., [1, 0]], -1, 1)
    else:
        path = tmp_path / "slide.ndpi"
        _write_ndpi(path, data)
        expected = data
    with pytest.raises(ValueError, match="(?i)z"):
        with open_image(path):
            pass
    with open_image(path, z_index=2) as plane:
        assert plane.input_format == ("ndpis" if manifest else "ndpi")
        assert plane.channel_names == (("Second", "First") if manifest else ("RGB",))
        np.testing.assert_array_equal(plane.asarray(), expected[2])
    doc = ImageDocument(path)
    middle = doc.initialize()
    try:
        assert middle.position == (0, 1, None)
        np.testing.assert_array_equal(middle.image.asarray(), expected[1])
        low = doc.load_plane(0, z_index=0)
        try:
            assert low.dataset is middle.dataset
            np.testing.assert_array_equal(low.image.asarray(), expected[0])
        finally:
            low.release()
    finally:
        middle.release()
        doc.close()
    _snapshot(path, "--z-index", "0")
    if manifest:
        renamed = tmp_path / "signals.data"
        renamed.write_text(path.read_text(encoding="utf-8"), encoding="utf-16")
        _snapshot(renamed, "--channel", "1")


def test_scn_brightfield(tmp_path):
    path = tmp_path / "slide.scn"
    data = np.arange(32 * 48 * 3, dtype=np.uint8).reshape(32, 48, 3)
    xml = (
        '<scn xmlns="http://www.leica-microsystems.com/scn/2010/10/01">'
        '<collection><image><pixels sizeX="48" sizeY="32">'
        '<dimension sizeX="48" sizeY="32" ifd="0"/></pixels>'
        '<view sizeX="24000" sizeY="16000" offsetX="0" offsetY="0"/>'
        '<scanSettings><illuminationSettings><illuminationSource>brightfield'
        '</illuminationSource></illuminationSettings></scanSettings></image></collection></scn>'
    )
    tifffile.imwrite(path, data, bigtiff=True, tile=(16, 16), metadata=None,
                     photometric="rgb", description=xml)
    with open_image(path) as image:
        assert image.input_format == "scn" and image.pixel_size.x == pytest.approx(.5)
        np.testing.assert_array_equal(image.read_region(4, 9, 1, 17), data[4:9, 1:17])
    _snapshot(path)


def test_indica_channel_order(tmp_path):
    path = tmp_path / "signals.tiff"
    data = np.arange(2 * 32 * 48, dtype=np.float32).reshape(2, 32, 48)
    xml = (
        '<indica><image><pixels>'
        '<dimension sizeX="48" sizeY="32" ifd="1" channel="0" level="0"/>'
        '<dimension sizeX="48" sizeY="32" ifd="0" channel="1" level="0"/>'
        '</pixels><channels><channel id="0" name="DAPI"/><channel id="1" name="CD3"/>'
        '</channels></image></indica>'
    )
    with tifffile.TiffWriter(path, bigtiff=True) as writer:
        for i, plane in enumerate(data):
            writer.write(plane, tile=(16, 16), metadata=None, description=xml if i == 0 else None)
    with open_image(path) as image:
        assert image.input_format == "indica" and image.channel_names == ("DAPI", "CD3")
        np.testing.assert_array_equal(image.asarray(), data[::-1])
    _snapshot(path)


def test_isyntax_lazy_metadata_before_any_native_decode(tmp_path):
    # Metadata-only input with two scales. There is no decodable binary imagery.
    path = tmp_path / "slide.isyntax"

    def attr(name, value):
        return f'<Attribute Name="{name}">{value}</Attribute>'

    interval = "UFS_IMAGE_DIMENSION_RANGE"
    dims = "".join(
        '<DataObject ObjectType="UFSImageDimension">'
        + attr("UFS_IMAGE_DIMENSION_NAME", name) + "</DataObject>"
        for name in ("x", "y", "component", "scale", "waveletcoef")
    )
    ranges = "".join(attr(interval, f"0 1 {n}") for n in (529, 273, 2, 1, 3))
    xml = (
        '<DataObject ObjectType="DPUfsImport">'
        + attr("PIM_DP_UFS_INTERFACE_VERSION", "5.0")
        + '<DataObject ObjectType="DPScannedImage">'
        + attr("PIM_DP_IMAGE_TYPE", "WSI")
        + attr("UFS_IMAGE_NUMBER_OF_BLOCKS", "12")
        + attr("UFS_IMAGE_GENERAL_HEADERS", attr("UFS_IMAGE_DIMENSIONS", dims) + ranges)
        + attr("UFS_IMAGE_BLOCK_HEADER_TEMPLATES", 2 * attr(interval, "0 2 254"))
        + attr("UFS_IMAGE_BLOCK_COMPRESSION_METHOD", "16")
        + attr("UFS_IMAGE_BLOCK_HEADER_TABLE", "QUJD")
        + "</DataObject></DataObject>"
    )
    path.write_bytes(xml.encode() + b"\x04" + bytes(1024))
    with open_image(path, first_plane=True) as image:
        assert image.input_format == "isyntax" and image.image_type == "rgb"
        assert [level.spatial_shape for level in image.levels] == [(256, 512), (128, 256)]


@pytest.mark.parametrize("alias", [False, True])
def test_ndpis_members_are_protected_from_exports(tmp_path, alias):
    from twhy import ViewSession
    from twhy.viewer import Viewer

    member = tmp_path / "signal.ndpi"
    _write_ndpi(member, np.zeros((3, 32, 48), np.uint16), name="Signal")
    index = tmp_path / "index.ndpis"
    index.write_text("NoImages=1\nImage0=signal.ndpi\n")
    before = member.read_bytes()
    target = member
    if alias:
        target = tmp_path / "output.txt"
        target.hardlink_to(member)
    result = CliRunner().invoke(main, [str(index), "--snapshot", "-o", str(target)])
    assert result.exit_code != 0 and "input image" in result.output
    with open_image(index, first_plane=True) as image, ViewSession(image) as session:
        with pytest.raises(ValueError, match="input image"):
            Viewer(session, source_path=index, output_text_clip=target)
        viewer = Viewer(session, source_path=index)
        assert not viewer.clipping.accept_path(str(target), image=True)
    assert member.read_bytes() == target.read_bytes() == before
