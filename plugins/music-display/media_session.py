"""Local operating-system media sessions; no service account or web API required."""
from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from pathlib import Path
import sys
from urllib.parse import unquote, urlsplit
from urllib.request import Request, url2pathname, urlopen


MAX_ARTWORK_BYTES = 8 * 1024 * 1024


class MediaSessionError(Exception):
    pass


class _ArtworkCache:
    def __init__(self, limit=12):
        self.values = OrderedDict()
        self.limit = limit

    def get(self, key):
        value = self.values.get(key)
        if value is not None:
            self.values.move_to_end(key)
        return value

    def put(self, key, value):
        self.values[key] = value
        self.values.move_to_end(key)
        while len(self.values) > self.limit:
            self.values.popitem(last=False)
        return value


def _read_art_url(url):
    """Read bounded MPRIS artwork from a file, data URI, or HTTP(S) URL."""
    parsed = urlsplit(str(url))
    if parsed.scheme == "file":
        path = Path(url2pathname(unquote(parsed.path)))
        data = path.read_bytes()
    elif parsed.scheme in ("http", "https"):
        request = Request(url, headers={"User-Agent": "GreenSplit-Music-Display/2.0.2"})
        with urlopen(request, timeout=8) as response:
            data = response.read(MAX_ARTWORK_BYTES + 1)
    elif parsed.scheme == "data" and ";base64," in url:
        data = base64.b64decode(url.split(";base64,", 1)[1], validate=True)
    else:
        return None
    if not data or len(data) > MAX_ARTWORK_BYTES:
        return None
    return data


class WindowsMediaProvider:
    name = "Windows media controls"

    def __init__(self):
        self.manager = None
        self.session_id = None
        self._session = None
        self._art = _ArtworkCache()

    async def _manager(self):
        if self.manager is None:
            try:
                from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager
                self.manager = await GlobalSystemMediaTransportControlsSessionManager.request_async()
            except (ImportError, OSError, RuntimeError) as error:
                raise MediaSessionError(f"Windows media controls are unavailable: {error}") from None
        return self.manager

    @staticmethod
    async def _thumbnail(reference):
        if reference is None:
            return None
        from winrt.windows.storage.streams import DataReader
        stream = await reference.open_read_async()
        try:
            size = min(int(stream.size), MAX_ARTWORK_BYTES + 1)
            if size <= 0 or size > MAX_ARTWORK_BYTES:
                return None
            reader = DataReader(stream)
            try:
                loaded = int(await reader.load_async(size))
                if loaded <= 0 or loaded > MAX_ARTWORK_BYTES:
                    return None
                output = bytearray(loaded)
                reader.read_bytes(output)
                return bytes(output)
            finally:
                reader.close()
        finally:
            stream.close()

    async def current(self, include_artwork=True):
        try:
            manager = await self._manager()
            session = manager.get_current_session()
            if session is None:
                self._session = self.session_id = None
                return None
            properties = await session.try_get_media_properties_async()
            if properties is None:
                return None
            from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionPlaybackStatus
            playback = session.get_playback_info()
            timeline = session.get_timeline_properties()
            session_id = str(session.source_app_user_model_id)
            artwork_key = f"{session_id}|{properties.title}|{properties.artist}|{properties.album_title}"
            artwork = self._art.get(artwork_key) if include_artwork else None
            if include_artwork and artwork is None:
                artwork = await self._thumbnail(properties.thumbnail)
                if artwork:
                    self._art.put(artwork_key, artwork)
            self._session, self.session_id = session, session_id
            duration_ms = max(0, round(timeline.end_time.total_seconds() * 1000))
            progress_ms = max(0, round(timeline.position.total_seconds() * 1000))
            return {
                "title": str(properties.title or "Unknown track"),
                "artist": str(properties.artist or properties.album_artist or properties.subtitle or ""),
                "playing": playback.playback_status == GlobalSystemMediaTransportControlsSessionPlaybackStatus.PLAYING,
                "artwork": artwork,
                "artwork_key": artwork_key,
                "session_id": session_id,
                "duration_ms": duration_ms,
                "progress_ms": min(progress_ms, duration_ms) if duration_ms else progress_ms,
            }
        except MediaSessionError:
            raise
        except (ImportError, OSError, RuntimeError) as error:
            raise MediaSessionError(f"Could not read Windows media controls: {error}") from None

    async def _find(self, session_id):
        manager = await self._manager()
        if session_id:
            for session in manager.get_sessions():
                if str(session.source_app_user_model_id) == session_id:
                    return session
        return self._session or manager.get_current_session()

    async def set_playing(self, playing, session_id=None):
        try:
            session = await self._find(session_id)
            if session is None:
                return False
            result = await (session.try_play_async() if playing else session.try_pause_async())
            return bool(result)
        except (ImportError, OSError, RuntimeError) as error:
            raise MediaSessionError(f"Windows rejected the playback command: {error}") from None

    async def close(self):
        self.manager = self._session = self.session_id = None


