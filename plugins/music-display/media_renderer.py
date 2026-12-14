"""Plugin-owned artwork effects, animation frames, and spectrum rasterization."""

from __future__ import annotations

from collections import OrderedDict
from hashlib import sha256
from io import BytesIO
import math
import colorsys
import weakref
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Sequence

from PIL import Image, ImageDraw, ImageOps, ImageFilter, ImageEnhance
from transitions import ease


def crossfade_images(old, new, progress):
    if progress <= 0:
        return old
    if progress >= 1:
        return new
    if old.size != new.size:
        old = old.resize(new.size, Image.Resampling.BICUBIC)
    # Blend premultiplied color so transparent disc punches do not create dark rims.
    return Image.blend(old.convert("RGBa"), new.convert("RGBa"), progress).convert("RGBA")


class ImageFade:
    """Independent background fade, retaining the visible blend on rapid skips."""
    def __init__(self):
        self.key = None
        self.old = self.new = None
        self.started = 0.0

    def sample(self, now, duration):
        if self.new is None:
            return None
        progress = 1 if duration <= 0 else min(1, max(0, (now-self.started)/duration))
        return crossfade_images(self.old, self.new, ease(progress))

    def render(self, png, now, duration):
        key = sha256(png).digest()
        if key != self.key:
            visible = self.sample(now, duration)
            with Image.open(BytesIO(png)) as source:
                self.new = source.convert("RGBA")
            self.old = visible if visible is not None else self.new
            if self.old.size != self.new.size:
                self.old = self.old.resize(self.new.size, Image.Resampling.BICUBIC)
            self.key = key
            self.started = now if visible is not None else now-duration
        active = self.old is not self.new and duration > 0 and now-self.started < duration
        if not active:
            self.old = self.new
            return png, False
        return _png(self.sample(now, duration)), True


class AlbumPalette:
    """Sample a small cover thumbnail into up to five representative colors."""
    def __init__(self):
        self._cache = OrderedDict()

    def colors(self, data):
        key = sha256(data).digest()
        if key not in self._cache:
            with Image.open(BytesIO(data)) as image:
                thumbnail = image.convert("RGB").resize((48, 48), Image.Resampling.BOX)
            quantized = thumbnail.quantize(colors=5)
            palette = quantized.getpalette()
            sampled = [tuple(palette[i*3:i*3+3]) for count, i in
                       sorted(quantized.getcolors(), reverse=True) if count >= 12]
            # Keep dark/monochrome covers usable without inventing a different hue.
            def readable(rgb):
                h, s, v = colorsys.rgb_to_hsv(*(c/255 for c in rgb))
                return tuple(round(c*255) for c in colorsys.hsv_to_rgb(h, s, max(.32, v)))
            sampled = sorted((readable(rgb) for rgb in sampled),
                             key=lambda rgb: colorsys.rgb_to_hsv(*(c/255 for c in rgb))[0])
            if sampled:
                while len(sampled) < 5:
                    sampled.append(sampled[-1])
            self._cache[key] = tuple(sampled)
            while len(self._cache) > 8:
                self._cache.popitem(last=False)
        self._cache.move_to_end(key)
        return self._cache[key]


class PaletteFade:
    """Crossfade album-derived EQ colors independently of artwork changes."""

    def __init__(self):
        self.old = ()
        self.new = ()
        self.started = 0.0

    def reset(self):
        self.old = self.new = ()
        self.started = 0.0

    def sample(self, now, duration):
        if not self.new:
            return (), 1.0
        progress = 1.0 if not self.old or duration <= 0 else max(
            0.0, min(1.0, (now - self.started) / duration))
        if progress >= 1:
            return self.new, 1.0
        palette = tuple(tuple(round(a + (b-a) * progress) for a, b in zip(old, new))
                        for old, new in zip(self.old, self.new))
        return palette, progress

    def update(self, palette, now, duration):
        palette = tuple(tuple(int(channel) for channel in color[:3]) for color in (palette or ()))
        if palette == self.new:
            current, progress = self.sample(now, duration)
            return current, bool(self.old and progress < 1)
        current, _ = self.sample(now, duration)
        self.old = current or palette
        self.new = palette
        self.started = now if current else now - duration
        sampled, progress = self.sample(now, duration)
        return sampled, bool(self.old and progress < 1)


