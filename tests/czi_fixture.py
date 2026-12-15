"""Tiny independent CZI test producer, adapted from Omeify 0.25.0 tests.

Only uncompressed fixtures are needed to test twhy's public reader integration.
This is test-only code under the shared Apache-2.0 license, not a CZI writing API.

The fixtures contain standard ZISRAW headers, XML metadata and DV image
subblocks. Expected pixels are generated here and decoded by the real czifile
dependency; no Omeify reader or writer is used to create the input oracle.
"""
from __future__ import annotations

import itertools
import struct
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

import numpy as np


@dataclass(frozen=True)
class Block:
    pixels: np.ndarray
    indices: tuple[tuple[str, int], ...] = ()
    xy: tuple[int, int] = (0, 0)
    scene: int = 0
    mosaic: int = -1
    logical_yx: tuple[int, int] | None = None
    pyramid_type: int = 0


def _segment(name: str, body: bytes) -> bytes:
    padding = (-len(body)) % 32
    header = struct.pack("<16sqq", name.encode(), len(body) + padding, len(body))
    return header + body + bytes(padding)


def _metadata(channel_names, pixel_size, z_spacing_um, time_increment_s, channel_start):
    root = ET.Element("ImageDocument")
    metadata = ET.SubElement(root, "Metadata")
    information = ET.SubElement(metadata, "Information")
    document = ET.SubElement(information, "Document")
    ET.SubElement(document, "UserName").text = "CZI_PRIVATE_PATIENT_SENTINEL"
    image = ET.SubElement(information, "Image")
    ET.SubElement(image, "SizeC").text = str(len(channel_names))
    channels = ET.SubElement(ET.SubElement(image, "Dimensions"), "Channels")
    for index, name in enumerate(channel_names, channel_start):
        ET.SubElement(channels, "Channel", Id=f"Channel:{index}", Name=name)
    items = ET.SubElement(ET.SubElement(metadata, "Scaling"), "Items")
    calibration = {} if pixel_size is None else dict(X=pixel_size[0], Y=pixel_size[1])
    if z_spacing_um is not None:
        calibration["Z"] = z_spacing_um
    for name, value in calibration.items():
        distance = ET.SubElement(items, "Distance", Id=name)
        ET.SubElement(distance, "Value").text = str(value * 1e-6)
        ET.SubElement(distance, "DefaultUnitFormat").text = "µm"
    if time_increment_s is not None:
        time_span = ET.SubElement(ET.SubElement(metadata, "Interval"), "TimeSpan")
        ET.SubElement(time_span, "Value").text = str(time_increment_s)
        ET.SubElement(time_span, "DefaultUnitFormat").text = "s"
    return ET.tostring(root, encoding="utf-8")


