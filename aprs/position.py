"""Represent various position formats"""

import math
import re
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol, cast, runtime_checkable

from attrs import define, field, fields

from .base91 import from_decimal, to_decimal
from .constants import PositionFormat
from .data_ext import RNG, CourseSpeed, DataExt
from .geo_util import ambiguate, deambiguate, dec2dm_lat, dec2dm_lng
from .symbol import Symbol

__author__ = "Masen Furer KF7HVM <kf7hvm@0x26.net>"
__copyright__ = "Copyright 2022 Masen Furer and Contributors"
__license__ = "Apache License, Version 2.0"


POSITION_UNCOMPRESSED_SIGNATURE = tuple("0123456789")
# APRS101 p26: "/A=aaaaaa", 6 digits, or "-" and 5 digits when negative
ALTITUDE_REX = re.compile(rb"/A=(-[0-9]{5}|[0-9]{6})")
# Minutes to add to an ambiguous position to place it in the middle of its box,
# by ambiguity level (APRS101 p24: 1 to 4 trailing digits replaced by spaces)
AMBIGUITY_CENTER_MINUTES = (
    Decimal(0),
    Decimal("0.05"),
    Decimal("0.5"),
    Decimal(5),
    Decimal(30),
)


# "DDMM.mm" (latitude) and "DDDMM.mm" (longitude), by number of degree digits
_DM_REX = {n: re.compile(r"[0-9]{%d}[0-9]{2}\.[0-9]{2}" % n) for n in (2, 3)}


def _decode_dm(text: str, degree_digits: int) -> Decimal:
    """
    Decode "DDMM.mm" or "DDDMM.mm", where trailing digits may be blanked.

    Blanked digits are centred in their range; digits that were sent are kept.
    """
    unblanked = text.replace(" ", "0")
    if not _DM_REX[degree_digits].fullmatch(unblanked):
        raise ValueError(f"{text!r} is not a valid coordinate")
    ambiguity = text.count(" ")
    if ambiguity > 4 or ambiguate(unblanked.encode("ascii"), ambiguity) != text.encode(
        "ascii"
    ):
        raise ValueError(f"{text!r}: only up to 4 trailing digits may be blanked")
    degrees = int(unblanked[:degree_digits])
    minutes = Decimal(unblanked[degree_digits:])
    max_degrees = 90 if degree_digits == 2 else 180
    if minutes >= 60 or degrees > max_degrees or (degrees == max_degrees and minutes):
        raise ValueError(f"{text!r} is out of range")
    # dm2decimal(degrees, minutes), without its str() round trips
    centered = (
        Decimal(degrees) + (minutes + AMBIGUITY_CENTER_MINUTES[ambiguity]) / 60
    ).normalize()
    # the middle of a box that touches a pole or 180° can lie past it
    return min(centered, Decimal(max_degrees))


def decode_position_uncompressed(data: bytes):
    """
    :return: dict with keys lat, long, sym_table_id, symbol_code, ambiguity,
        and long_ambiguity when the longitude has a different number of
        blanked digits than the latitude

    An ambiguous position (APRS101 p24) is placed in the middle of its box.
    Only blanked digits are centred, so a longitude sent with more precision
    than the latitude keeps it.
    """
    text = data.decode("latin1")
    if len(text) < 19 or not text.startswith(POSITION_UNCOMPRESSED_SIGNATURE):
        raise ValueError(f"{data[:19]!r} is not an uncompressed position")
    lat_text, lat_hemisphere = text[:7], text[7:8]
    long_text, long_hemisphere = text[9:17], text[17:18]
    if lat_hemisphere not in ("N", "S") or long_hemisphere not in ("E", "W"):
        raise ValueError(f"{data[:19]!r} is not an uncompressed position")
    lat = _decode_dm(lat_text, 2) * (-1 if lat_hemisphere == "S" else 1)
    long = _decode_dm(long_text, 3) * (-1 if long_hemisphere == "W" else 1)
    # APRS101 p24: the latitude sets the ambiguity
    ambiguity = deambiguate(lat_text.encode("ascii"))
    long_ambiguity = deambiguate(long_text.encode("ascii"))
    extra = {} if long_ambiguity == ambiguity else {"long_ambiguity": long_ambiguity}
    return dict(
        lat=lat,
        sym_table_id=data[8:9],
        long=long,
        symbol_code=data[18:19],
        ambiguity=ambiguity,
        **extra,
    )