class BackgroundRenderer:
    def __init__(self):
        self._cache = OrderedDict()
        self._edges = OrderedDict()

    def edges(self, png):
        """Cached edge extensions for the host's six/two-unit content inset."""
        key = sha256(png).digest()
        if key not in self._edges:
            with Image.open(BytesIO(png)) as source:
                source = source.convert("RGB")
                top = source.crop((0, 0, source.width, 1)).resize((64, 1))
                bottom = source.crop((0, source.height - 1, source.width, source.height)).resize((64, 1))
                colors = [(top.getpixel((i, 0)), bottom.getpixel((i, 0))) for i in range(64)]
                sides = (source.crop((0, 0, 1, source.height)),
                         source.crop((source.width - 1, 0, source.width, source.height)))
            self._edges[key] = colors, sides
            while len(self._edges) > 8:
                self._edges.popitem(last=False)
        self._edges.move_to_end(key)
        return self._edges[key]

    def render(self, data, width, height, blur, brightness):
        # Bound the work; the intentionally blurred image needs no full-size frame.
        scale = min(1.0, 480 / max(width, height))
        dimensions = (max(1, round(width * scale)), max(1, round(height * scale)))
        key = (sha256(data).digest(), dimensions, blur, brightness)
        if key not in self._cache:
            with Image.open(BytesIO(data)) as source:
                backdrop = ImageOps.fit(source.convert("RGB"), dimensions)
            backdrop = backdrop.filter(ImageFilter.GaussianBlur(max(0, blur) * scale))
            backdrop = ImageEnhance.Brightness(backdrop).enhance(max(0, brightness) / 100)
            self._cache[key] = _png(backdrop)
            while len(self._cache) > 8:
                self._cache.popitem(last=False)
        self._cache.move_to_end(key)
        return self._cache[key]


def with_opacity(image, opacity):
    if opacity >= 1:
        return image
    result = image.copy()
    alpha = round(max(0.0, opacity) * 255)
    result.putalpha(image.getchannel("A").point([round(value * alpha / 255) for value in range(256)]))
    return result


def transform_artwork(image, scale=1.0, angle=0.0, pixelated=False, canvas_size=None):
    """Transform the completed bitmap, including its edge and center punch."""
    resample = Image.Resampling.NEAREST if pixelated else Image.Resampling.BICUBIC
    side = int(canvas_size or image.width)
    if scale <= .001:
        return Image.new("RGBA", (side, side))
    # Inverse mapping into a constant canvas: never resize rotated bounds.
    radians = math.radians(angle)
    c, s = math.cos(radians)/scale, math.sin(radians)/scale
    cx, cy, center = image.width/2, image.height/2, side/2
    return image.transform((side, side), Image.Transform.AFFINE,
                           (c, s, cx-(c+s)*center, -s, c, cy+(s-c)*center),
                           resample=resample)


def swipe_artwork(old, new, offsets):
    """Two finished covers slide together through one clipped square viewport."""
    result = Image.new("RGBA", new.size)
    for source, offset in zip((old, new), offsets):
        result.alpha_composite(source, (round(offset * new.width), 0))
    return result


class ArtworkFiles:
    """Immutable PNGs for the original SDK's pixel-positioned canvas images.

    GreenSplit caches pixmaps by path, so overwriting a fixed filename would
    freeze rotation. Content-addressed files keep cached frames correct.
    """

    def __init__(self, limit=256):
        self.limit = limit
        self._directory = None
        self._paths = OrderedDict()
        self._images = OrderedDict()

    def image_path(self, image, *, immutable=False):
        # Renderer-owned stills/angles are immutable. Reuse their encoded PNG
        # as well as their pixels; a cached rotation used to be encoded again
        # on every frame. Weak references avoid retaining another image cache.
        identity = id(image)
        if immutable:
            cached = self._images.get(identity)
            if cached is not None and cached[0]() is image and cached[1] in self._paths:
                self._images.move_to_end(identity)
                self._paths.move_to_end(cached[1])
                return str(self._paths[cached[1]])
        data = _png(image)
        path = self.png_path(data)
        if immutable:
            self._images[identity] = (weakref.ref(image), sha256(data).hexdigest())
            self._images.move_to_end(identity)
            while len(self._images) > self.limit:
                self._images.popitem(last=False)
        return path

    def png_path(self, data):
        """Store existing PNG bytes directly, without decoding/re-encoding."""
        if self._directory is None:
            self._directory = TemporaryDirectory(prefix="greensplit-spotify-art-")
        key = sha256(data).hexdigest()
        path = self._paths.get(key)
        if path is None:
            path = Path(self._directory.name) / (key + ".png")
            path.write_bytes(data)
            self._paths[key] = path
        self._paths.move_to_end(key)
        while len(self._paths) > self.limit:
            _, old = self._paths.popitem(last=False)
            old.unlink(missing_ok=True)
        return str(path)

    def close(self):
        self._paths.clear()
        self._images.clear()
        if self._directory is not None:
            self._directory.cleanup()
            self._directory = None


