from __future__ import annotations

import asyncio
import math
import sys
import time
from pathlib import Path

_vendor = Path(__file__).with_name("vendor")
if _vendor.is_dir() and sys.platform == "win32" and sys.version_info[:2] == (3, 13):
    sys.path.insert(0, str(_vendor))
_linux_vendor = Path(__file__).with_name("vendor-linux-cp312")
if (_linux_vendor.is_dir() and sys.platform.startswith("linux") and
        sys.version_info[:2] == (3, 12)):
    sys.path.insert(0, str(_linux_vendor))

import greensplit as gs
from media_session import MediaSessionError, create_provider
from audio_spectrum import SpectrumCapture, SystemSpectrum, SpectrumMotion
from media_renderer import (ArtworkFiles, ArtworkRenderer, BackgroundRenderer,
                            with_opacity, spectrum_primitives, transform_artwork, swipe_artwork,
                            ImageFade, AlbumPalette, PaletteFade, crossfade_images)
from transitions import (Change, artwork_sample, text_sample, scramble, pop_scale,
                         swipe_offsets, ease, crossfade_progress)

plugin = gs.Plugin(background=True)
media = create_provider()
instances = set()
current = None
cover = None
cover_key = ""
status = "Waiting for system media playback"
IDLE_STATUS = "Nothing playing in system media"
poll_task = None
spectrum_task = None
spectrum_capture = None
spectrum_values = [0.0] * 64
spectrum_error = ""
animation_task = None
pause_control_lock = asyncio.Lock()
music_paused_for_split = False
paused_session_id = None
playback_control_error_shown = False
last_pause_command = 0.0
artwork_renderer = ArtworkRenderer()
artwork_files = ArtworkFiles(limit=384)
background_renderer = BackgroundRenderer()
album_palette = AlbumPalette()


def _fractional_canvas(primitives, fraction):
    """Position an artwork origin along the actual host width using spacers."""
    index = min(4095, max(0, round(fraction * 4096)))
    element = gs.ui.canvas(primitives)
    for bit in range(12):
        if index & (1 << bit):
            element = gs.ui.row(gs.ui.spacer(), element, spacing=0)
        else:
            element = gs.ui.row(element, gs.ui.spacer(), spacing=0)
    return element


def _anchored_canvas(primitives, horizontal="left"):
    """Anchor to the host area using stock rows/spacers, without its pixel width.

    A rightmost/leftmost leaf approaches an edge within 1/4096 of the area.
    Canvas coordinates may extend left of this leaf; the original host supports
    that. The center origin is the left edge of the right half, exactly.
    """
    element = gs.ui.canvas(primitives)
    if horizontal == "center":
        return gs.ui.row(gs.ui.spacer(), element, spacing=0)
    if horizontal == "right":
        for _ in range(12):
            element = gs.ui.row(gs.ui.spacer(), element, spacing=0)
    return element


def _background_view(png, height, cache=None):
    # Canvas primitives can paint into the original host's content inset. The
    # host clips at the component boundary. Rows anchor the edge colors to its
    # actual width, even when snapshot pixels differ from canonical units.
    colors, sides = background_renderer.edges(png)
    # Touch all three files even on a view-cache hit so spinning frames cannot
    # evict a background that is still displayed. Paths use the stock SDK's
    # native image cache and avoid transmitting the PNG with every EQ update.
    paths = (artwork_files.image_path(sides[0], immutable=True),
             artwork_files.image_path(sides[1], immutable=True),
             artwork_files.png_path(png))
    key = (paths, height)
    if cache is not None and cache[0] == key:
        return cache[1]
    bands = []
    for top, bottom in colors:
        bands.append(gs.ui.canvas([
            gs.ui.rectangle(x=-6, y=-2, width=512, height=2.1,
                            fill="#ff" + bytes(top).hex()),
            gs.ui.rectangle(x=-6, y=height-.1, width=512, height=2.1,
                            fill="#ff" + bytes(bottom).hex())]))
    view = gs.ui.stack(
        gs.ui.row(*bands, spacing=0),
        _anchored_canvas([gs.ui.canvas_image(paths[0],
            x=-6, y=0, width=6.1, height=height)]),
        _anchored_canvas([gs.ui.canvas_image(paths[1],
            x=-.2, y=0, width=6.3, height=height)], "right"),
        gs.ui.image(paths[2], fit="stretch"))
    if cache is not None:
        cache[:] = [key, view]
    return view


def _spectrum_view(primitives):
    """Lay spectrum segments across the host's live width.

    Use N-1 equal host row cells for N bar origins, including both endpoints.
    Interpolate the inset offset across every bar so moving the endpoints does
    not create extra gaps beside them. All bars use the same unrounded width.
    """
    grouped = {}
    for primitive in primitives:
        key = (primitive["x"], primitive["width"])
        grouped.setdefault(key, []).append(primitive)
    columns = list(grouped.values())
    if not columns:
        return gs.ui.canvas([])
    elements = []
    last = len(columns) - 1
    width = sum(column[0]["width"] for column in columns) / len(columns)
    for index, column in enumerate(columns):
        fraction = index / max(1, last)
        local = []
        for primitive in column:
            item = dict(primitive)
            item["x"] = -6 + fraction * (12 - width)
            item["width"] = width
            local.append(gs.ui.rectangle(**item))
        elements.append(_anchored_canvas(local, "right") if index == last
                        else gs.ui.canvas(local))
    if last == 0:
        return elements[0]
    return gs.ui.row(*elements[:-2], gs.ui.stack(*elements[-2:]), spacing=0)


