"""PCB physical primitives and component pad coordinate transformations."""

from __future__ import annotations

from typing import Any

from pydantic import Field, ValidationInfo, field_validator, model_validator

from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.core.geometry import Point2D, polygon_area, polygon_is_simple, rotate_point
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_finite,
    require_non_empty_str,
    require_non_negative,
    require_positive,
    require_uuid,
)
from jlceda.lib.models import PadShape, PadType
from jlceda.pcb.layers import PCB_LayerId

_ALLOWED_REGION_TYPES = frozenset({"KEEPOUT", "CUTOUT", "SOLID"})


def _validate_int_field(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{name} must be an integer, got {type(value).__name__}",
            details={"field": name},
        )
    return int(value)


class PCB_PrimitivePad(JlcBaseModel):
    """PCB pad primitive (SMD, THT, or NPTH)."""

    uuid: str = Field(default_factory=require_uuid)
    pad_number: str
    shape: PadShape = PadShape.RECT
    pad_type: PadType = PadType.SMD
    layer: int = int(PCB_LayerId.TOP_LAYER)
    x: float
    y: float
    width: float
    height: float
    drill_diameter: float = 0.0
    rotation: float = 0.0
    net_name: str | None = None
    component_uuid: str | None = None

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("component_uuid")
    @classmethod
    def _validate_component_uuid(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_uuid(value)

    @field_validator("pad_number")
    @classmethod
    def _validate_pad_number(cls, value: str) -> str:
        return require_non_empty_str(value, "pad_number")

    @field_validator("net_name")
    @classmethod
    def _validate_net_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_non_empty_str(value, "net_name")

    @field_validator("layer", mode="before")
    @classmethod
    def _validate_layer(cls, value: Any) -> int:
        return _validate_int_field(value, "layer")

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _validate_finite_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    @field_validator("width", "height", mode="before")
    @classmethod
    def _validate_positive_size(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("drill_diameter", mode="before")
    @classmethod
    def _validate_drill_non_negative(cls, value: Any) -> float:
        return require_non_negative(value, "drill_diameter")

    @model_validator(mode="after")
    def _validate_pad_rules(self) -> PCB_PrimitivePad:
        if self.pad_type in (PadType.THT, PadType.NPTH) and self.drill_diameter <= 0.0:
            raise ValidationError(
                f"{self.pad_type.value} pad {self.pad_number!r} requires drill_diameter > 0",
                details={"pad_number": self.pad_number, "drill_diameter": self.drill_diameter},
            )
        if self.pad_type == PadType.THT and self.drill_diameter >= min(self.width, self.height):
            raise ValidationError(
                f"THT pad {self.pad_number!r} drill_diameter ({self.drill_diameter}) "
                f"must be < min(width, height) ({min(self.width, self.height)})",
                details={
                    "pad_number": self.pad_number,
                    "drill_diameter": self.drill_diameter,
                    "width": self.width,
                    "height": self.height,
                },
            )
        return self


class PCB_PrimitiveComponent(JlcBaseModel):
    """Placed PCB footprint component instance with dynamic bottom-layer pad mirroring."""

    uuid: str = Field(default_factory=require_uuid)
    designator: str
    footprint_uuid: str
    name: str = ""
    value: str = ""
    lcsc_part: str | None = None
    layer: int = int(PCB_LayerId.TOP_LAYER)
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    locked: bool = False
    pads: list[PCB_PrimitivePad] = Field(default_factory=list)
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("uuid", "footprint_uuid")
    @classmethod
    def _validate_uuids(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("designator")
    @classmethod
    def _validate_designator(cls, value: str) -> str:
        return require_non_empty_str(value, "designator")

    @field_validator("layer", mode="before")
    @classmethod
    def _validate_component_layer(cls, value: Any) -> int:
        lid = _validate_int_field(value, "layer")
        if lid not in (int(PCB_LayerId.TOP_LAYER), int(PCB_LayerId.BOTTOM_LAYER)):
            raise ValidationError(
                f"Component layer must be TopLayer (1) or BottomLayer (2), got {lid}",
                details={"layer": lid},
            )
        return lid

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _validate_finite_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    def get_pad(self, pad_number: str) -> PCB_PrimitivePad:
        """Return component pad matching pad_number or raise NotFoundError."""
        require_non_empty_str(pad_number, "pad_number")
        for pad in self.pads:
            if pad.pad_number == pad_number:
                return pad
        raise NotFoundError(
            f"Pad {pad_number!r} not found on component {self.designator!r}",
            details={"component_uuid": self.uuid, "pad_number": pad_number},
        )

    def world_pad_position(self, pad_number: str) -> Point2D:
        """Compute pad world coordinates dynamically without mutating local pad.x/pad.y."""
        target = self.get_pad(pad_number)
        mirrored = self.layer == int(PCB_LayerId.BOTTOM_LAYER)
        rotated = rotate_point(
            Point2D(x=target.x, y=target.y),
            Point2D(x=0.0, y=0.0),
            self.rotation,
            mirrored=mirrored,
        )
        return Point2D(x=self.x + rotated.x, y=self.y + rotated.y)

    def world_pad_rotation(self, pad: PCB_PrimitivePad) -> float:
        """Return effective world rotation angle in degrees for a component pad."""
        if self.layer == int(PCB_LayerId.BOTTOM_LAYER):
            return self.rotation - pad.rotation
        return self.rotation + pad.rotation


class PCB_PrimitiveLine(JlcBaseModel):
    """PCB copper trace or graphic line segment."""

    uuid: str = Field(default_factory=require_uuid)
    layer: int = int(PCB_LayerId.TOP_LAYER)
    start: Point2D
    end: Point2D
    width: float
    net_name: str | None = None

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("layer", mode="before")
    @classmethod
    def _validate_layer(cls, value: Any) -> int:
        return _validate_int_field(value, "layer")

    @field_validator("width", mode="before")
    @classmethod
    def _validate_width(cls, value: Any) -> float:
        return require_positive(value, "width")

    @field_validator("net_name")
    @classmethod
    def _validate_net_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_non_empty_str(value, "net_name")


class PCB_PrimitiveArc(JlcBaseModel):
    """PCB circular copper or graphic arc."""

    uuid: str = Field(default_factory=require_uuid)
    layer: int = int(PCB_LayerId.TOP_LAYER)
    center: Point2D
    radius: float
    start_angle: float
    end_angle: float
    width: float
    net_name: str | None = None

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("layer", mode="before")
    @classmethod
    def _validate_layer(cls, value: Any) -> int:
        return _validate_int_field(value, "layer")

    @field_validator("radius", "width", mode="before")
    @classmethod
    def _validate_positive_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("start_angle", "end_angle", mode="before")
    @classmethod
    def _validate_angles(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    @field_validator("net_name")
    @classmethod
    def _validate_net_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_non_empty_str(value, "net_name")


class PCB_PrimitiveVia(JlcBaseModel):
    """PCB plated through/blind/buried via."""

    uuid: str = Field(default_factory=require_uuid)
    x: float
    y: float
    diameter: float
    drill_diameter: float
    start_layer: int = int(PCB_LayerId.TOP_LAYER)
    end_layer: int = int(PCB_LayerId.BOTTOM_LAYER)
    net_name: str | None = None

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("x", "y", mode="before")
    @classmethod
    def _validate_coords(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    @field_validator("diameter", "drill_diameter", mode="before")
    @classmethod
    def _validate_positive_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("start_layer", "end_layer", mode="before")
    @classmethod
    def _validate_layers(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info.field_name or "layer")

    @field_validator("net_name")
    @classmethod
    def _validate_net_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_non_empty_str(value, "net_name")

    @model_validator(mode="after")
    def _validate_drill_vs_diameter(self) -> PCB_PrimitiveVia:
        if self.drill_diameter > self.diameter:
            raise ValidationError(
                f"Via drill_diameter ({self.drill_diameter}) cannot exceed diameter ({self.diameter})",
                details={"diameter": self.diameter, "drill_diameter": self.drill_diameter},
            )
        return self


class PCB_PrimitivePour(JlcBaseModel):
    """PCB copper pour zone."""

    uuid: str = Field(default_factory=require_uuid)
    layer: int = int(PCB_LayerId.TOP_LAYER)
    points: list[Point2D]
    net_name: str
    clearance_mm: float = 0.2
    thermal_relief: bool = True
    priority: int = 0

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("layer", "priority", mode="before")
    @classmethod
    def _validate_ints(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info.field_name or "value")

    @field_validator("net_name")
    @classmethod
    def _validate_net_name(cls, value: str) -> str:
        return require_non_empty_str(value, "net_name")

    @field_validator("clearance_mm", mode="before")
    @classmethod
    def _validate_clearance(cls, value: Any) -> float:
        return require_non_negative(value, "clearance_mm")

    @field_validator("points")
    @classmethod
    def _validate_points(cls, value: list[Point2D]) -> list[Point2D]:
        if len(value) < 3:
            raise ValidationError("Copper pour must have at least 3 vertices")
        if not polygon_is_simple(value) or polygon_area(value) <= 0.0:
            raise ValidationError("Copper pour polygon must be simple and have non-zero area")
        return value


class PCB_PrimitiveText(JlcBaseModel):
    """PCB silkscreen, copper, or documentation text primitive."""

    uuid: str = Field(default_factory=require_uuid)
    layer: int = int(PCB_LayerId.TOP_SILK)
    text: str
    x: float
    y: float
    height: float = 1.0
    stroke_width: float = 0.15
    rotation: float = 0.0
    mirrored: bool = False

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("layer", mode="before")
    @classmethod
    def _validate_layer(cls, value: Any) -> int:
        return _validate_int_field(value, "layer")

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        return require_non_empty_str(value, "text")

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _validate_finite_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    @field_validator("height", "stroke_width", mode="before")
    @classmethod
    def _validate_positive_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")


class PCB_PrimitiveRegion(JlcBaseModel):
    """PCB keepout, board cutout, or solid polygon region."""

    uuid: str = Field(default_factory=require_uuid)
    layer: int = int(PCB_LayerId.KEEPOUT)
    region_type: str = "KEEPOUT"
    points: list[Point2D]

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("layer", mode="before")
    @classmethod
    def _validate_layer(cls, value: Any) -> int:
        return _validate_int_field(value, "layer")

    @field_validator("region_type")
    @classmethod
    def _validate_region_type(cls, value: str) -> str:
        if not isinstance(value, str) or value not in _ALLOWED_REGION_TYPES:
            raise ValidationError(
                f"Invalid region_type {value!r}; expected one of {sorted(_ALLOWED_REGION_TYPES)}",
                details={"region_type": value},
            )
        return value

    @field_validator("points")
    @classmethod
    def _validate_points(cls, value: list[Point2D]) -> list[Point2D]:
        if len(value) < 3:
            raise ValidationError("Region must have at least 3 vertices")
        if not polygon_is_simple(value) or polygon_area(value) <= 0.0:
            raise ValidationError("Region polygon must be simple and have non-zero area")
        return value


class PCB_PrimitiveHole(JlcBaseModel):
    """PCB standalone mounting or tooling drill hole."""

    uuid: str = Field(default_factory=require_uuid)
    x: float
    y: float
    diameter: float
    plated: bool = False

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("x", "y", mode="before")
    @classmethod
    def _validate_coords(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    @field_validator("diameter", mode="before")
    @classmethod
    def _validate_diameter(cls, value: Any) -> float:
        return require_positive(value, "diameter")


# ---------------------------------------------------------------------------
# Exact 2D primitive shape abstractions & distance calculations
# ---------------------------------------------------------------------------


def _rot_rect_vertices(
    cx: float,
    cy: float,
    width: float,
    height: float,
    rotation_deg: float,
) -> list[Point2D]:
    hw = width * 0.5
    hh = height * 0.5
    origin = Point2D(x=0.0, y=0.0)
    corners = [
        Point2D(x=-hw, y=-hh),
        Point2D(x=hw, y=-hh),
        Point2D(x=hw, y=hh),
        Point2D(x=-hw, y=hh),
    ]
    result: list[Point2D] = []
    for corner in corners:
        rot = rotate_point(corner, origin, rotation_deg, mirrored=False)
        result.append(Point2D(x=cx + rot.x, y=cy + rot.y))
    return result


def pad_to_shape(
    pad: PCB_PrimitivePad,
    center: Point2D | None = None,
    rotation_deg: float | None = None,
) -> tuple[Any, ...]:
    """Convert a PCB_PrimitivePad into an exact 2D shape tuple.

    Returns one of:
      ("circle", Point2D, radius)
      ("capsule", Point2D, Point2D, radius)
      ("polygon", list[Point2D])
    """
    pos = center if center is not None else Point2D(x=pad.x, y=pad.y)
    rot = pad.rotation if rotation_deg is None else rotation_deg
    if pad.shape == PadShape.ROUND and abs(pad.width - pad.height) <= 1e-9:
        return ("circle", pos, pad.width * 0.5)
    if pad.shape == PadShape.OVAL:
        if abs(pad.width - pad.height) <= 1e-9:
            return ("circle", pos, pad.width * 0.5)
        r = min(pad.width, pad.height) * 0.5
        half_span = abs(pad.width - pad.height) * 0.5
        origin = Point2D(x=0.0, y=0.0)
        if pad.width >= pad.height:
            local_a = Point2D(x=-half_span, y=0.0)
            local_b = Point2D(x=half_span, y=0.0)
        else:
            local_a = Point2D(x=0.0, y=-half_span)
            local_b = Point2D(x=0.0, y=half_span)
        ra = rotate_point(local_a, origin, rot, mirrored=False)
        rb = rotate_point(local_b, origin, rot, mirrored=False)
        return (
            "capsule",
            Point2D(x=pos.x + ra.x, y=pos.y + ra.y),
            Point2D(x=pos.x + rb.x, y=pos.y + rb.y),
            r,
        )
    return ("polygon", _rot_rect_vertices(pos.x, pos.y, pad.width, pad.height, rot))


def _shape_bbox(shape: tuple[Any, ...]) -> tuple[float, float, float, float]:
    kind = shape[0]
    if kind == "circle":
        _, c, r = shape
        return (c.x - r, c.y - r, c.x + r, c.y + r)
    if kind == "capsule":
        _, a, b, r = shape
        return (min(a.x, b.x) - r, min(a.y, b.y) - r, max(a.x, b.x) + r, max(a.y, b.y) + r)
    if kind == "polyline":
        _, pts, r = shape
        xs = [p.x for p in pts]
        ys = [p.y for p in pts]
        return (min(xs) - r, min(ys) - r, max(xs) + r, max(ys) + r)
    if kind == "polygon":
        _, verts = shape
        xs = [v.x for v in verts]
        ys = [v.y for v in verts]
        return (min(xs), min(ys), max(xs), max(ys))
    raise ValidationError(f"Unsupported shape kind: {kind!r}")


def _bboxes_within(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    pad: float,
) -> bool:
    return not (
        a[2] + pad < b[0]
        or b[2] + pad < a[0]
        or a[3] + pad < b[1]
        or b[3] + pad < a[1]
    )


def distance_point_to_shape(pt: Point2D, shape: tuple[Any, ...]) -> float:
    """Exact Euclidean distance from a point to a circle, capsule, polyline, or polygon shape."""
    from jlceda.core.geometry import (
        distance_point_to_point,
        distance_point_to_polygon,
        distance_point_to_segment,
    )

    kind = shape[0]
    if kind == "circle":
        _, center, radius = shape
        return max(0.0, distance_point_to_point(pt, center) - radius)
    if kind == "capsule":
        _, a, b, radius = shape
        return max(0.0, distance_point_to_segment(pt, a, b) - radius)
    if kind == "polyline":
        _, pts, radius = shape
        if len(pts) < 2:
            return max(0.0, distance_point_to_point(pt, pts[0]) - radius)
        d = min(
            distance_point_to_segment(pt, pts[i], pts[i + 1])
            for i in range(len(pts) - 1)
        )
        return max(0.0, d - radius)
    if kind == "polygon":
        _, verts = shape
        return distance_point_to_polygon(pt, verts)
    raise ValidationError(f"Unknown internal shape kind: {kind!r}")


def distance_segment_to_polygon(a: Point2D, b: Point2D, vertices: list[Point2D]) -> float:
    """Exact shortest Euclidean distance between segment ab and a closed polygon."""
    from jlceda.core.geometry import (
        distance_segment_to_segment,
        point_in_polygon,
        segments_intersect,
    )

    if point_in_polygon(a, vertices) or point_in_polygon(b, vertices):
        return 0.0
    n = len(vertices)
    for i in range(n):
        v1 = vertices[i]
        v2 = vertices[(i + 1) % n]
        if segments_intersect(a, b, v1, v2):
            return 0.0
    return min(
        distance_segment_to_segment(a, b, vertices[i], vertices[(i + 1) % n])
        for i in range(n)
    )


def distance_polygon_to_polygon(verts_a: list[Point2D], verts_b: list[Point2D]) -> float:
    """Exact shortest Euclidean distance between two closed polygons."""
    from jlceda.core.geometry import point_in_polygon

    for pt in verts_a:
        if point_in_polygon(pt, verts_b):
            return 0.0
    for pt in verts_b:
        if point_in_polygon(pt, verts_a):
            return 0.0
    n_a = len(verts_a)
    return min(
        distance_segment_to_polygon(verts_a[i], verts_a[(i + 1) % n_a], verts_b)
        for i in range(n_a)
    )


def distance_between_shapes(shape_a: tuple[Any, ...], shape_b: tuple[Any, ...]) -> float:
    """Exact shortest Euclidean distance between two 2D primitive shapes."""
    from jlceda.core.geometry import distance_segment_to_segment

    ka = shape_a[0]
    kb = shape_b[0]

    if ka == "circle":
        _, ca, ra = shape_a
        return max(0.0, distance_point_to_shape(ca, shape_b) - ra)
    if kb == "circle":
        _, cb, rb = shape_b
        return max(0.0, distance_point_to_shape(cb, shape_a) - rb)

    if ka == "capsule" and kb == "capsule":
        _, a1, a2, ra = shape_a
        _, b1, b2, rb = shape_b
        return max(0.0, distance_segment_to_segment(a1, a2, b1, b2) - (ra + rb))

    if ka == "capsule" and kb == "polygon":
        _, a1, a2, ra = shape_a
        _, verts = shape_b
        return max(0.0, distance_segment_to_polygon(a1, a2, verts) - ra)

    if ka == "polygon" and kb == "capsule":
        return distance_between_shapes(shape_b, shape_a)

    if ka == "polygon" and kb == "polygon":
        _, va = shape_a
        _, vb = shape_b
        return distance_polygon_to_polygon(va, vb)

    if ka == "polyline":
        _, pts, ra = shape_a
        if len(pts) < 2:
            return max(0.0, distance_point_to_shape(pts[0], shape_b) - ra)
        return min(
            distance_between_shapes(("capsule", pts[i], pts[i + 1], ra), shape_b)
            for i in range(len(pts) - 1)
        )

    if kb == "polyline":
        return distance_between_shapes(shape_b, shape_a)

    raise ValidationError(f"Unsupported shape kinds: {ka!r}, {kb!r}")

