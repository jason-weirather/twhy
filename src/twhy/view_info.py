"""Display geometry derived from an Omeify image, not a second file reader."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from omeify import Image


class ReadBudgetExceeded(ValueError):
    """An interactive viewport exceeds its permitted number of source samples."""


@dataclass(frozen=True, slots=True)
class PyramidLevel:
    """Map level pixel edges to base edges with scale and translation.

    Extent-fit scales and an assumed zero offset are explicitly approximate.
    Offsets are in base pixels, not native-level pixels or physical units.
    """

    index: int
    height: int
    width: int
    scale_y: float
    scale_x: float
    approximate: bool = False
    offset_y: float = 0.0
    offset_x: float = 0.0

    def base_bounds(self, shape: tuple[int, int]) -> tuple[float, float, float, float]:
        """Stored level coverage intersected with the base: left, top, right, bottom."""
        left = min(float(shape[1]), max(0.0, self.offset_x))
        top = min(float(shape[0]), max(0.0, self.offset_y))
        right = max(left, min(float(shape[1]), self.offset_x + self.width * self.scale_x))
        bottom = max(top, min(float(shape[0]), self.offset_y + self.height * self.scale_y))
        return left, top, right, bottom

    def coverage_bounds(
        self, shape: tuple[int, int], region: tuple[int, int, int, int] | None = None,
    ) -> tuple[float, float, float, float]:
        """Valid (x, y, width, height) within a native region, including partial pixels."""
        y0, y1, x0, x1 = (0, self.height, 0, self.width) if region is None else region
        height, width = y1 - y0, x1 - x0
        left = min(float(width), max(0.0, -self.offset_x / self.scale_x - x0))
        top = min(float(height), max(0.0, -self.offset_y / self.scale_y - y0))
        right = max(left, min(float(width), (shape[1] - self.offset_x) / self.scale_x - x0))
        bottom = max(top, min(float(height), (shape[0] - self.offset_y) / self.scale_y - y0))
        return left, top, right - left, bottom - top


def working_levels(image: "Image") -> tuple[PyramidLevel, ...]:
    """Use the supplied raster as the base for both display and contrast.

    Omeify keeps the original pyramid on crops, resamples and at_level views.
    Only the full native grid can use those level coordinates unchanged. A
    top-left crop can have an identity transform but a smaller extent.
    """
    height, width = image.spatial_shape
    base = PyramidLevel(0, height, width, 1.0, 1.0)
    transform = image.transform
    if (image.level_index != 0 or not transform.is_native
            or image.extent_yx != transform.native_shape_yx):
        return (base,)
    levels = [base]
    for item in image.levels[1:]:
        offset = item.offset_yx
        ly, lx = item.spatial_shape
        scale = item.downsample_yx
        sy, sx = (height / ly, width / lx) if scale is None else scale
        oy, ox = (0.0, 0.0) if offset is None else offset
        levels.append(PyramidLevel(item.index, ly, lx, sy, sx,
                                   scale is None or offset is None, oy, ox))
    return tuple(levels)


@dataclass(frozen=True, slots=True)
class ViewInfo:
    """Owned display metadata; neither a path nor a complete image is required."""

    name: str
    shape: tuple[int, int]
    dtype: np.dtype
    channels: tuple[str, ...]
    is_rgb: bool
    levels: tuple[PyramidLevel, ...]
    pixel_aspect: float
    pixel_size: tuple[float, float, str] | None

    @classmethod
    def from_image(cls, image: "Image", *, name: str) -> "ViewInfo":
        """Use declared level scales, retaining labelled extent-fit display fallback.

        An unknown scale is never turned into physical calibration. The fallback
        preserves coarse browsing of third-party files, not exact registration.
        """
        size = image.pixel_size
        return cls(
            name, image.spatial_shape, image.dtype, image.channel_names,
            image.image_type == "rgb", working_levels(image),
            1.0 if size is None else size.y / size.x,
            None if size is None else size.to_tuple(),
        )