def _display_lines(opts, track):
    lines = []
    if opts.show_label:
        label = opts.paused_text if track and not track[2] else opts.label_text
        if label:
            lines.append((label, opts.label_alignment, False))
    if track:
        if opts.show_song:
            lines.append((track[0], opts.song_alignment, True))
        if opts.show_artist:
            lines.append((track[1], opts.artist_alignment, True))
    elif opts.show_label or opts.show_song or opts.show_artist:
        lines.append((globals().get("status", "Waiting for system media playback"),
                      opts.song_alignment, False))
    return lines


def _inset_rect(rect, left, right, top, bottom):
    x, y, width, height = rect
    left = min(max(0, left), width)
    top = min(max(0, top), height)
    return (x + left, y + top,
            max(0, width - left - max(0, right)),
            max(0, height - top - max(0, bottom)))


def _layout_regions(opts, width, height, artwork_visible, line_count):
    """Reserve the artwork's padded box, then inset the remaining text area.

    Coordinates are canonical GreenSplit drawing units, never bitmap stretch
    ratios. Text padding is local to its area and therefore always additive.
    """
    text_area = (0, 0, width, height)
    art_rect = None
    if artwork_visible:
        al, ar = opts.artwork_left_padding, opts.artwork_right_padding
        at, ab = opts.artwork_top_padding, opts.artwork_bottom_padding
        _, _, aw, ah = _inset_rect(text_area, al, ar, at, ab)
        if line_count and opts.artwork_position in ("top", "bottom"):
            text_height = (line_count * opts.line_height +
                           max(0, line_count - 1) * opts.line_gap +
                           opts.text_top_padding + opts.text_bottom_padding)
            ah = min(ah, max(0, height - at - ab - opts.artwork_gap - text_height))
        size = max(0, min(opts.artwork_size, aw, ah))
        if size > 0:
            position = opts.artwork_position
            x = al if position == "left" else width - ar - size if position == "right" else al + (aw - size) / 2
            vertical = position if position in ("top", "bottom") else opts.vertical_alignment
            y = at if vertical == "top" else height - ab - size if vertical == "bottom" else at + (height - at - ab - size) / 2
            art_rect = (x, y, size, size)
            gap = opts.artwork_gap
            if position == "left":
                edge = min(width, x + size + ar + gap)
                text_area = (edge, 0, width - edge, height)
            elif position == "right":
                text_area = (0, 0, max(0, x - al - gap), height)
            elif position == "top":
                edge = min(height, y + size + ab + gap)
                text_area = (0, edge, width, height - edge)
            else:
                text_area = (0, 0, width, max(0, y - at - gap))
    return art_rect, _inset_rect(
        text_area, opts.text_left_padding, opts.text_right_padding,
        opts.text_top_padding, opts.text_bottom_padding)


def _character_units(character):
    if character.isspace():
        return 0.55
    if character in "ilI.,'`!:;|":
        return 0.55
    if character in "MW@#%&":
        return 1.35
    return 1.0


def _text_width(value, line_height):
    """Estimate host text width while retaining GreenSplit's native font renderer."""
    unit_width = max(4.0, float(line_height) * 0.37)
    return sum(_character_units(character) for character in str(value)) * unit_width


def _trimmed_text(value, available_width, line_height):
    """Return a native-text string that stays inside the plugin's text region."""
    value = str(value)
    if _text_width(value, line_height) <= available_width:
        return value, _text_width(value, line_height), False
    suffix = "…"
    kept = []
    for character in value:
        candidate = "".join(kept) + character + suffix
        if _text_width(candidate, line_height) > available_width:
            break
        kept.append(character)
    result = "".join(kept) + suffix
    return result, min(available_width, _text_width(result, line_height)), True


def _marquee_text(value, available_width, line_height, distance, gap, pause_distance=0,
                  space_hold=1.0, step_chars=1):
    """Build a clipped, looping character window at a fixed native-text origin."""
    value = str(value)
    if _text_width(value, line_height) <= available_width:
        return value, _text_width(value, line_height), False
    cycle = value + " " * max(1, int(gap))
    unit = max(4.0, line_height * .37)
    widths = [unit * (space_hold if character.isspace() else 1.0) for character in cycle]
    cycle_width = max(1.0, sum(widths))
    phase = float(distance) % (cycle_width + max(0, pause_distance))
    remaining = max(0, phase - max(0, pause_distance))
    start = 0
    while start < len(cycle) and remaining >= widths[start]:
        remaining -= widths[start]
        start += 1
    start -= start % max(1, step_chars)
    repeated = cycle[start:] + cycle + cycle
    shown = []
    used = 0.0
    for character in repeated:
        character_width = _text_width(character, line_height)
        if shown and used + character_width > available_width:
            break
        shown.append(character)
        used += character_width
    return "".join(shown), min(used, available_width), True


def _clip_moving_text(value, x, left, right, line_height):
    """Keep a moving native character window inside the text region."""
    kept = []
    start = None
    for character in value:
        width = _text_width(character, line_height)
        if x >= left and x + width <= right:
            if start is None:
                start = x
            kept.append(character)
        x += width
    return "".join(kept), left if start is None else start


def refresh():
    for instance in tuple(instances):
        instance.refresh()


def clear_display(message):
    global current, cover, cover_key, status
    current, cover, cover_key, status = None, None, "", message
    refresh()


def _pause_split_names():
    """Read the portable one-column split table from plugin settings."""
    rows = str(getattr(plugin.options, "pause_splits", "")).splitlines()
    return {row.strip().casefold() for row in rows
            if row.strip() and not row.lstrip().startswith("#")}