class MprisMediaProvider:
    name = "Linux MPRIS"
    OBJECT_PATH = "/org/mpris/MediaPlayer2"
    PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"

    def __init__(self):
        self.bus = None
        self.session_id = None
        self._players = {}
        self._art = _ArtworkCache()

    async def _bus(self):
        if self.bus is None:
            try:
                from dbus_next.aio import MessageBus
                from dbus_next.constants import BusType
                self.bus = await MessageBus(bus_type=BusType.SESSION).connect()
            except (ImportError, OSError, RuntimeError) as error:
                raise MediaSessionError(f"Linux MPRIS is unavailable: {error}") from None
        return self.bus

    async def _names(self):
        bus = await self._bus()
        introspection = await bus.introspect("org.freedesktop.DBus", "/org/freedesktop/DBus")
        proxy = bus.get_proxy_object("org.freedesktop.DBus", "/org/freedesktop/DBus", introspection)
        names = await proxy.get_interface("org.freedesktop.DBus").call_list_names()
        return sorted(name for name in names if name.startswith("org.mpris.MediaPlayer2."))

    async def _player(self, name):
        cached = self._players.get(name)
        if cached is not None:
            return cached
        bus = await self._bus()
        introspection = await bus.introspect(name, self.OBJECT_PATH)
        proxy = bus.get_proxy_object(name, self.OBJECT_PATH, introspection)
        player = proxy.get_interface(self.PLAYER_IFACE)
        self._players[name] = player
        return player

    async def _candidate(self):
        candidates = []
        for name in await self._names():
            try:
                player = await self._player(name)
                status = str(await player.get_playback_status())
                candidates.append((name, player, status))
            except Exception:
                self._players.pop(name, None)
        playing = next((item for item in candidates if item[2] == "Playing"), None)
        retained = next((item for item in candidates if item[0] == self.session_id), None)
        return playing or retained or (candidates[0] if candidates else None)

    @staticmethod
    def _value(metadata, key, default=None):
        value = metadata.get(key)
        return default if value is None else value.value

    async def current(self, include_artwork=True):
        try:
            candidate = await self._candidate()
            if candidate is None:
                self.session_id = None
                return None
            name, player, status = candidate
            metadata = await player.get_metadata()
            title = str(self._value(metadata, "xesam:title", "Unknown track") or "Unknown track")
            artists = self._value(metadata, "xesam:artist", []) or []
            artist = ", ".join(str(value) for value in artists) if isinstance(artists, (list, tuple)) else str(artists)
            art_url = str(self._value(metadata, "mpris:artUrl", "") or "")
            artwork = None
            if include_artwork and art_url:
                artwork = self._art.get(art_url)
                if artwork is None:
                    artwork = await asyncio.to_thread(_read_art_url, art_url)
                    if artwork:
                        self._art.put(art_url, artwork)
            duration_ms = max(0, int(self._value(metadata, "mpris:length", 0) or 0) // 1000)
            try:
                progress_ms = max(0, int(await player.get_position()) // 1000)
            except Exception:
                progress_ms = 0
            self.session_id = name
            return {
                "title": title,
                "artist": artist,
                "playing": status == "Playing",
                "artwork": artwork,
                "artwork_key": art_url or f"{name}|{title}|{artist}",
                "session_id": name,
                "duration_ms": duration_ms,
                "progress_ms": min(progress_ms, duration_ms) if duration_ms else progress_ms,
            }
        except MediaSessionError:
            raise
        except Exception as error:
            raise MediaSessionError(f"Could not read Linux MPRIS: {error}") from None

    async def set_playing(self, playing, session_id=None):
        try:
            name = session_id or self.session_id
            if not name:
                return False
            player = await self._player(name)
            await (player.call_play() if playing else player.call_pause())
            return True
        except Exception as error:
            self._players.pop(session_id or self.session_id, None)
            raise MediaSessionError(f"MPRIS rejected the playback command: {error}") from None

    async def close(self):
        if self.bus is not None:
            self.bus.disconnect()
        self.bus = None
        self._players.clear()
        self.session_id = None


class UnsupportedMediaProvider:
    name = "system media"
    session_id = None

    async def current(self, include_artwork=True):
        del include_artwork
        if sys.platform == "darwin":
            raise MediaSessionError(
                "macOS does not expose other apps' Now Playing sessions through a public API."
            )
        raise MediaSessionError(f"System media sessions are unsupported on {sys.platform}.")

    async def set_playing(self, playing, session_id=None):
        del playing, session_id
        return False

    async def close(self):
        pass


def create_provider(platform=None):
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        return WindowsMediaProvider()
    if platform.startswith("linux"):
        return MprisMediaProvider()
    return UnsupportedMediaProvider()
