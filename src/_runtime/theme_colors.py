"""Pi theme OKLCH/OKHSL to sRGB, following pi-tui/colors.ts and oklab.ts.

The OKHSL algorithm is copyright (c) 2021 Björn Ottosson (MIT).
Pi is copyright (c) 2025 Mario Zechner. See builtin/themes/LICENSE.
"""

import math
import re


_LMS = (
    (.3963377773761749, .2158037573099136),
    (-.1055613458156586, -.0638541728258133),
    (-.0894841775298119, -1.2914855480194092),
)
_RGB = (
    (4.0767416360759583, -3.3077115392580629, .2309699031821043),
    (-1.2684379732850315, 2.6097573492876882, -.341319376002657),
    (-.0041960761386756, -.7034186179359362, 1.7076146940746117),
)
_FIT = (
    (1.19086277, 1.76576728, .59662641, .75515197, .56771245),
    (.73956515, -.45954404, .08285427, .12541073, -.14503204),
    (1.35733652, -.00915799, -1.1513021, -.50559606, .00692167),
)
_NUMBER = r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)"
_HSL = re.compile(rf"okhsl\(\s*{_NUMBER}(?:deg)?\s+{_NUMBER}(%)?\s+{_NUMBER}(%)?\s*\)", re.I)
_LCH = re.compile(rf"oklch\(\s*{_NUMBER}(%)?\s+{_NUMBER}\s+{_NUMBER}(?:deg)?\s*\)", re.I)


def _dot(weights, values):
    return sum(a * b for a, b in zip(weights, values))


def _linear(light, chroma, slopes):
    cubes = [(light + chroma * slope) ** 3 for slope in slopes]
    return [_dot(row, cubes) for row in _RGB]


def _edge_step(row, light, chroma, slopes, edge):
    base = [light + chroma * slope for slope in slopes]
    f = _dot(row, (v ** 3 for v in base)) - edge
    first = _dot(row, (3 * s * v * v for s, v in zip(slopes, base)))
    second = _dot(row, (6 * s * s * v for s, v in zip(slopes, base)))
    denominator = first * first - .5 * f * second
    if not denominator:
        return math.inf
    ratio = first / denominator
    return -f * ratio if edge == 0 or ratio >= 0 else math.inf


def _hsl_chroma(light, saturation, a, b, slopes):
    channel = 0 if -1.8817031*a - .80936501*b > 1 else 1 if 1.8144408*a - 1.19445267*b > 1 else 2
    sat = _dot(_FIT[channel], (1, a, b, a*a, a*b))
    peak = sat + _edge_step(_RGB[channel], 1, sat, slopes, 0)
    cusp = max(_linear(1, peak, slopes)) ** (-1/3)
    top_s, top_t = peak, cusp * peak / (1 - cusp)
    triangle = min(light * top_s, (1 - light) * top_t)
    maximum = triangle
    if light > cusp:
        maximum += min(_edge_step(row, light, triangle, slopes, 1) for row in _RGB)
    mid_s = .11516993 + 1 / (7.4477897 + 4.1590124*b + a*(-2.19557347 + 1.75198401*b
            + a*(-2.13704948 - 10.02301043*b + a*(-4.24894561 + 5.38770819*b + 4.69891013*a))))
    mid_t = .11239642 + 1 / (1.6132032 - .68124379*b + a*(.40370612 + .90148123*b
            + a*(-.27087943 + .6122399*b + a*(.00299215 - .45399568*b - .14661872*a))))
    middle = .9 * maximum / triangle * math.hypot((light*mid_s)**-2, ((1-light)*mid_t)**-2)**-.5
    low = 1 / math.hypot(1 / (light * .4), 1 / ((1-light) * .8))
    if saturation < .8:
        t, start, slope, span = 1.25 * saturation, 0, .8 * low, middle
    else:
        t, start, slope, span = 5 * (saturation-.8), middle, .3125 * middle**2 / low, maximum-middle
    return start + t * slope / (1 - (1 - slope / span) * t)


def perceptual_hex(value):
    hsl = _HSL.fullmatch(value)
    lch = _LCH.fullmatch(value) if not hsl else None
    if hsl:
        hue = float(hsl[1])
        saturation = float(hsl[2]) / (100 if hsl[3] else 1)
        level = float(hsl[4]) / (100 if hsl[5] else 1)
        if not (0 <= saturation <= 1 and 0 <= level <= 1):
            raise ValueError(f"Invalid OKHSL color: {value}")
        light = level * (level + .206) / (((1 + .206) / 1.03) * (level + .03))
    elif lch:
        light = float(lch[1]) / (100 if lch[2] else 1)
        chroma, hue = float(lch[3]), float(lch[4])
        if not (0 <= light <= 1 and math.isfinite(chroma) and chroma >= 0):
            raise ValueError(f"Invalid OKLCH color: {value}")
    else:
        raise ValueError(f"Invalid theme color: {value}")
    if not math.isfinite(hue):
        raise ValueError(f"Invalid hue: {value}")
    angle = math.radians(hue % 360)
    a, b = math.cos(angle), math.sin(angle)
    slopes = [_dot(row, (a, b)) for row in _LMS]
    if hsl:
        chroma = _hsl_chroma(light, saturation, a, b, slopes) if 0 < level < 1 and saturation else 0
    linear = _linear(light, chroma, slopes)
    if lch and not all(-1e-7 <= c <= 1.0000001 for c in linear):
        low, high = 0, chroma
        linear = _linear(light, 0, slopes)
        for _ in range(20):
            midpoint = (low + high) / 2
            sample = _linear(light, midpoint, slopes)
            if all(-1e-7 <= c <= 1.0000001 for c in sample):
                low, linear = midpoint, sample
            else:
                high = midpoint
    srgb = [1.055 * c**(1/2.4) - .055 if c > .0031308 else 12.92*c for c in linear]
    return "#" + "".join(f"{int(min(1, max(0, c))*255 + .5):02x}" for c in srgb)