def _png(image: Image.Image) -> bytes:
    output = BytesIO()
    image.save(output, "PNG", compress_level=1)
    return output.getvalue()


def _argb(value: str, fallback: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    text = str(value).strip().lstrip("#")
    try:
        if len(text) == 8:
            alpha, red, green, blue = (int(text[index:index + 2], 16) for index in (0, 2, 4, 6))
            return red, green, blue, alpha
        if len(text) == 6:
            red, green, blue = (int(text[index:index + 2], 16) for index in (0, 2, 4))
            return red, green, blue, 255
    except ValueError:
        pass
    return fallback


def _smooth_disc_mask(size: int, radius: float, hole: float = 0.0) -> Image.Image:
    scale = 4
    mask = Image.new("L", (size * scale, size * scale), 0)
    draw = ImageDraw.Draw(mask)
    center = size * scale / 2
    outer = radius * scale
    draw.ellipse((center - outer, center - outer, center + outer, center + outer), fill=255)
    if hole > 0:
        inner = hole * scale
        draw.ellipse((center - inner, center - inner, center + inner, center + inner), fill=0)
    return mask.resize((size, size), Image.Resampling.LANCZOS)


def _pixel_disc_mask(size: int, intensity: int) -> Image.Image:
    """Build a centered, mirrored pixel circle and upscale it without filtering."""
    strength = max(0.0, min(1.0, intensity / 100.0))
    grid = max(11, round(63 - strength * 52))
    if grid % 2 == 0:
        grid += 1
    mask = Image.new("L", (grid, grid), 0)
    draw = ImageDraw.Draw(mask)
    center = (grid - 1) / 2
    radius = (grid - 1) / 2 - 0.3
    hole = max(0.55, radius * 0.17)
    for y in range(grid):
        vertical = y - center
        if abs(vertical) > radius:
            continue
        half = math.sqrt(max(0.0, radius * radius - vertical * vertical))
        left, right = math.ceil(center - half), math.floor(center + half)
        # Drop one-cell compass points; they are what made the earlier mask
        # look spiky instead of like a deliberately stepped circle.
        if right - left + 1 >= 3:
            draw.line((left, y, right, y), fill=255)
    for y in range(grid):
        for x in range(grid):
            if math.hypot(x - center, y - center) <= hole:
                draw.point((x, y), fill=0)
    return mask.resize((size, size), Image.Resampling.NEAREST)


class ArtworkRenderer:
    """Caches a finished still image, then rotates that complete bitmap."""

    def __init__(self) -> None:
        self._sources: OrderedDict[str, Image.Image] = OrderedDict()
        self._stills: OrderedDict[tuple, Image.Image] = OrderedDict()
        self._frames: OrderedDict[tuple, Image.Image] = OrderedDict()

    def _decode(self, data: bytes) -> tuple[str, Image.Image]:
        key = sha256(data).hexdigest()
        if key not in self._sources:
            with Image.open(BytesIO(data)) as opened:
                self._bounded(self._sources, key, opened.convert("RGBA"), 4)
        self._sources.move_to_end(key)
        return key, self._sources[key]

    @staticmethod
    def _bounded(cache: OrderedDict, key: tuple, value: Image.Image, limit: int) -> Image.Image:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)
        return value

    def still(self, data: bytes, size: int, style: str, pixel_grid: int,
              radius_intensity: int) -> tuple[tuple, Image.Image]:
        source_key, source = self._decode(data)
        size = max(1, min(512, int(size)))
        pixel_grid = max(4, min(64, int(pixel_grid)))
        radius_intensity = max(0, min(100, int(radius_intensity)))
        key = (source_key, size, style, pixel_grid, radius_intensity)
        cached = self._stills.get(key)
        if cached is not None:
            self._stills.move_to_end(key)
            return key, cached

        pixelated = style.startswith("pixel_")
        disc = "disc" in style
        if pixelated:
            texture = ImageOps.fit(source, (pixel_grid, pixel_grid), method=Image.Resampling.LANCZOS)
            texture = texture.resize((size, size), Image.Resampling.NEAREST)
        else:
            texture = ImageOps.fit(source, (size, size), method=Image.Resampling.LANCZOS)
        if not disc:
            return key, self._bounded(self._stills, key, texture, 24)

        # The album texture fills the whole disc with only a transparent hole
        # punched through its center. Spinning transforms this finished bitmap.
        radius = size / 2 - 1
        hole = max(2.0, size * 0.085)
        mask = (_pixel_disc_mask(size, radius_intensity)
                if pixelated and radius_intensity > 0
                else _smooth_disc_mask(size, radius, hole))
        result = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        result.paste(texture, (0, 0), mask)
        return key, self._bounded(self._stills, key, result, 24)

    def render(self, data: bytes, size: int, style: str, pixel_grid: int,
               radius_intensity: int, angle: float) -> Image.Image:
        still_key, still = self.still(data, size, style, pixel_grid, radius_intensity)
        if "spinning" not in style:
            return still
        pixelated = style.startswith("pixel_")
        # One-degree cached frames keep the disc smooth while ensuring that
        # each angle is rendered and written only once per finished still.
        step = 1.0
        frame_angle = (round(angle / step) * step) % 360.0
        key = (*still_key, frame_angle)
        cached = self._frames.get(key)
        if cached is not None:
            self._frames.move_to_end(key)
            return cached
        # Rotate the already-rendered still. No mask, texture pixelation, rim,
        # or hole is recalculated for animation frames.
        rotated = still.rotate(-frame_angle,
                               resample=Image.Resampling.NEAREST if pixelated else Image.Resampling.BICUBIC,
                               expand=False)
        return self._bounded(self._frames, key, rotated, 360)