def _split_wants_silence(snapshot=None):
    if not getattr(plugin.options, "pause_on_splits", False):
        return False
    snapshot = snapshot or plugin.snapshot
    timer = snapshot.timer
    segment = timer.current_segment
    return bool(segment and timer.phase in (gs.TimerPhase.RUNNING, gs.TimerPhase.PAUSED)
                and segment.name.strip().casefold() in _pause_split_names())


async def _playback_matches(playing):
    """Confirm a control response against the active operating-system session."""
    observed = False
    for delay in (.15, .35):
        await asyncio.sleep(delay)
        try:
            state = await media.current(False)
        except (MediaSessionError, OSError, ValueError):
            continue
        observed = True
        active = bool(state and state.get("playing"))
        if active == playing:
            return True
    return False if observed else None


async def _set_music_playing(playing, session_id=None):
    """Return True on success, None for an uncertain pause, or False on failure."""
    global playback_control_error_shown
    try:
        changed = await media.set_playing(playing, session_id)
    except (MediaSessionError, OSError, ValueError) as error:
        confirmation = await _playback_matches(playing)
        if confirmation is True:
            playback_control_error_shown = False
            return True
        # A pause may have reached the player even when its response was lost. We
        # retain ownership so leaving the split still sends the matching resume.
        if not playing and confirmation is None:
            plugin.log.warning("Media pause response was uncertain; retaining resume ownership")
            playback_control_error_shown = False
            return None
        if not playback_control_error_shown:
            plugin.toast(f"Could not {'resume' if playing else 'pause'} system media: {error}",
                         tone="negative", duration=5)
            playback_control_error_shown = True
        return False
    if changed:
        playback_control_error_shown = False
    return changed


async def _resume_split_music():
    global music_paused_for_split, paused_session_id
    async with pause_control_lock:
        if music_paused_for_split and await _set_music_playing(True, paused_session_id):
            music_paused_for_split = False
            paused_session_id = None
            if current is not None:
                current["playing"] = True
            refresh()


async def reconcile_split_music(snapshot=None, observed_playing=None):
    """Apply a split rule without taking ownership of an existing manual pause."""
    global music_paused_for_split, paused_session_id, last_pause_command
    async with pause_control_lock:
        if not _split_wants_silence(snapshot):
            if music_paused_for_split and await _set_music_playing(True, paused_session_id):
                music_paused_for_split = False
                paused_session_id = None
                if current is not None:
                    current["playing"] = True
                refresh()
            return

        if observed_playing is None:
            try:
                state = await media.current(False)
            except (MediaSessionError, OSError, ValueError):
                return
            observed_playing = bool(state and state.get("playing"))
        if observed_playing:
            # A poll started just before our pause can arrive with stale
            # `is_playing=True`. Do not turn that into a duplicate command.
            if music_paused_for_split and time.monotonic() - last_pause_command < 2.0:
                return
            result = await _set_music_playing(False)
            if result is not False:
                music_paused_for_split = True
                paused_session_id = media.session_id
                last_pause_command = time.monotonic()
                if current is not None:
                    current["playing"] = False
                refresh()


def ensure_poll_task():
    global poll_task
    if poll_task is None or poll_task.done():
        poll_task = asyncio.create_task(poll())


async def pause_rules_changed(value):
    del value
    if plugin.options.pause_on_splits:
        ensure_poll_task()
    await reconcile_split_music()


@plugin.settings
def settings(page: gs.SettingsPage):
    page.note("Reads the active local media session directly: Windows media controls on Windows and MPRIS on Linux. No account, API key, or browser sign-in is used.")
    if sys.platform == "darwin":
        page.note("macOS is not supported because Apple provides no public API for reading another app's Now Playing session.")
    page.integer("poll_seconds", "Refresh interval (seconds)", default=3, min=3, max=5)
    with page.section("Split music pause"):
        page.checkbox("pause_on_splits", "Pause music on selected splits", default=False,
                      on_change=pause_rules_changed,
                      description="The same media session resumes when the timer leaves the selected split. Music already paused before the split is left paused.")
        with page.when("pause_on_splits"):
            page.multiline_text("pause_splits", "Pause split table (one split per row)",
                                default="", on_change=pause_rules_changed,
                                description="Enter exact split names. Blank rows and rows beginning with # are ignored; matching is not case-sensitive.")
    page.note("The release ZIP includes the Windows media bindings, Linux MPRIS client, image renderer, and audio-spectrum dependencies used by the plugin.")


async def poll():
    global current, cover, cover_key, status
    while True:
        delay = max(3, min(60, plugin.options.poll_seconds))
        try:
            if instances or plugin.options.pause_on_splits:
                needs_artwork = any(
                    i.options.show_artwork or i.options.show_background or
                    (i.options.show_spectrum and i.options.spectrum_album_colors)
                    for i in instances)
                current = await media.current(needs_artwork)
                status = IDLE_STATUS if current is None else ""
                await reconcile_split_music(
                    observed_playing=bool(current and current.get("playing")))
                wanted_key = current.get("artwork_key", "") if current and needs_artwork else ""
                downloaded = current.get("artwork") if current and needs_artwork else None
                if wanted_key != cover_key:
                    cover, cover_key = downloaded, wanted_key
                elif cover is None and downloaded:
                    cover = downloaded
                refresh()
        except MediaSessionError as error:
            clear_display(str(error))
        except (OSError, ValueError, TypeError):
            clear_display("System media controls are temporarily unavailable — retrying…")
        await asyncio.sleep(delay)


