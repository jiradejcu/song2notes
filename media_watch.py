"""Watch the Windows media session (what the media flyout shows) for track changes.

Spotify (desktop app or web player) publishes the current track/episode to
Windows' System Media Transport Controls. This module listens to those events
in a background thread and reports each distinct (artist, title) it sees.
"""
from __future__ import annotations

import asyncio
import queue
import threading
from dataclasses import dataclass

# Import every projection the watcher touches here, on the importing thread.
# winrt otherwise loads them lazily inside the watcher thread, and doing that
# while soundcard initialises WASAPI on the main thread has crashed Python
# with heap corruption (0xc0000374).
import winrt.windows.foundation  # noqa: F401
import winrt.windows.foundation.collections  # noqa: F401
from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as SessionManager,
)


@dataclass(frozen=True)
class Track:
    title: str
    artist: str
    app: str

    def label(self) -> str:
        return f"{self.artist} - {self.title}" if self.artist else self.title


class MediaWatcher:
    """Puts a Track on `changes` whenever the matching app's track changes."""

    def __init__(self, app_filter: str = "spotify", fallback_poll: float = 1.0):
        self.app_filter = app_filter.lower()
        self.fallback_poll = fallback_poll
        self.changes: queue.Queue[Track] = queue.Queue()
        self._dirty = threading.Event()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._last: Track | None = None
        self._subscribed: dict[str, object] = {}  # app id -> session (keeps handlers alive)
        self._thread = threading.Thread(target=lambda: asyncio.run(self._run()), daemon=True)

    def start(self, timeout: float = 10.0) -> "MediaWatcher":
        """Start watching; returns once connected to the media session manager,
        so callers don't initialise other native audio code concurrently."""
        self._thread.start()
        if not self._ready.wait(timeout):
            raise RuntimeError("Timed out connecting to Windows media sessions")
        return self

    def stop(self) -> None:
        self._stop.set()
        self._dirty.set()

    def _find_session(self, manager):
        for s in manager.get_sessions():
            if self.app_filter in (s.source_app_user_model_id or "").lower():
                return s
        return None

    async def _run(self) -> None:
        manager = await SessionManager.request_async()
        manager.add_sessions_changed(lambda *_: self._dirty.set())
        self._ready.set()
        while not self._stop.is_set():
            session = self._find_session(manager)
            if session is not None:
                app = session.source_app_user_model_id
                if app not in self._subscribed:
                    session.add_media_properties_changed(lambda *_: self._dirty.set())
                    self._subscribed[app] = session
                try:
                    props = await session.try_get_media_properties_async()
                except OSError:
                    props = None
                # Metadata is briefly empty while switching; ignore those events.
                if props is not None and props.title:
                    track = Track(props.title.strip(), (props.artist or "").strip(), app)
                    if track != self._last:
                        self._last = track
                        self.changes.put(track)
            # Wake on an event, or poll occasionally in case one was missed.
            await asyncio.to_thread(self._dirty.wait, self.fallback_poll)
            self._dirty.clear()


if __name__ == "__main__":
    import time

    print("Watching for track changes (Ctrl+C to stop)...")
    w = MediaWatcher().start()
    try:
        while True:
            try:
                t = w.changes.get(timeout=0.5)
                print(f"{time.strftime('%H:%M:%S')}  {t.label()}  [{t.app}]")
            except queue.Empty:
                pass
    except KeyboardInterrupt:
        w.stop()