def write_blocks(
    path, blocks, *, pixel_size=(0.5, 0.75), z_spacing_um=2.0,
    time_increment_s=4.0, channel_names=("DAPI",), channel_start=0,
):
    """Write independently specified small YX or YXS image subblocks."""
    chunks = [bytes(160)]  # file segment (32) + header payload (128)
    entries = []
    position = 160
    pixel_types = {
        ("uint8", 1): 0, ("uint16", 1): 1, ("float32", 1): 2,
        ("uint8", 3): 3, ("uint16", 3): 4, ("float32", 3): 8,
    }
    for block in blocks:
        pixels = np.asarray(block.pixels)
        axes = "YXS" if pixels.ndim == 3 else "YX"
        assert len(axes) == pixels.ndim and axes.endswith(("YX", "YXS"))
        sizes = dict(zip(axes, pixels.shape, strict=True))
        h, w = sizes["Y"], sizes["X"]
        samples = sizes.get("S", 1)
        pixel_type = pixel_types[(pixels.dtype.name, samples)]
        values = pixels.astype(pixels.dtype.newbyteorder("<"))
        if samples == 3:
            values = values[..., ::-1]  # CZI stores BGR, oracle arrays are RGB.
        payload = values.tobytes()
        logical_h, logical_w = block.logical_yx or (h, w)
        indices = dict(block.indices)
        nonspatial = tuple(dict.fromkeys((*[a for a in axes if a not in "YXS"], *indices)))
        dimensions = [
            ("X", block.xy[0], logical_w, w),
            ("Y", block.xy[1], logical_h, h),
            *((name, indices.get(name, 0), sizes.get(name, 1), sizes.get(name, 1))
              for name in reversed(nonspatial)),
            ("S", block.scene, 1, 1),
        ]
        if block.mosaic >= 0:
            dimensions.append(("M", block.mosaic, 1, 1))
        entry = struct.pack(
            "<2siqiiBB4si", b"DV", pixel_type, position, 0,
            0, block.pyramid_type, 0, bytes(4), len(dimensions),
        )
        entry += b"".join(
            struct.pack("<4siifi", name.encode(), start, size, 0.0, stored)
            for name, start, size, stored in dimensions
        )
        entries.append(entry)
        body = struct.pack("<iiq", 0, 0, len(payload)) + entry.ljust(240, b"\0") + payload
        segment = _segment("ZISRAWSUBBLOCK", body)
        chunks.append(segment)
        position += len(segment)
    directory_position = position
    directory = _segment("ZISRAWDIRECTORY", struct.pack("<i", len(entries)) + bytes(124)
                         + b"".join(entries))
    chunks.append(directory)
    metadata_position = directory_position + len(directory)
    xml = _metadata(channel_names, pixel_size, z_spacing_um, time_increment_s, channel_start)
    chunks.append(_segment("ZISRAWMETADATA", struct.pack("<ii", len(xml), 0) + bytes(248) + xml))
    guid = b"test-czi-fixture"
    header = struct.pack("<iiii16s16siqqiq", 1, 0, 0, 0, guid, guid, 0,
                         directory_position, metadata_position, 0, 0)
    chunks[0] = _segment("ZISRAWFILE", header.ljust(128, b"\0"))
    Path(path).write_bytes(b"".join(chunks))


def write_czi(
    path, data, *, axes="TCZYX", pixel_size=(0.5, 0.75), z_spacing_um=2.0,
    time_increment_s=4.0, channel_names=None, start=None, tile_shape=None,
):
    """Write an array, or {native_scene_id: array}, using one subblock per tile.

    Axis indices and XY origins may be offset with ``start={'X': -10, ...}``.
    Logical samples S represent RGB, whereas mapping keys identify scenes.
    """
    scenes = data if isinstance(data, dict) else {0: data}
    start = {} if start is None else start
    blocks = []
    nc = 1
    for scene, array in scenes.items():
        array = np.asarray(array)
        assert len(axes) == array.ndim and axes.endswith(("YX", "YXS"))
        sizes = dict(zip(axes, array.shape, strict=True))
        nc = sizes.get("C", 1)
        nonspatial = tuple(axis for axis in axes if axis not in "YXS")
        bh, bw = tile_shape or (sizes["Y"], sizes["X"])
        for indices in itertools.product(*(range(sizes[axis]) for axis in nonspatial)):
            plane = array[indices] if indices else array
            for mosaic, (y, x) in enumerate(itertools.product(
                range(0, sizes["Y"], bh), range(0, sizes["X"], bw),
            )):
                blocks.append(Block(
                    plane[y:y+bh, x:x+bw],
                    tuple((axis, index + start.get(axis, 0))
                          for axis, index in zip(nonspatial, indices, strict=True)),
                    (x + start.get("X", 0), y + start.get("Y", 0)),
                    scene=scene, mosaic=mosaic if tile_shape else -1,
                ))
    if channel_names is None:
        channel_names = tuple(f"Channel {index + 1}" for index in range(nc))
    write_blocks(path, blocks, pixel_size=pixel_size, z_spacing_um=z_spacing_um,
                 time_increment_s=time_increment_s, channel_names=channel_names,
                 channel_start=start.get("C", 0))