async def spectrum_loop():
    """Manage capture lifetime; audio reads never wait for this event loop."""
    global spectrum_capture
    try:
        while True:
            active = any(instance.options.show_spectrum for instance in instances)
            if active and spectrum_capture is None:
                spectrum_capture = SpectrumCapture(reader_factory=SystemSpectrum)
                spectrum_capture.start()
            elif not active and spectrum_capture is not None:
                spectrum_capture.stop()
                # Finish the pending read on its owning thread before another
                # recorder can open, even if the option is toggled on again.
                while spectrum_capture.is_alive:
                    await asyncio.sleep(0.02)
                spectrum_capture = None
            await asyncio.sleep(0.1)
    finally:
        capture, spectrum_capture = spectrum_capture, None
        if capture is not None:
            capture.stop()
            deadline = time.monotonic() + 0.5
            while capture.is_alive and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            # A disconnected device may still be inside a blocking read. Its
            # daemon thread closes the recorder when that read returns.


async def animation_loop():
    """Sample current audio and advance all visual motion on one clock."""
    global spectrum_values, spectrum_error
    previous = time.monotonic()
    while True:
        await asyncio.sleep(1 / 60)
        now = time.monotonic()
        elapsed, previous = min(0.25, now - previous), now
        if spectrum_capture is not None:
            _, levels, spectrum_error = spectrum_capture.snapshot()
            spectrum_values = list(levels)
        else:
            spectrum_values, spectrum_error = [0.0] * 64, ""
        for instance in tuple(instances):
            opts = instance.options
            spectrum_moving = False
            if opts.show_spectrum:
                motion = instance.spectrum_motion
                motion.update(spectrum_values, opts.spectrum_segments,
                              opts.spectrum_sensitivity, opts.spectrum_smoothing, elapsed)
                # No repaint for silence or subpixel changes. Smoothing keeps
                # advancing at display cadence even between capture results.
                height = max(1, opts.spectrum_height)
                visual_state = (spectrum_error,
                    tuple(round(value * height) for value in motion.levels),
                    tuple(round(value * height) for value in motion.peaks)
                    if opts.spectrum_peaks and opts.spectrum_style != "mirror" else ())
                spectrum_moving = visual_state != getattr(instance, "spectrum_visual_state", None)
                instance.spectrum_visual_state = visual_state
            spinning = "spinning" in opts.artwork_style
            # A new cover downloads asynchronously while layout keeps drawing
            # the previous one. Its rotation must not depend on that download.
            retained_cover = getattr(instance, "latest_cover", None)
            artwork_moving = bool(spinning and opts.show_artwork and
                                  (retained_cover or cover) and current and current["playing"])
            text_moving = bool(opts.scroll_overflow and current and
                               getattr(instance, "scroll_active", False))
            if artwork_moving:
                instance.rotation_angle = (instance.rotation_angle + opts.rotation_rpm * 6.0 * elapsed) % 360.0
            if text_moving and not getattr(instance, "text_transition_active", False):
                instance.scroll_distance += opts.scroll_speed * elapsed
            transitions_moving = getattr(instance, "transition_active", False)
            if spectrum_moving or artwork_moving or text_moving or transitions_moving:
                instance.refresh()