def spectrum_png(values: Sequence[float], peaks: Sequence[float] | None, *, width: int,
                 height: int, visual_height: int, gap: int, style: str,
                 block_height: int, bottom_color: str, top_color: str,
                 palette: Sequence[tuple[int, int, int]] | None = None) -> bytes:
    """Rasterize the complete visualizer inside the plugin with Pillow."""
    width, height = max(1, int(width)), max(1, int(height))
    visual_height = max(1, min(int(visual_height), height))
    count = max(1, len(values))
    pitch = width / count
    actual_gap = min(max(0.0, float(gap)), pitch * 0.7)
    bar_width = max(1.0, pitch - actual_gap)
    bottom = _argb(bottom_color, (29, 185, 84, 255))
    top = _argb(top_color, (159, 255, 196, 255))
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    origin_y = height - visual_height

    def color_at(y: float) -> tuple[int, int, int, int]:
        ratio = 1.0 - max(0.0, min(1.0, (y - origin_y) / max(1, visual_height)))
        if palette:
            position = index / max(1, count-1) * (len(palette)-1)
            first = min(len(palette)-1, int(position))
            second = min(len(palette)-1, first+1)
            blend = position-first
            return tuple(round((palette[first][channel]*(1-blend) + palette[second][channel]*blend)
                               * (.7+.3*ratio)) for channel in range(3)) + (255,)
        return tuple(round(bottom[index] + (top[index] - bottom[index]) * ratio)
                     for index in range(4))

    for index, raw in enumerate(values):
        level = max(0.0, min(1.0, float(raw)))
        left = round(index * pitch + actual_gap / 2)
        right = max(left, round((index + 1) * pitch - actual_gap / 2) - 1)
        baseline_y = (height - 1 if style != "mirror"
                      else round(height - visual_height / 2))
        draw.line((left, baseline_y, right, baseline_y), fill=color_at(baseline_y))
        if style == "mirror":
            half = visual_height / 2
            extent = level * half
            top_y, bottom_y = height - half - extent, height - half + extent
        else:
            bottom_y = height
            top_y = height - level * visual_height
        if style == "blocks":
            block = max(1, int(block_height))
            y = height - block
            while y + block >= top_y:
                draw.rectangle((left, round(y), right, min(height - 1, round(y + block - 1))),
                               fill=color_at(y))
                y -= block + 1
        else:
            start = max(origin_y, int(top_y))
            stop = min(height, int(math.ceil(bottom_y)))
            for y in range(start, stop):
                draw.line((left, y, right, y), fill=color_at(y))
        if style != "mirror" and peaks is not None and index < len(peaks):
            peak = max(0.0, min(1.0, float(peaks[index])))
            peak_y = max(round(origin_y), min(height - 1,
                                              round(height - peak * visual_height)))
            draw.rectangle((left, peak_y, right, min(height - 1, peak_y + 1)),
                           fill=color_at(origin_y) if palette else top)
    return _png(canvas)


