"""
Nudge Audio Processor — Meeting Detector
Monitors running processes and browser window titles to detect active meetings.
"""

import logging
import threading
import time
from typing import Callable, Optional

import psutil

try:
    import win32gui
    import win32process
    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False

import config

logger = logging.getLogger(__name__)


class MeetingDetector:
    """Continuously scans the system for active meeting applications."""

    def __init__(
        self,
        on_meeting_detected: Optional[Callable[[str], None]] = None,
        on_meeting_ended: Optional[Callable[[str], None]] = None,
    ):
        self._on_meeting_detected = on_meeting_detected
        self._on_meeting_ended = on_meeting_ended
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._current_meeting: Optional[str] = None  # Name of the detected meeting app
        logger.info("[MeetingDetector.__init__] Initialized (has_win32=%s)", HAS_WIN32)

    # ── Public API ────────────────────────────────────────────────────────

    def start(self):
        """Start the background detector loop."""
        if self._running:
            logger.warning("[MeetingDetector.start] Already running — ignoring")
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="MeetingDetector")
        self._thread.start()
        logger.info("[MeetingDetector.start] Meeting detector started (scanning every %ds)", config.MEETING_SCAN_INTERVAL)

    def stop(self):
        """Stop the background detector loop."""
        logger.info("[MeetingDetector.stop] Stop requested (running=%s)", self._running)
        self._running = False
        if self._thread:
            self._thread.join(timeout=config.MEETING_SCAN_INTERVAL + 2)
            self._thread = None
        logger.info("[MeetingDetector.stop] Meeting detector stopped")

    @property
    def current_meeting(self) -> Optional[str]:
        return self._current_meeting

    def clear_state(self):
        """Reset the current meeting state (used when recording is manually stopped)."""
        logger.info("[MeetingDetector.clear_state] Clearing meeting state (was='%s')", self._current_meeting)
        self._current_meeting = None

    def scan_once(self) -> Optional[str]:
        """
        Perform a single scan and return the name of the first detected
        meeting app, or None.
        """
        # 1. Check native meeting processes
        meeting = self._scan_native_processes()
        if meeting:
            logger.info("[MeetingDetector.scan_once] Found native meeting process: '%s'", meeting)
            return meeting

        # 2. Check browser window titles for web-based meetings
        meeting = self._scan_browser_titles()
        if meeting:
            logger.info("[MeetingDetector.scan_once] Found browser meeting: '%s'", meeting)
            return meeting

        return None

    # ── Internals ─────────────────────────────────────────────────────────

    def _loop(self):
        """Background loop that scans periodically."""
        scan_count = 0
        logger.info("[MeetingDetector._loop] Detection loop started")
        while self._running:
            try:
                scan_count += 1
                detected = self.scan_once()

                if detected:
                    if self._current_meeting is None:
                        # New meeting detected
                        self._current_meeting = detected
                        logger.info("[MeetingDetector._loop] NEW meeting detected: '%s' (scan #%d)", detected, scan_count)
                        if self._on_meeting_detected:
                            self._on_meeting_detected(detected)
                    elif detected != self._current_meeting:
                        # Title changed or switched to a different meeting
                        logger.info("[MeetingDetector._loop] Meeting transitioned from '%s' to '%s' (scan #%d)", self._current_meeting, detected, scan_count)
                        self._current_meeting = detected
                        if self._on_meeting_detected:
                            self._on_meeting_detected(detected)

                elif not detected and self._current_meeting is not None:
                    # Meeting ended
                    if "Web Meeting" in self._current_meeting:
                        # Web meetings lose title when switching tabs — require manual stop
                        logger.info("[MeetingDetector._loop] Web meeting '%s' title disappeared but keeping state (scan #%d)", self._current_meeting, scan_count)
                    else:
                        ended = self._current_meeting
                        self._current_meeting = None
                        logger.info("[MeetingDetector._loop] Meeting ENDED: '%s' (scan #%d)", ended, scan_count)
                        if self._on_meeting_ended:
                            self._on_meeting_ended(ended)

            except Exception:
                logger.exception("[MeetingDetector._loop] Error during meeting scan #%d", scan_count)

            time.sleep(config.MEETING_SCAN_INTERVAL)

        logger.info("[MeetingDetector._loop] Detection loop ended after %d scans", scan_count)

    def _scan_native_processes(self) -> Optional[str]:
        """Check if any known meeting-app processes are running."""
        running_names: set[str] = set()
        for proc in psutil.process_iter(["name"]):
            try:
                name = proc.info["name"]
                if name:
                    running_names.add(name.lower())
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        for app_name, exe_list in config.MEETING_PROCESSES.items():
            for exe in exe_list:
                if exe.lower() in running_names:
                    return app_name

        return None

    def _scan_browser_titles(self) -> Optional[str]:
        """Scan browser window titles for web-based meeting keywords."""
        if not HAS_WIN32:
            return None

        browser_pids: set[int] = set()
        for proc in psutil.process_iter(["name", "pid"]):
            try:
                name = proc.info["name"]
                if name and name.lower() in [b.lower() for b in config.BROWSER_PROCESSES]:
                    browser_pids.add(proc.info["pid"])
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if not browser_pids:
            return None

        # Enumerate windows and check titles
        found: list[str] = []

        def _enum_cb(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd):
                return
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid in browser_pids:
                    title = win32gui.GetWindowText(hwnd)
                    if title:
                        for kw in config.BROWSER_MEETING_KEYWORDS:
                            if kw.lower() in title.lower():
                                import re
                                clean_title = re.sub(r'^\(\d+\)\s*', '', title).strip()
                                found.append(f"Web Meeting: {clean_title}")
                                return
            except Exception:
                pass

        try:
            win32gui.EnumWindows(_enum_cb, None)
        except Exception:
            logger.exception("[MeetingDetector._scan_browser_titles] Error enumerating windows")

        return found[0] if found else None