def encode_position_uncompressed(
    lat: float | Decimal,
    long: float | Decimal,
    sym_table_id: bytes,
    symbol_code: bytes,
    ambiguity: int | None = None,
    long_ambiguity: int | None = None,
) -> bytes:
    if long_ambiguity is None:
        long_ambiguity = ambiguity
    return b"".join(
        [
            ambiguate(dec2dm_lat(lat), ambiguity),
            sym_table_id,
            ambiguate(dec2dm_lng(long), long_ambiguity),
            symbol_code,
        ]
    )


def decompress_lat(data: str) -> float:
    return 90 - to_decimal(data) / 380926


def compress_lat(data: float) -> bytes:
    return from_decimal(int(round(380926 * (90 - data))), width=4).encode("ascii")


def decompress_long(data: str) -> float:
    return -180 + to_decimal(data) / 190463


def compress_long(data: float) -> bytes:
    return from_decimal(int(round(190463 * (180 + data))), width=4).encode("ascii")


def decode_position_compressed(data: bytes):
    """
    :return: dict with keys lat, long, sym_table_id, symbol_code, data_ext,
        and altitude_ft when the cs bytes hold an altitude
    """
    if len(data) < 13 or chr(data[0]) in POSITION_UNCOMPRESSED_SIGNATURE:
        raise ValueError(f"{data[:13]!r} is not a compressed position")
    text = data.decode("latin1")
    sym_table_id = data[0:1]
    lat = Decimal(str(decompress_lat(text[1:5])))
    long = Decimal(str(decompress_long(text[5:9])))
    symbol_code = data[9:10]
    c_ext = text[10:12]
    comp_type = data[12] - 33
    init_kwargs = {}
    data_ext = b""

    # APRS101 p38-40: a space in c means no course/speed, range or altitude,
    # and s is ignored (but kept so the position re-encodes unchanged)
    gga_source = (comp_type >> 3) & 0b11 == 0b10
    if c_ext[0] == " ":
        # "  " is the default, so it's only kept where cs would otherwise
        # be filled in with an altitude from the comment's "/A="
        if c_ext != "  " or gga_source:
            init_kwargs["ignored_cs"] = data[10:12]
    else:
        if gga_source:
            # GGA source: cs is an altitude
            init_kwargs["altitude_ft"] = 1.002 ** to_decimal(c_ext)
        elif c_ext[0] == "{":
            data_ext = RNG(range=2 * 1.08 ** to_decimal(c_ext[1]))
        else:
            data_ext = CourseSpeed(
                course=to_decimal(c_ext[0]) * 4, speed=1.08 ** to_decimal(c_ext[1]) - 1
            )

    return dict(
        sym_table_id=sym_table_id,
        lat=lat,
        long=long,
        symbol_code=symbol_code,
        data_ext=data_ext,
        compression_type=comp_type,
        **init_kwargs,
    )


# Compression type bytes used when encoding a Position that wasn't decoded:
# current GPS fix, compressed origin; GGA source when cs holds an altitude
COMPRESSION_TYPE_DEFAULT = ord("#") - 33
COMPRESSION_TYPE_ALTITUDE = ord("S") - 33


def cs_holds_altitude(
    compression_type: int | None, data_ext=None, ignored_cs: bytes | None = None
) -> bool:
    """
    Whether a compressed position's cs bytes carry its altitude: its
    compression type says the fix came from a GGA sentence (APRS101 p39).
    A position built without a compression type gets one that does, when it
    has no course/speed or range. A position decoded with blank cs bytes
    (``ignored_cs``) keeps them blank.
    """
    if data_ext or ignored_cs is not None:
        return False
    if compression_type is None:
        return True
    return (compression_type >> 3) & 0b11 == 0b10