def spectrum_primitives(values: Sequence[float], peaks: Sequence[float] | None, *, width: int,
                        height: int, visual_height: int, gap: int, style: str,
                        block_height: int, bottom_color: str, top_color: str,
                        palette: Sequence[tuple[int, int, int]] | None = None,
                        x_offset: float = 0.0) -> list[dict]:
    """Build native canvas rectangles for the live spectrum.

    The plugin still owns the audio visualization math and gradient sampling,
    but GreenSplit receives simple bars instead of a new PNG every frame.
    """
    width, height = max(1, int(width)), max(1, int(height))
    visual_height = max(1, min(int(visual_height), height))
    count = max(1, len(values))
    pitch = width / count
    actual_gap = min(max(0.0, float(gap)), pitch * 0.7)
    bottom = _argb(bottom_color, (29, 185, 84, 255))
    top = _argb(top_color, (159, 255, 196, 255))
    origin_y = height - visual_height
    primitives: list[dict] = []
    palette_columns = []
    if palette:
        for index in range(count):
            position = index / max(1, count - 1) * (len(palette) - 1)
            first = min(len(palette) - 1, int(position))
            second = min(len(palette) - 1, first + 1)
            blend = position - first
            palette_columns.append(tuple(palette[first][channel] * (1 - blend) +
                                         palette[second][channel] * blend for channel in range(3)))

    def color_at(index: int, y: float) -> str:
        vertical = 1.0 - max(0.0, min(1.0, (y - origin_y) / max(1, visual_height)))
        if palette:
            rgb = tuple(round(channel * (.7 + .3 * vertical)) for channel in palette_columns[index])
            return "#ff%02x%02x%02x" % rgb
        rgba = tuple(round(bottom[channel] + (top[channel] - bottom[channel]) * vertical)
                     for channel in range(4))
        return "#%02x%02x%02x%02x" % (rgba[3], rgba[0], rgba[1], rgba[2])

    for index, raw in enumerate(values):
        level = max(0.0, min(1.0, float(raw)))
        left = round(index * pitch + actual_gap / 2 + x_offset)
        right = max(left + 1, round((index + 1) * pitch - actual_gap / 2 + x_offset))
        # Keep every frequency slot visible at zero signal. Without this
        # baseline, silent high-frequency bins disappear and the spectrum
        # appears to stop short of the component's right edge.
        baseline_y = (height - 1 if style != "mirror"
                      else round(height - visual_height / 2))
        column_start = len(primitives)
        baseline_covered = style == "blocks"
        if style == "mirror":
            half = visual_height / 2
            extent = level * half
            top_y, bottom_y = height - half - extent, height - half + extent
        else:
            top_y, bottom_y = height - level * visual_height, height
        if style == "blocks":
            block = max(1, int(block_height))
            y = height - block
            while y + block >= top_y:
                y1, y2 = max(0, y), min(height, y + block)
                if y2 > y1:
                    primitives.append({"x": left, "y": y1, "width": right - left,
                                       "height": y2 - y1,
                                       "fill": color_at(index, (y1 + y2) / 2)})
                y -= block + 1
        else:
            start = max(origin_y, int(top_y))
            stop = min(height, int(math.ceil(bottom_y)))
            baseline_covered = start <= baseline_y and stop >= baseline_y + 1
            if stop > start:
                # A few vertical bands retain a visible gradient without
                # creating one primitive for every raster row.
                bands = min(4, stop - start)
                for band in range(bands):
                    y1 = start + (stop - start) * band / bands
                    y2 = start + (stop - start) * (band + 1) / bands
                    primitives.append({"x": left, "y": y1, "width": right - left,
                                       "height": max(0.5, y2 - y1),
                                       "fill": color_at(index, (y1 + y2) / 2)})
        # Active bars already cover this row. Retain it only for silent or
        # very short mirrored bars, rather than repainting it under every bar.
        if not baseline_covered or (not palette and (bottom[3] != 255 or top[3] != 255)):
            primitives.insert(column_start, {"x": left, "y": baseline_y, "width": right - left,
                                             "height": 1, "fill": color_at(index, baseline_y)})
        if style != "mirror" and peaks is not None and index < len(peaks):
            peak = max(0.0, min(1.0, float(peaks[index])))
            peak_y = max(round(origin_y), min(height - 1,
                                              round(height - peak * visual_height)))
            primitives.append({"x": left, "y": peak_y, "width": right - left,
                               "height": min(2, height - peak_y),
                               "fill": color_at(index, origin_y) if palette
                                       else "#%02x%02x%02x%02x" % (top[3], top[0], top[1], top[2])})
    return primitives
