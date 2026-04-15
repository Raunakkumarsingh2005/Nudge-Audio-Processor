"""
Nudge Audio Processor — Desktop UI
System tray icon with notification-based permission dialogs.
"""

import json
import logging
import os
import subprocess
import threading
from typing import Callable, Optional

from PIL import Image, ImageDraw, ImageFont

import config

logger = logging.getLogger(__name__)

# ─── State Colors ─────────────────────────────────────────────────────────────
COLOR_IDLE = "#4a90d9"        # Blue — idle / watching
COLOR_RECORDING = "#2ecc71"   # Green — actively recording
COLOR_ERROR = "#e74c3c"       # Red — error state


class AppUI:
    """
    System tray application with:
    - Tray icon that changes color based on state
    - Permission dialog for new meetings (via customtkinter)
    - "Always Allow" persistence
    """

    def __init__(
        self,
        on_permission_granted: Optional[Callable[[str], None]] = None,
        on_stop_recording: Optional[Callable[[], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
    ):
        self._on_permission_granted = on_permission_granted
        self._on_stop_recording = on_stop_recording
        self._on_quit = on_quit
        self._tray_icon = None
        self._state = "idle"  # idle | recording | error
        self._always_allow: set[str] = set()
        self._load_always_allow()

    # ── Public API ────────────────────────────────────────────────────────

    def run_tray(self):
        """Start the system tray icon (blocks the calling thread)."""
        import pystray

        icon_image = self._create_icon_image(COLOR_IDLE)
        
        self._tray_icon = pystray.Icon(
            name=config.APP_NAME,
            icon=icon_image,
            title=config.APP_NAME,
            menu=self._build_menu()
        )

        logger.info("System tray icon starting")
        self._tray_icon.run()

    def stop_tray(self):
        """Stop the system tray icon."""
        if self._tray_icon:
            self._tray_icon.stop()

    def set_state(self, state: str):
        """Update the tray icon state: 'idle', 'recording', or 'error'."""
        self._state = state
        color = {
            "idle": COLOR_IDLE,
            "recording": COLOR_RECORDING,
            "error": COLOR_ERROR,
        }.get(state, COLOR_IDLE)

        if self._tray_icon:
            self._tray_icon.icon = self._create_icon_image(color)
            self._tray_icon.title = f"{config.APP_NAME} — {state.capitalize()}"
            self._tray_icon.menu = self._build_menu()

    def _build_menu(self):
        import pystray
        items = [
            pystray.MenuItem(f"Status: {self._state.capitalize()}", self._on_status, default=True),
            pystray.Menu.SEPARATOR,
        ]
        
        if self._state == "recording":
            items.append(pystray.MenuItem("⏹ Stop Recording", self._on_stop_clicked))
            items.append(pystray.Menu.SEPARATOR)
            
        items.extend([
            pystray.MenuItem("Open Transcriptions", self._on_open_folder),
            pystray.MenuItem("Settings", self._on_settings),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self._on_quit_clicked),
        ])
        return pystray.Menu(*items)

    def show_notification(self, title: str, message: str):
        """Show a system notification via the tray icon."""
        if self._tray_icon:
            self._tray_icon.notify(message, title)

    def ask_permission(self, meeting_name: str) -> str:
        """
        Show a permission dialog for a detected meeting.
        Returns: 'yes', 'always', or 'no'.
        
        If the app is in the always-allow list, returns 'always' immediately.
        """
        # Check always-allow list
        if meeting_name in self._always_allow:
            logger.info("Auto-allowing '%s' (in always-allow list)", meeting_name)
            return "always"

        # Show dialog in a new thread (customtkinter needs its own event loop)
        result = {"value": "no"}
        event = threading.Event()

        def _show():
            try:
                import customtkinter as ctk

                ctk.set_appearance_mode("dark")
                ctk.set_default_color_theme("blue")

                dialog = ctk.CTk()
                dialog.title("Nudge — Meeting Detected")
                dialog.geometry("480x280")
                dialog.resizable(False, False)
                dialog.attributes("-topmost", True)

                # Center on screen
                dialog.update_idletasks()
                x = (dialog.winfo_screenwidth() - 480) // 2
                y = (dialog.winfo_screenheight() - 280) // 2
                dialog.geometry(f"+{x}+{y}")

                # Content
                frame = ctk.CTkFrame(dialog, corner_radius=15)
                frame.pack(fill="both", expand=True, padx=20, pady=20)

                # Icon/Title
                title_label = ctk.CTkLabel(
                    frame,
                    text="🎙️  Meeting Detected",
                    font=ctk.CTkFont(size=22, weight="bold"),
                )
                title_label.pack(pady=(20, 8))

                desc_label = ctk.CTkLabel(
                    frame,
                    text=f"Detected: {meeting_name}\n\nWould you like to transcribe this meeting?",
                    font=ctk.CTkFont(size=14),
                    wraplength=400,
                )
                desc_label.pack(pady=(0, 20))

                # Buttons
                btn_frame = ctk.CTkFrame(frame, fg_color="transparent")
                btn_frame.pack(fill="x", padx=20, pady=(0, 15))

                def _yes():
                    result["value"] = "yes"
                    dialog.destroy()

                def _always():
                    result["value"] = "always"
                    dialog.destroy()

                def _no():
                    result["value"] = "no"
                    dialog.destroy()

                ctk.CTkButton(
                    btn_frame, text="Yes, Transcribe", command=_yes,
                    width=140, height=38,
                    fg_color="#2ecc71", hover_color="#27ae60",
                    font=ctk.CTkFont(size=13, weight="bold"),
                ).pack(side="left", padx=5)

                ctk.CTkButton(
                    btn_frame, text="Always Allow", command=_always,
                    width=130, height=38,
                    fg_color="#3498db", hover_color="#2980b9",
                    font=ctk.CTkFont(size=13),
                ).pack(side="left", padx=5)

                ctk.CTkButton(
                    btn_frame, text="Skip", command=_no,
                    width=100, height=38,
                    fg_color="#95a5a6", hover_color="#7f8c8d",
                    font=ctk.CTkFont(size=13),
                ).pack(side="right", padx=5)

                dialog.protocol("WM_DELETE_WINDOW", _no)
                dialog.mainloop()
            except Exception:
                logger.exception("Error showing permission dialog")
            finally:
                event.set()

        dialog_thread = threading.Thread(target=_show, daemon=True)
        dialog_thread.start()
        event.wait(timeout=120)  # Wait up to 2 minutes for user response

        choice = result["value"]

        if choice == "always":
            self._always_allow.add(meeting_name)
            self._save_always_allow()

        logger.info("Permission for '%s': %s", meeting_name, choice)
        return choice

    # ── Tray Callbacks ────────────────────────────────────────────────────

    def _on_status(self, icon, item):
        """Show current status notification."""
        self.show_notification(
            config.APP_NAME,
            f"Status: {self._state.capitalize()}",
        )

    def _on_stop_clicked(self, icon, item):
        """Handle manual stop recording."""
        logger.info("Stop recording requested from tray")
        if self._on_stop_recording:
            self._on_stop_recording()

    def _on_open_folder(self, icon, item):
        """Open the Transcriptions folder in Explorer."""
        folder = config.TRANSCRIPTION_DIR
        os.makedirs(folder, exist_ok=True)
        subprocess.Popen(f'explorer "{folder}"')

    def _on_settings(self, icon, item):
        """Open a settings dialog (placeholder)."""
        self.show_notification(config.APP_NAME, "Settings coming soon…")

    def _on_quit_clicked(self, icon, item):
        """Handle Quit from the tray menu."""
        logger.info("Quit requested from tray")
        if self._on_quit:
            self._on_quit()
        self.stop_tray()

    # ── Helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def _create_icon_image(color: str) -> Image.Image:
        """Create a simple circular tray icon with the given color."""
        size = 64
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Outer circle
        draw.ellipse([4, 4, size - 4, size - 4], fill=color)
        # Inner microphone-style detail
        draw.ellipse([20, 16, 44, 40], fill="white")
        draw.rectangle([28, 40, 36, 52], fill="white")
        draw.line([20, 52, 44, 52], fill="white", width=3)
        return img

    def _load_always_allow(self):
        """Load the always-allow list from disk."""
        try:
            if os.path.exists(config.ALWAYS_ALLOW_FILE):
                with open(config.ALWAYS_ALLOW_FILE, "r") as f:
                    self._always_allow = set(json.load(f))
                logger.info("Loaded always-allow list: %s", self._always_allow)
        except Exception:
            logger.exception("Error loading always-allow list")

    def _save_always_allow(self):
        """Persist the always-allow list to disk."""
        try:
            with open(config.ALWAYS_ALLOW_FILE, "w") as f:
                json.dump(list(self._always_allow), f)
            logger.info("Saved always-allow list")
        except Exception:
            logger.exception("Error saving always-allow list")