def _encode_cs(
    data_ext, altitude_ft, ignored_cs=None, compression_type: int | None = None
) -> bytes:
    if isinstance(data_ext, CourseSpeed):
        return (
            # 360 (due north) is code 0: code 90 ("{") marks a range
            from_decimal(int(data_ext.course) % 360 // 4, 1)
            + from_decimal(int(round(math.log(data_ext.speed + 1, 1.08))), 1)
        ).encode("ascii")
    if isinstance(data_ext, RNG):
        return b"{" + from_decimal(
            int(round(math.log(data_ext.range / 2, 1.08))), 1
        ).encode("ascii")
    if altitude_ft is not None and cs_holds_altitude(
        compression_type, ignored_cs=ignored_cs
    ):
        if altitude_ft <= 0:
            # 1.002**c cannot produce 0 (or a negative value); encode the
            # lowest valid code instead of failing on math.log()'s domain error
            return from_decimal(0, 2).encode("ascii")
        return from_decimal(int(round(math.log(altitude_ft, 1.002))), 2).encode("ascii")
    return ignored_cs or b"  "


def encode_position_compressed(  # pylint: disable=too-many-arguments
    lat,
    long,
    sym_table_id,
    symbol_code,
    ambiguity=None,  # pylint: disable=unused-argument
    data_ext=None,
    altitude_ft=None,
    compression_type=None,
    ignored_cs=None,
) -> bytes:
    if compression_type is None:
        compression_type = (
            COMPRESSION_TYPE_ALTITUDE
            if altitude_ft is not None and not data_ext
            else COMPRESSION_TYPE_DEFAULT
        )
    return b"".join(
        [
            sym_table_id,
            compress_lat(lat),
            compress_long(long),
            symbol_code,
            _encode_cs(data_ext, altitude_ft, ignored_cs, compression_type),
            bytes([compression_type + 33]),
        ]
    )


def _in_range(limit):
    def validator(instance, attribute, value):
        if not -limit <= value <= limit:
            raise ValueError(f"{attribute.name} must be within ±{limit}, got {value!r}")

    return validator


def _symbol_byte(value: str | bytes) -> bytes:
    """A symbol table id or code, given as bytes or a one-character str."""
    return value.encode("latin-1") if isinstance(value, str) else bytes(value)


def _coordinate(value: float | Decimal) -> float:
    """
    Accept a Decimal coordinate. ``Position.__attrs_post_init__`` keeps it
    as the exact value and stores the float.
    """
    return cast(float, value)


EARTH_RADIUS_KM = 6371.0088
"""The mean Earth radius, for distances."""


def _lat_lon(point) -> tuple[float, float]:
    """(lat, lon) of a Position, a report with a position, or a tuple."""
    if isinstance(point, tuple):
        lat, lon = point
    else:
        lat, lon = point.lat, point.long
        if lat is None or lon is None:
            raise ValueError(f"{point!r} has no position")
    return float(lat), float(lon)


@define(frozen=True, slots=True, kw_only=True)
class Position:
    """
    Represents a position including any data extension.

    Fields are keyword-only: ``Position(lat=46.1, lon=-122.9)``.
    """

    __match_args__ = ("lat", "long")

    position_format: PositionFormat = field(default=PositionFormat.Uncompressed)
    lat: float = field(default=0.0, converter=_coordinate, validator=_in_range(90))
    """
    Degrees north, always a float. A ``Decimal`` is accepted, and kept as
    ``lat_decimal``.
    """
    sym_table_id: bytes = field(default=b"/", converter=_symbol_byte)
    long: float = field(default=0.0, converter=_coordinate, validator=_in_range(180))
    """
    Degrees east, always a float; also accepted and readable as ``lon``. A
    ``Decimal`` is accepted, and kept as ``long_decimal``.
    """
    symbol_code: bytes = field(default=b"-", converter=_symbol_byte)
    altitude_ft: float | None = field(default=None)
    """Whole feet from "/A=", a float from compressed cs bytes."""
    data_ext: bytes | DataExt = field(default=b"")
    ambiguity: int = field(default=0)
    """Uncompressed only: how many trailing digits are blanked (0-4)."""
    long_ambiguity: int | None = field(default=None)
    """
    Uncompressed only: blanked longitude digits, when they differ from the
    latitude's; None means the same as ambiguity.
    """
    compression_type: int | None = field(default=None)
    """Compressed only: the type byte (minus 33); None picks a default."""
    ignored_cs: bytes | None = field(default=None)
    """
    Compressed only: cs bytes starting with a space, which carry no data.
    They are sent as they are, and an altitude goes in the comment as "/A=".
    """
    _lon: float | Decimal | None = field(default=None, alias="lon", eq=False, repr=False)
    """``Position(lon=...)``: sets ``long``."""
    _symbol: "Symbol | str | None" = field(
        default=None, alias="symbol", eq=False, repr=False
    )
    """``Position(symbol="/>")``: sets ``sym_table_id`` and ``symbol_code``."""
    _lat_decimal: Decimal | None = field(default=None, init=False, eq=False, repr=False)
    _long_decimal: Decimal | None = field(default=None, init=False, eq=False, repr=False)

    def __attrs_post_init__(self) -> None:
        if self._lon is not None:
            _in_range(180)(self, fields(Position).long, self._lon)
            object.__setattr__(self, "long", self._lon)
            object.__setattr__(self, "_lon", None)
        # decoded coordinates are exact Decimals: keep them for encoding
        # and lat_decimal/long_decimal, and give everyone else a float
        for name in ("lat", "long"):
            value = getattr(self, name)
            if isinstance(value, Decimal):
                object.__setattr__(self, f"_{name}_decimal", value)
            object.__setattr__(self, name, float(value))
        if self._symbol is not None:
            symbol = Symbol.from_str(self._symbol)
            object.__setattr__(self, "sym_table_id", symbol.table)
            object.__setattr__(self, "symbol_code", symbol.code)
            object.__setattr__(self, "_symbol", None)

    @property
    def lon(self) -> float:
        """The longitude: the same as ``long``."""
        return self.long

    @property
    def lat_decimal(self) -> Decimal:
        """The latitude as a Decimal: exact when decoded from a packet."""
        if self._lat_decimal is not None:
            return self._lat_decimal
        return Decimal(repr(self.lat))

    @property
    def long_decimal(self) -> Decimal:
        """The longitude as a Decimal: exact when decoded from a packet."""
        if self._long_decimal is not None:
            return self._long_decimal
        return Decimal(repr(self.long))

    @property
    def symbol(self) -> Symbol:
        """The symbol table and code as one value."""
        return Symbol(self.sym_table_id, self.symbol_code)

    def distance_to(self, other: "Position | HasPosition | tuple[float, float]") -> float:
        """
        The great-circle distance in km to ``other``: a Position, a report
        with a position, or a (lat, lon) tuple.

        >>> round(Position(lat=47.6, lon=-122.3).distance_to((45.5, -122.7)))
        236
        """
        lat1, lon1 = map(math.radians, _lat_lon(self))
        lat2, lon2 = map(math.radians, _lat_lon(other))
        a = (
            math.sin((lat2 - lat1) / 2) ** 2
            + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
        )
        return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))

    def bearing_to(self, other: "Position | HasPosition | tuple[float, float]") -> float:
        """
        The initial bearing in degrees (0-360, clockwise from true north) to
        ``other``.

        >>> round(Position(lat=47.6, lon=-122.3).bearing_to((45.5, -122.7)))
        188
        """
        lat1, lon1 = map(math.radians, _lat_lon(self))
        lat2, lon2 = map(math.radians, _lat_lon(other))
        dlon = lon2 - lon1
        x = math.sin(dlon) * math.cos(lat2)
        y = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(
            dlon
        )
        return math.degrees(math.atan2(x, y)) % 360

    @classmethod
    def from_bytes_with_data_and_remainder(
        cls, raw: bytes
    ) -> tuple["Position", bytes, bytes]:
        """
        Create a Position from raw packet bytes.

        :return: a Position and remaining bytes, which may be any unparsed
            extended data or comments.
        """
        try:
            (
                position_format,
                position,
            ) = PositionFormat.Uncompressed, decode_position_uncompressed(raw[:19])
            data, remainder = raw[:19], raw[19:]
        except ValueError:
            try:
                (
                    position_format,
                    position,
                ) = PositionFormat.Compressed, decode_position_compressed(raw[:13])
                data, remainder = raw[:13], raw[13:]
            except ValueError:  # pylint: disable=try-except-raise
                # eventually we may try to decode other position types here
                raise
        # try to decode extended data; a compressed position carries
        # course/speed or range in its cs bytes (APRS101 p36), so text after
        # it (e.g. an igate's PHG) stays in the comment
        data_ext = b""
        if position_format is PositionFormat.Uncompressed:
            data_ext, remainder = DataExt.split_parse(remainder)
        # try to find the altitude comment
        alt_match = ALTITUDE_REX.search(remainder)
        if alt_match and "altitude_ft" not in position:
            # a compressed altitude (in cs) takes precedence
            position["altitude_ft"] = int(alt_match.group(1))
        return (
            cls(
                position_format=position_format,
                data_ext=data_ext or position.pop("data_ext", b""),
                **position,
            ),
            data,
            remainder,
        )

    def __bytes__(self) -> bytes:
        if self.position_format is PositionFormat.Uncompressed:
            return b"".join(
                [
                    encode_position_uncompressed(
                        self.lat_decimal,
                        self.long_decimal,
                        self.sym_table_id,
                        self.symbol_code,
                        ambiguity=self.ambiguity,
                        long_ambiguity=self.long_ambiguity,
                    ),
                    bytes(self.data_ext),
                ]
            )
        if self.position_format is PositionFormat.Compressed:
            return encode_position_compressed(
                self.lat,
                self.long,
                self.sym_table_id,
                self.symbol_code,
                data_ext=self.data_ext,
                altitude_ft=self.altitude_ft,
                compression_type=self.compression_type,
                ignored_cs=self.ignored_cs,
            )
        raise ValueError(f"Unknown position format: {self.position_format!r}")