@plugin.component("Music Display Plugin", category="Media", height=160, id="now_playing")
class MusicDisplayPlugin(gs.Component):
    def invalidate(self):
        # refresh() uses this public SDK method. Keep at most one request in
        # flight; layout() will consume the newest state when the host responds.
        if getattr(self, "_refresh_pending", False) or self._runtime is None or not self.instance_id:
            return
        self._refresh_pending = True
        try:
            super().invalidate()
        except Exception:
            self._refresh_pending = False
            raise

    def settings(self, page: gs.SettingsPage):
        alignments = {"Left": "left", "Center": "center", "Right": "right"}
        with page.section("Layout"):
            page.integer("preferredHeight", "Component height (px)", default=160, min=48, max=600,
                         description="Increase this when the spectrum or larger artwork needs more room.")
        with page.section("Display"):
            page.checkbox("show_label", "Show label", default=True)
            with page.when("show_label"):
                page.text("label_text", "Label text", default="Now Playing")
                page.text("paused_text", "Paused label text", default="Now Playing · Paused")
            page.checkbox("show_song", "Show song title", default=True)
            page.checkbox("show_artist", "Show artist", default=True)
            page.checkbox("scroll_overflow", "Scroll long song and artist text", default=True)
            with page.when("scroll_overflow"):
                page.integer("scroll_speed", "Scroll speed (px/s)", default=30, min=5, max=200,
                             description="Classic scrolling advances through estimated character-width steps.")
                page.integer("scroll_gap", "Loop gap (characters)", default=5, min=1, max=30)
                page.integer("classic_step_chars", "Characters per step", default=1, min=1, max=4)
                page.integer("classic_space_hold", "Space duration (%)", default=100, min=25, max=300,
                             description="100 gives spaces the same time as letters. Lower values pass spaces faster.")
                page.number("scroll_pause", "Pause at start (seconds)", default=3.0, min=0.0, max=15.0,
                            description="Pause at the beginning of each title/artist loop.")
            page.checkbox("show_artwork", "Show album artwork", default=True)
            page.checkbox("hide_paused", "Hide while paused or nothing is playing", default=False)
        with page.section("Alignment"):
            with page.when("show_label"):
                page.select("label_alignment", "Label", alignments, default="left")
            with page.when("show_song"):
                page.select("song_alignment", "Song title", alignments, default="left")
            with page.when("show_artist"):
                page.select("artist_alignment", "Artist", alignments, default="left")
            with page.when("show_artwork"):
                page.select("artwork_position", "Album artwork", {
                    "Left": "left", "Right": "right", "Top": "top", "Bottom": "bottom",
                }, default="left")
            page.select("vertical_alignment", "Vertical placement", {
                "Top": "top", "Center": "center", "Bottom": "bottom",
            }, default="center")
        with page.section("Spacing"):
            page.note("Text padding is inside the space beside the artwork. Artwork padding surrounds the cover; Artwork gap separates the two areas. Equal top/bottom padding keeps centered content centered.")
            page.integer("text_left_padding", "Text left padding (px)", default=17, min=0, max=100)
            page.integer("text_right_padding", "Text right padding (px)", default=6, min=0, max=100)
            page.integer("text_top_padding", "Text top padding (px)", default=17, min=0, max=100)
            page.integer("text_bottom_padding", "Text bottom padding (px)", default=2, min=0, max=100)
            with page.when("show_artwork"):
                page.integer("artwork_left_padding", "Artwork left padding (px)", default=12, min=0, max=100)
                page.integer("artwork_right_padding", "Artwork right padding (px)", default=6, min=0, max=100)
                page.integer("artwork_top_padding", "Artwork top padding (px)", default=7, min=0, max=100)
                page.integer("artwork_bottom_padding", "Artwork bottom padding (px)", default=2, min=0, max=100)
                page.integer("artwork_gap", "Artwork gap (px)", default=8, min=0, max=100)
            page.integer("line_gap", "Vertical gap (px)", default=2, min=0, max=50)
            page.integer("line_height", "Line height (px)", default=24, min=8, max=100)
        with page.section("Album Artwork"):
            page.integer("artwork_size", "Size (px)", default=100, min=16, max=512)
            page.select("artwork_style", "Style", {
                "Square": "square", "Disc": "disc", "Spinning disc": "spinning_disc",
                "Pixelated square": "pixel_square", "Pixelated disc": "pixel_disc",
                "Pixelated spinning disc": "pixel_spinning_disc",
            }, default="spinning_disc")
            page.number("rotation_rpm", "Rotation speed (RPM)", default=6.0, min=1.0, max=60.0,
                        description="Applies to spinning disc styles. Rotation pauses with system media playback.")
            page.integer("pixel_grid", "Pixelation intensity", default=11, min=4, max=64,
                         description="Applies to pixelated styles. Lower values make larger pixels.")
            page.integer("pixel_radius", "Pixelated radius intensity", default=95, min=0, max=100,
                         description="Applies to pixelated disc styles. Higher values make the circular edge more stepped.")
        with page.section("Dynamic Background"):
            page.checkbox("show_background", "Show blurred album background", default=True,
                          description="Fill this component behind the artwork, text, and spectrum.")
            with page.when("show_background"):
                page.integer("background_blur", "Blur strength (px)", default=47, min=0, max=100)
                page.integer("background_brightness", "Brightness (%)", default=40, min=0, max=100)
                page.integer("background_fade_ms", "Fade duration (ms)", default=1200, min=0, max=6000,
                             description="Crossfade to new album artwork independently of the artwork transition. Zero changes immediately.")
        with page.section("Transitions"):
            page.select("text_transition", "Text transition", {
                "None": "none", "Fade": "fade", "Airport scramble": "scramble",
                "Swipe": "swipe",
            }, default="scramble")
            page.integer("text_transition_ms", "Text duration (ms)", default=800, min=100, max=4000)
            with page.when("text_transition", equals="swipe"):
                page.select("text_swipe_direction", "Text swipe direction", {"Left": "left", "Right": "right"}, default="left")
            with page.when("text_transition", equals="scramble"):
                page.integer("scramble_rate", "Scramble changes per second", default=18, min=2, max=60)
            with page.when("text_transition", equals="fade"):
                page.color("text_fade_color", "Text transition color", default="#fff5f5fa",
                           description="Used during the text Fade transition. The normal component text style returns afterward.")
            page.select("artwork_transition", "Artwork transition", {
                "None": "none", "Fade": "fade", "Eject left": "slide_left",
                "Eject right": "slide_right",
                "Pop": "pop", "Quick spin": "quick_spin", "Swipe": "swipe",
            }, default="quick_spin")
            page.integer("artwork_transition_ms", "Artwork duration (ms)", default=1000, min=100, max=4000)
            with page.when("artwork_transition", equals="pop"):
                page.integer("artwork_pop_amount", "Pop enlargement (%)", default=18, min=0, max=50)
            with page.when("artwork_transition", equals="quick_spin"):
                page.integer("quick_spin_turns", "Quick spin turns", default=1, min=1, max=5)
                page.select("quick_spin_direction", "Quick spin direction", {
                    "Clockwise": "clockwise", "Counterclockwise": "counterclockwise"}, default="counterclockwise")
            with page.when("artwork_transition", equals="swipe"):
                page.select("artwork_swipe_direction", "Artwork swipe direction", {"Left": "left", "Right": "right"}, default="left")
        with page.section("Spectrum"):
            page.checkbox("show_spectrum", "Show system audio spectrum", default=True,
                          description="Captures the default speaker's loopback audio with the optional SoundCard library.")
            with page.when("show_spectrum"):
                page.integer("spectrum_segments", "Segments", default=29, min=8, max=64,
                             description="More segments show finer frequency detail.")
                page.integer("spectrum_height", "Height (px)", default=52, min=16, max=200)
                page.integer("spectrum_sensitivity", "Sensitivity", default=446, min=0, max=500)
                page.integer("spectrum_smoothing", "Smoothing", default=0, min=0, max=95,
                             description="0 follows the audio directly. Higher values make the bars move more gently.")
                page.integer("spectrum_gap", "Segment gap (px)", default=0, min=0, max=12)
                page.select("spectrum_style", "Style", {
                    "Bars": "bars", "Pixel blocks": "blocks", "Mirrored": "mirror",
                }, default="bars")
                # Mirrored spectra have no separate peak line: showing peaks
                # there makes the two halves read as an uneven outline. Keep
                # the legacy setting for saved layouts, but expose the toggle
                # only for the ordinary bar style.
                with page.when("spectrum_style", equals="bars"):
                    page.checkbox("spectrum_peaks", "Show peaks", default=True)
                with page.when("spectrum_style", equals="blocks"):
                    page.integer("spectrum_block_size", "Block height (px)", default=2, min=2, max=12)
                page.integer("spectrum_spacing", "Spacing above spectrum (px)", default=8, min=0, max=50)
                page.checkbox("spectrum_album_colors", "Use album artwork colors", default=True,
                              description="Sample up to five cover colors and blend them across the spectrum. Uses manual colors when artwork is unavailable.")
                with page.when("spectrum_album_colors"):
                    page.integer("spectrum_color_fade_ms", "Album color fade (ms)", default=1000, min=0, max=6000,
                                 description="Blend the EQ gradient into the next album's sampled colors.")
                with page.when("spectrum_album_colors", equals=False):
                    page.color("spectrum_color", "Bar color", default="#ff1db954")
                    page.color("spectrum_top_color", "Top color", default="#ff9fffc4")
    def on_created(self):
        global poll_task, spectrum_task, animation_task
        instances.add(self)
        self.spectrum_motion = SpectrumMotion()
        self.spectrum_visual_state = None
        self._refresh_pending = False
        self.rotation_angle = 0.0
        self.scroll_distance = 0.0
        self.scroll_key = None
        self.scroll_active = False
        self.text_change = Change()
        self.artwork_change = Change()
        self.background_fade = ImageFade()
        self.palette_fade = PaletteFade()
        self.latest_cover = None
        self.transition_active = False
        if poll_task is None or poll_task.done():
            poll_task = asyncio.create_task(poll())
        if spectrum_task is None or spectrum_task.done():
            spectrum_task = asyncio.create_task(spectrum_loop())
        if animation_task is None or animation_task.done():
            animation_task = asyncio.create_task(animation_loop())

    def on_destroyed(self):
        instances.discard(self)

    def on_settings_changed(self, old, new):
        fields = ("scroll_overflow", "scroll_gap", "scroll_pause",
                  "classic_space_hold", "classic_step_chars")
        if any(getattr(old, field) != getattr(new, field) for field in fields):
            self.scroll_distance = 0.0

    def layout(self, ui: gs.UI):
        self._refresh_pending = False
        opts = self.options
        self.transition_active = False
        self.text_transition_active = False
        self.scroll_active = False
        if not (opts.show_label or opts.show_song or opts.show_artist or opts.show_artwork or opts.show_spectrum or opts.show_background):
            ui.hide()
            return
        if current is None:
            if opts.hide_paused and globals().get("status", "") == IDLE_STATUS:
                ui.hide()
                return
        if current and opts.hide_paused and not current["playing"]:
            ui.hide()
            return

        now = time.monotonic()
        if not hasattr(self, "text_change"):
            self.text_change, self.artwork_change = Change(), Change()
        if not hasattr(self, "background_fade"):
            self.background_fade = ImageFade()
            self.latest_cover = None
        text_duration = opts.text_transition_ms / 1000
        art_duration = opts.artwork_transition_ms / 1000
        text_key = ((current["title"], current["artist"], current["playing"])
                    if current else None)
        self.text_change.update(text_key, now, text_duration)
        # Media metadata can arrive before its artwork. Keep the old
        # cover until the new bytes arrive, without restarting on each poll.
        if cover is not None or current is None:
            self.artwork_change.update(cover if current else None, now, art_duration)
            self.latest_cover = cover if current else None
        display_text, text_opacity = text_sample(self.text_change, opts.text_transition, now, text_duration)
        display_cover, art_opacity, art_travel = artwork_sample(
            self.artwork_change, opts.artwork_transition, now, art_duration)
        text_progress = self.text_change.progress(now, text_duration)
        art_progress = self.artwork_change.progress(now, art_duration)
        self.text_transition_active = opts.text_transition != "none" and text_progress < 1
        self.transition_active = bool(current and (
            (opts.text_transition != "none" and text_progress < 1 and
             (opts.show_label or opts.show_song or opts.show_artist)) or
            (opts.artwork_transition != "none" and
             self.artwork_change.progress(now, art_duration) < 1 and
             opts.show_artwork)))
        if text_progress >= 1:
            self.text_change.finish()
        if self.artwork_change.progress(now, art_duration) >= 1:
            self.artwork_change.finish()

        artwork_visible = bool(opts.show_artwork and display_cover and current)
        scroll_key = ((current.get("title", ""), current.get("artist", ""))
                      if current else None)
        if getattr(self, "scroll_key", None) != scroll_key:
            self.scroll_key = scroll_key
            self.scroll_distance = 0.0
        lines = _display_lines(opts, display_text)

        content_width = max(20, int(plugin.layout.snapshot.width) - 12)
        content_height = max(1, int(opts.preferredHeight) - 4)
        has_main = bool(lines or artwork_visible)
        spectrum_rows = 1
        if opts.show_spectrum and has_main:
            # The old equal split silently dropped the artist. Reserve all text
            # lines first, then give the spectrum a bottom slot using spacers.
            required_text = (len(lines) * opts.line_height + max(0, len(lines)-1) * opts.line_gap
                             + opts.text_top_padding + opts.text_bottom_padding)
            available = max(4, min(opts.spectrum_height,
                                  content_height - required_text - opts.spectrum_spacing))
            spectrum_rows = max(2, min(64, math.ceil(content_height / available)))
            spectrum_slot_height = content_height / spectrum_rows
            main_height = max(1, content_height - spectrum_slot_height - opts.spectrum_spacing)
        elif opts.show_spectrum:
            main_height, spectrum_slot_height = 0, content_height
        else:
            main_height, spectrum_slot_height = content_height, 0

        art_rect, text_rect = _layout_regions(
            opts, content_width, main_height, artwork_visible, len(lines))
        text = None
        self.scroll_active = False
        text_left, text_top, text_width, text_height = text_rect
        if lines and text_width > 0 and text_height > 0:
            text_right = text_left + text_width
            text_bottom = text_top + text_height
            line_height = max(1, int(opts.line_height))
            line_gap = max(0, int(opts.line_gap))
            group_height = len(lines) * line_height + max(0, len(lines) - 1) * line_gap
            if opts.vertical_alignment == "top":
                first_top = text_top
            elif opts.vertical_alignment == "bottom":
                first_top = text_bottom - group_height
            else:
                first_top = text_top + (text_bottom - text_top - group_height) / 2
            first_top = max(text_top, min(first_top, max(text_top, text_bottom - group_height)))
            available_width = max(1.0, float(text_right - text_left))
            text_nodes = []
            variants = [(lines, 0, 1.0)]
            if opts.text_transition == "swipe" and text_progress < 1:
                offsets = swipe_offsets(text_progress, opts.text_swipe_direction)
                variants = [(_display_lines(opts, track), offset, 1.0)
                            for track, offset in zip((self.text_change.old, self.text_change.new), offsets)]
            moving_lines = [(index, line, offset, weight) for group, offset, weight in variants
                            for index, line in enumerate(group)]
            for index, (value, alignment, scrollable), slide_offset, weight in moving_lines:
                if first_top + index * (line_height + line_gap) + line_height > text_bottom:
                    break
                if scrollable and opts.scroll_overflow:
                    shown, shown_width, overflow = _marquee_text(
                        value, available_width, line_height,
                        getattr(self, "scroll_distance", 0.0), opts.scroll_gap,
                        opts.scroll_pause * opts.scroll_speed,
                        opts.classic_space_hold/100, opts.classic_step_chars)
                else:
                    shown, shown_width, overflow = _trimmed_text(
                        value, available_width, line_height)
                self.scroll_active = self.scroll_active or (
                    bool(overflow) and bool(scrollable) and bool(opts.scroll_overflow))
                if overflow and scrollable and opts.scroll_overflow:
                    x = text_left
                    anchor = "left"
                elif alignment == "right":
                    x = text_right - content_width - shown_width
                    anchor = "right"
                elif alignment == "center":
                    x = text_left + (available_width - shown_width - content_width) / 2
                    anchor = "center"
                else:
                    x = text_left
                    anchor = "left"
                baseline = first_top + index * (line_height + line_gap) + line_height * 0.78
                if opts.text_transition == "swipe" and text_progress < 1:
                    origin = {"left": 0, "center": content_width / 2, "right": content_width}[anchor]
                    shown, moved_x = _clip_moving_text(
                        shown, x + origin + slide_offset * available_width,
                        text_left, text_right, line_height)
                    x = moved_x - origin
                if opts.text_transition == "scramble" and text_progress < 1:
                    shown = scramble(shown, text_progress, int((now - self.text_change.started) * opts.scramble_rate))
                color = None
                if opts.text_transition == "fade" and text_progress < 1:
                    rgba = opts.text_fade_color.lstrip("#")
                    if len(rgba) == 6:
                        rgba = "ff" + rgba
                    alpha = round(int(rgba[:2], 16) * text_opacity)
                    color = f"#{alpha:02x}" + rgba[2:]
                text_nodes.append(_anchored_canvas(
                    [gs.ui.canvas_text(x=x, y=baseline, text=shown, color=color)], anchor))
            text = gs.ui.stack(*text_nodes) if text_nodes else None

        art = None
        if art_rect is not None:
            x, y, size, _ = art_rect
            draw_size = size
            anchor = opts.artwork_position if opts.artwork_position in ("left", "right") else "center"
            if anchor == "right":
                x -= content_width
            elif anchor == "center":
                x -= content_width / 2
            bitmap = artwork_renderer.render(
                display_cover, int(size), opts.artwork_style, opts.pixel_grid, opts.pixel_radius,
                getattr(self, "rotation_angle", 0.0))
            if art_progress < 1:
                if opts.artwork_transition in ("swipe", "pop", "quick_spin"):
                    old_bitmap = artwork_renderer.render(
                        self.artwork_change.old, int(size), opts.artwork_style, opts.pixel_grid,
                        opts.pixel_radius, getattr(self, "rotation_angle", 0.0))
                    new_bitmap = artwork_renderer.render(
                        self.artwork_change.new, int(size), opts.artwork_style, opts.pixel_grid,
                        opts.pixel_radius, getattr(self, "rotation_angle", 0.0))
                    if opts.artwork_transition == "swipe":
                        bitmap = swipe_artwork(old_bitmap, new_bitmap,
                                               swipe_offsets(art_progress, opts.artwork_swipe_direction))
                    else:
                        bitmap = crossfade_images(old_bitmap, new_bitmap, crossfade_progress(art_progress))
                        spinning = opts.artwork_transition == "quick_spin"
                        scale = 1.0 if spinning else pop_scale(art_progress, opts.artwork_pop_amount/100)
                        sign = 1 if opts.quick_spin_direction == "clockwise" else -1
                        angle = sign * opts.quick_spin_turns * 360 * ease(art_progress) if spinning else 0
                        draw_size = math.ceil(size * (1.5 if spinning else 1+opts.artwork_pop_amount/100))
                        bitmap = transform_artwork(bitmap, scale, angle,
                            opts.artwork_style.startswith("pixel_"), canvas_size=draw_size)
                        x -= (draw_size-size)/2
                        y -= (draw_size-size)/2
            bitmap = with_opacity(bitmap, art_opacity)
            if art_travel > 0:
                origin = {"left": 0.0, "center": .5, "right": 1.0}[anchor]
                edge = 0.0 if opts.artwork_transition == "slide_left" else 1.0
                fraction = origin + (edge - origin) * art_travel
                offscreen = -size - 8 if edge == 0 else 8
                x += (offscreen - x) * art_travel
                art = _fractional_canvas([gs.ui.canvas_image(
                    artwork_files.image_path(bitmap, immutable=True), x=x, y=y, width=size, height=size)], fraction)
            else:
                art = _anchored_canvas([gs.ui.canvas_image(
                    artwork_files.image_path(bitmap, immutable=True), x=x, y=y, width=draw_size, height=draw_size)], anchor)
        if art and text:
            body = gs.ui.stack(art, text)
        else:
            body = art or text
        if body is None and not opts.show_spectrum and not (opts.show_background and self.latest_cover):
            ui.blank()
            return
        spectrum = None
        spectrum_palette = None
        if not hasattr(self, "palette_fade"):
            self.palette_fade = PaletteFade()
        if opts.show_spectrum and opts.spectrum_album_colors and self.latest_cover:
            spectrum_palette, palette_active = self.palette_fade.update(
                album_palette.colors(self.latest_cover), now,
                opts.spectrum_color_fade_ms / 1000)
            self.transition_active = self.transition_active or palette_active
        elif not opts.spectrum_album_colors:
            self.palette_fade.reset()
        if opts.show_spectrum:
            if spectrum_error:
                spectrum = gs.ui.column(gs.ui.spacer(),
                                        gs.ui.text(spectrum_error, alignment=opts.song_alignment))
            else:
                motion = getattr(self, "spectrum_motion", None)
                values = motion.levels if motion and len(motion.levels) == opts.spectrum_segments else [0.0] * opts.spectrum_segments
                peaks = motion.peaks if motion and len(motion.peaks) == len(values) else values
                if opts.spectrum_style == "mirror":
                    peaks = None
                # 1.3 saved its default as RGBA; GreenSplit colors use ARGB.
                bar_color = "#ff1db954" if opts.spectrum_color.lower() == "#1db954ff" else opts.spectrum_color
                layout_gap = min(max(0.0, float(opts.spectrum_gap)),
                                 content_width / max(1, len(values)) * 0.7)
                shown_peaks = peaks if opts.spectrum_peaks else None
                spectrum_key = (content_width, spectrum_slot_height, opts.spectrum_height,
                    layout_gap, opts.spectrum_style, opts.spectrum_block_size, bar_color,
                    opts.spectrum_top_color, tuple(spectrum_palette or ()), tuple(values),
                    tuple(shown_peaks) if shown_peaks is not None else None)
                cached = getattr(self, "spectrum_view_cache", None)
                if cached is not None and cached[0] == spectrum_key:
                    spectrum = cached[1]
                else:
                    primitives = spectrum_primitives(
                        values, shown_peaks, width=content_width, height=spectrum_slot_height,
                        visual_height=opts.spectrum_height, gap=layout_gap,
                        style=opts.spectrum_style, block_height=opts.spectrum_block_size,
                        bottom_color=bar_color, top_color=opts.spectrum_top_color,
                        palette=spectrum_palette)
                    spectrum = _spectrum_view(primitives)
                    self.spectrum_view_cache = (spectrum_key, spectrum)
        if spectrum is not None:
            body = spectrum if body is None else gs.ui.stack(
                body, gs.ui.column(*[gs.ui.spacer() for _ in range(spectrum_rows-1)], spectrum, spacing=0))
        foreground_body = body
        background = None
        if opts.show_background and self.latest_cover:
            target = background_renderer.render(self.latest_cover, content_width, content_height,
                                                opts.background_blur, opts.background_brightness)
            background_png, background_active = self.background_fade.render(target, now, opts.background_fade_ms / 1000)
            self.transition_active = self.transition_active or background_active
            if not hasattr(self, "background_view_cache"):
                self.background_view_cache = [None, None]
            background = _background_view(background_png, content_height, self.background_view_cache)
            body = gs.ui.stack(background, foreground_body) if foreground_body is not None else background
        else:
            self.background_fade = ImageFade()
        if body is None:
            ui.blank()
        else:
            ui.add(body)


@plugin.on_timer_started
@plugin.on_split
@plugin.on_split_skipped
@plugin.on_split_undone
@plugin.on_reset
@plugin.on_run_finished
@plugin.on_run_loaded
@plugin.on_run_changed
async def timer_segment_changed(event):
    await reconcile_split_music(event.snapshot)


@plugin.on_application_ready
async def application_ready(event):
    if plugin.options.pause_on_splits:
        ensure_poll_task()
        await reconcile_split_music(event.snapshot)


@plugin.on_application_shutdown
async def shutdown(event):
    await _resume_split_music()
    for task in (poll_task, spectrum_task, animation_task):
        if task is not None:
            task.cancel()
    await asyncio.gather(*(t for t in (poll_task, spectrum_task, animation_task)
                           if t is not None), return_exceptions=True)
    await media.close()
    artwork_files.close()