DF_REPORT = re.compile(rb"/([0-9]{3})/([0-9])([0-9])([0-9])")
"""The /BRG/NRQ that follows the course/speed of a DF report (APRS101 p30)."""


@define(frozen=True, slots=True)
class DirectionFinding:
    """A DF report's bearing and its number/range/quality (NRQ) digits."""

    bearing: int
    """Degrees, 001-360."""
    hits: int
    """N: hits per period, 0 (useless) to 8; 9 means manually reported."""
    range_code: int
    """R: the range is 2**R miles."""
    quality: int
    """Q: 0 is useless, 1-9 narrow the beamwidth (see ``beamwidth``)."""

    @property
    def range_mi(self) -> int:
        """The range in miles."""
        return 2**self.range_code

    @property
    def beamwidth(self) -> int | None:
        """Degrees of beamwidth for quality 1-9 (APRS101 p30); None for 0."""
        return (None, 240, 120, 64, 32, 16, 8, 4, 2, 1)[self.quality]

    def __bytes__(self) -> bytes:
        return b"/%03d/%d%d%d" % (self.bearing, self.hits, self.range_code, self.quality)


# pylint: disable=no-member,inconsistent-return-statements
class PositionMixin:
    if TYPE_CHECKING:
        # provided by the attrs class this is mixed into (read-only: frozen)
        @property
        def _position(self) -> Position | None: ...

    @property
    def position(self) -> Position | None:
        """The Position, with its format, ambiguity and data extension."""
        return self._position

    @property
    def lat(self) -> float | None:
        if self._position:
            return self._position.lat

    @property
    def long(self) -> float | None:
        if self._position:
            return self._position.long

    @property
    def lon(self) -> float | None:
        """The longitude: the same as ``long``."""
        return self.long

    @property
    def symbol(self) -> Symbol | None:
        """The symbol table and code as one value."""
        if self._position:
            return self._position.symbol

    @property
    def sym_table_id(self) -> bytes | None:
        if self._position:
            return self._position.sym_table_id

    @property
    def symbol_code(self) -> bytes | None:
        if self._position:
            return self._position.symbol_code

    @property
    def altitude_ft(self) -> float | None:
        if self._position:
            return self._position.altitude_ft

    @property
    def data_ext(self) -> DataExt | bytes:
        if self._position:
            return self._position.data_ext
        return b""

    @property
    def df(self) -> DirectionFinding | None:
        """
        The bearing and NRQ of a DF report: a "\\" symbol with course/speed
        followed by "/BRG/NRQ" (APRS101 p30); None otherwise.
        """
        if self.symbol_code != b"\\" or not isinstance(self.data_ext, CourseSpeed):
            return None
        match = DF_REPORT.match(getattr(self, "comment", b""))
        if match is None:
            return None
        return DirectionFinding(*(int(g) for g in match.groups()))

    @property
    def weather(self):  # -> aprs.weather.Weather | None
        """
        Weather after a position with the ``_`` (weather station) symbol:
        wind from the course/speed extension, then the comment's fields.
        None for other symbols.
        """
        if self.symbol_code != b"_":
            return None
        from .weather import weather_from_comment  # pylint: disable=import-outside-toplevel

        return weather_from_comment(getattr(self, "comment", b""), self.data_ext)

    @property
    def comment_telemetry(self):  # -> aprs.telemetry.CommentTelemetry | None
        """Base91 telemetry (``|ss1122|``) in the comment, else None."""
        from .telemetry import CommentTelemetry  # pylint: disable=import-outside-toplevel

        return CommentTelemetry.from_comment(getattr(self, "comment", b""))

    def _altitude_in_cs(self) -> bool:
        position = self._position
        return (
            position is not None
            and position.position_format is PositionFormat.Compressed
            and cs_holds_altitude(
                position.compression_type, position.data_ext, position.ignored_cs
            )
        )

    def altitude_and_comment(self) -> bytes:
        """
        The comment, with an "/A=" for ``altitude_ft`` when it isn't carried
        in compressed cs bytes.

        A decoded "/A=" stays where it was in the comment, holding the current
        ``altitude_ft``: re-encoding a decoded report gives back its bytes,
        and a changed altitude replaces the old one. Without an altitude, the
        "/A=" is dropped from the comment.
        """
        comment = getattr(self, "comment", b"")
        if self._altitude_in_cs():
            return comment
        match = ALTITUDE_REX.search(comment)
        altitude = self.altitude_ft
        if match is None:
            return self.format_altitude() + comment
        if altitude is not None and int(match.group(1)) == altitude:
            return comment  # unchanged: keep the bytes as heard
        replacement = b"" if altitude is None else b"/A=%06d" % altitude
        return comment[: match.start()] + replacement + comment[match.end() :]

    def format_altitude(self) -> bytes:
        """The "/A=" comment for altitude_ft, unless it's already encoded."""
        if self._altitude_in_cs():
            return b""  # carried in the compressed cs bytes
        if self.altitude_ft is not None and not ALTITUDE_REX.search(
            getattr(self, "comment", b"")
        ):
            return b"/A=%06d" % self.altitude_ft
        return b""


@runtime_checkable
class HasPosition(Protocol):
    """
    A report that can carry a position: position, object, item and Mic-E
    reports. ``position`` (and ``lat``/``long``/``lon``) are None when a
    report has no position.

    >>> import aprs
    >>> frame = aprs.APRSFrame.from_str("N0CALL>APRS:!4610.00N/12255.00W-")
    >>> isinstance(frame.info, aprs.HasPosition)
    True
    """

    @property
    def position(self) -> Position | None: ...

    @property
    def lat(self) -> float | None: ...

    @property
    def long(self) -> float | None: ...

    @property
    def lon(self) -> float | None: ...
