import sys
import configparser
import signal
import os
import re
import subprocess
import fnmatch
import argparse
import asyncio
import setproctitle
from pathlib import Path

from PyQt6.QtCore import (
    QThread,
    pyqtSignal,
    QTimer,
    Qt,
    QObject,
    QFileSystemWatcher,
)
from PyQt6.QtWidgets import QApplication
from dbus_next.constants import MessageType
from dbus_next.aio import MessageBus
from dbus_next.message import Message

from yawns_notifications import BaseYawn, YawnType, CornerYawn, CenterYawn, MediaYawn
from yawns_manager import NotificationManager

VERSION = "yawns v1.3.1"

try:
    import setproctitle
    setproctitle.setproctitle("yawns")
except ImportError:
    pass


def detect_compositor():
    # Kept for backwards compatibility; the general layer-shell backend no
    # longer needs to know which compositor is running.
    return None


class NotificationManagerThread(QThread):
    notification_received = pyqtSignal(dict)
    notification_closed = pyqtSignal(int)

    def __init__(self):
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.manager = None
        self.bus = None

    async def setup_dbus(self):
        """Set up the D-Bus manager and bind the signal."""
        self.bus = await MessageBus().connect()
        self.manager = NotificationManager(self.bus)
        self.manager.notify_app = self.notify_app
        self.manager.close_notification = self.close_notification
        self.manager.do_action_on_notification = self.do_action_on_notification
        self.bus.export("/org/freedesktop/Notifications", self.manager)
        await self.bus.request_name("org.freedesktop.Notifications")
        print("Yawns manager running...")

    def notify_app(self, info_dict: dict):
        """Emit a PyQt signal when a notification is received."""
        self.notification_received.emit(info_dict)

    def close_notification(self, id, reason, sender_id):
        """
        Sends two signals, one (qt) to the yawns app to close the yawn with
        the id provided and another one (dbus) to the sender app to tell it
        the notification has been closed.
        """
        message = Message(
            destination=sender_id,
            message_type=MessageType.SIGNAL,  # Signal type
            signature="uu",
            interface="org.freedesktop.Notifications",
            path="/org/freedesktop/Notifications",
            member="NotificationClosed",
            body=[int(id), int(reason)],
        )
        self.bus.send(message)
        self.notification_closed.emit(id)

    def do_action_on_notification(self, id, action, sender_id):
        """
        Performs an action on notification
        The handling of the action depends on the sender app
        """
        message = Message(
            destination=sender_id,
            message_type=MessageType.SIGNAL,  # Signal type
            signature="us",
            interface="org.freedesktop.Notifications",
            path="/org/freedesktop/Notifications",
            member="ActionInvoked",
            body=[id, action],
        )
        self.bus.send(message)

    def run(self):
        """Run the D-Bus manager in its own thread."""
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.setup_dbus())
        try:
            self.loop.run_forever()
        finally:
            self.loop.close()

    def stop(self):
        """Stop the event loop and thread."""
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.quit()


def load_stylesheet(style_path):
    """
    Read the QSS file, resolve the user-friendly variable definitions placed at
    the top of the file (e.g. "@accent: #FFE001;") and return the resulting
    stylesheet ready to be handed to Qt.

    A variable definition is a line of the form "@name: value;" (the leading
    "@" distinguishes it from any real QSS rule). Variables can reference other
    variables and are substituted wherever "@name" appears in the rest of the
    file.
    """
    text = Path(style_path).read_text()

    variables = {}
    kept_lines = []
    for line in text.splitlines():
        match = re.match(
            r"\s*@([\w-]+)\s*:\s*(.+?)\s*;\s*(?:/\*.*?\*/\s*)?$", line
        )
        if match:
            variables[match.group(1)] = match.group(2)
        else:
            kept_lines.append(line)
    text = "\n".join(kept_lines)

    if not variables:
        return text

    def resolve(value, depth=0):
        if depth > 10:
            return value
        return re.sub(
            r"@([\w-]+)",
            lambda m: resolve(variables[m.group(1)], depth + 1)
            if m.group(1) in variables
            else m.group(0),
            value,
        )

    resolved = {name: resolve(value) for name, value in variables.items()}

    return re.sub(
        r"@([\w-]+)", lambda m: resolved.get(m.group(1), m.group(0)), text
    )


def merge_config(target, source):
    """
    Copy the values from `source` into `target` in place.

    Live yawns hold SectionProxy objects that reference `target`, so updating
    the parser in place lets them see the new values without being rebuilt.
    Sections are never removed: if a section disappears while the file is
    being edited, the yawns using it keep working until the next restart.
    Keys that were deleted from the file are removed from the section.
    """
    for section in source.sections():
        if not target.has_section(section):
            target.add_section(section)
        for key, value in source.items(section):
            target.set(section, key, value)
        for key in list(target.options(section)):
            if not source.has_option(section, key):
                target.remove_option(section, key)


class ConfigWatcher(QObject):
    """
    Watch a set of files and call `callback` when any of them changes.

    QFileSystemWatcher stops watching a path when an editor saves atomically
    (write a temp file, then rename it over the original), so the parent
    directories are watched as well and paths are re-added on every event.
    A small debounce coalesces the burst of events produced by a single save,
    and the file state is compared before reloading so unrelated activity in
    the same directory (e.g. editor swap files) doesn't trigger a reload.
    """

    def __init__(self, paths, callback, parent=None):
        super().__init__(parent)
        self._paths = [str(path) for path in paths]
        self._callback = callback
        self._last_state = self._snapshot()

        self._watcher = QFileSystemWatcher(self)
        self._watcher.fileChanged.connect(self._schedule)
        self._watcher.directoryChanged.connect(self._schedule)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(200)
        self._debounce.timeout.connect(self._reload_if_changed)

        self._sync_watches()

    def _snapshot(self):
        state = {}
        for path in self._paths:
            try:
                stat = os.stat(path)
                state[path] = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                state[path] = None
        return state

    def _sync_watches(self):
        for path in self._paths:
            # addPath() is a no-op when the path is already watched, so this
            # also re-adds files that editors replaced with an atomic rename.
            if os.path.isfile(path):
                self._watcher.addPath(path)
            directory = os.path.dirname(os.path.abspath(path))
            if os.path.isdir(directory):
                self._watcher.addPath(directory)

    def _schedule(self, _path):
        self._sync_watches()
        self._debounce.start()

    def _reload_if_changed(self):
        state = self._snapshot()
        changed = {
            path for path in state if state[path] != self._last_state.get(path)
        }
        if not changed:
            return
        self._last_state = state
        try:
            self._callback(changed)
        except Exception as e:
            print(f"Error reloading: {e}")


class YawnsApp(QApplication):
    request_notification_closing = pyqtSignal(int, int, str)
    request_notification_action = pyqtSignal(int, str, str)

    def __init__(self, appname, display_info, config, config_path, style_path):
        super().__init__(appname)
        self.display_info = display_info
        self.config = config
        self.config_path = config_path
        self.style_path = style_path
        self._reload_requested = False

        # Load stylesheet
        try:
            self.stylesheet = load_stylesheet(style_path)
            self.setStyleSheet(self.stylesheet)
        except Exception as e:
            print(f"Error reading stylesheet: {e}")
            self.stylesheet = ""

        # Arrays for storing yawns
        self.yawn_arrays = {
            "CornerYawn": [],
            "CenterYawn": [],
            "MediaYawn": [],
        }
        self.fullscreen_detected = False

    def _reload_config(self):
        """Re-read the config file. Returns True if the parser was updated."""
        try:
            fresh = configparser.ConfigParser()
            fresh.read(self.config_path)
            merge_config(self.config, fresh)
        except Exception as e:
            print(f"Error reloading configuration: {e}")
            return False
        print("Configuration reloaded.")
        return True

    def _reload_stylesheet(self):
        """Re-read the stylesheet. Returns True if it was applied."""
        try:
            stylesheet = load_stylesheet(self.style_path)
        except Exception as e:
            print(f"Error reloading stylesheet: {e}")
            return False
        self.stylesheet = stylesheet
        self.setStyleSheet(stylesheet)
        print("Stylesheet reloaded.")
        return True

    def reload_config(self):
        """Re-read the config file and let live yawns pick up the changes."""
        if self._reload_config():
            self.refresh_yawns()

    def reload_stylesheet(self):
        """Re-read the stylesheet and re-apply it to the running app."""
        if self._reload_stylesheet():
            self.refresh_yawns()

    def reload_all(self, changed_paths=None):
        """Reload the changed files (or both) and re-layout the live yawns."""
        reload_config = changed_paths is None or self.config_path in changed_paths
        reload_style = changed_paths is None or self.style_path in changed_paths
        changed = False
        if reload_config:
            changed = self._reload_config() or changed
        if reload_style:
            changed = self._reload_stylesheet() or changed
        if changed:
            self.refresh_yawns()

    def refresh_yawns(self):
        """
        Re-apply config- and stylesheet-driven layout to every live yawn.

        Existing yawns are updated in place instead of being recreated so
        they keep their timers, hover state and notification contents.
        """
        for yawns in self.yawn_arrays.values():
            for yawn in list(yawns):
                self._reload_yawn(yawn)
                for clone in list(yawn.clones):
                    self._reload_yawn(clone)
        # A changed fs_urgency can affect yawns that are already open.
        try:
            self.handle_fullscreen_change(self.fullscreen_detected)
        except Exception as e:
            print(f"Error re-applying fullscreen visibility: {e}")

    @staticmethod
    def _reload_yawn(yawn):
        # A bad value in the config shouldn't take the daemon down.
        try:
            yawn.reload()
        except Exception as e:
            print(f"Error reloading {yawn.yawn_class}: {e}")

    def request_reload(self):
        self._reload_requested = True

    def poll_signals(self):
        """Handle reloads requested from a signal handler (e.g. SIGHUP)."""
        if self._reload_requested:
            self._reload_requested = False
            self.reload_all()

    def handle_fullscreen_change(self, fullscreen):
        """
        Hide and show yawns depending on urgency and fullscreen state
        """
        self.fullscreen_detected = fullscreen
        
        # Mapping section names to their respective yawning arrays
        yawn_sections = {
            "CornerYawn": "corner",
            "CenterYawn": "center",
            "MediaYawn": "media"
        }

        def check_and_toggle(yawn_list, section_name):
            # Correctly pull 'fs_urgency' as defined in config.ini
            min_urgency = self.config.getint(section_name, "fs_urgency", fallback=2)
            
            for yawn in yawn_list:
                # If fullscreen, hide if urgency is lower than threshold
                should_hide = fullscreen and yawn.urgency < min_urgency
                
                if should_hide:
                    yawn.hide()
                    for clone in yawn.clones:
                        clone.hide()
                else:
                    yawn.show()
                    yawn.update_position()
                    for clone in yawn.clones:
                        clone.show()
                        clone.update_position()

        for array_name, section in yawn_sections.items():
            check_and_toggle(self.yawn_arrays[array_name], section)

    def select_yawn_type(self, info_dict):
        """
        Select the yawn type based on the yawn_type hint in info dict
        """
        fallback = self.show_corner_yawn
        yawn_type = None

        if "yawn_type" in info_dict["hints"]:
            yawn_type = int(info_dict["hints"]["yawn_type"].value)

        # Modify yawn_type according to filters in config
        for yawn_type_value, section in enumerate(["corner", "center", "media"]):
            for section_filter in ["app_name", "summary", "body"]:
                filter_values = self.config.get(section, section_filter, fallback=None)
                if not filter_values:
                    continue
                filter_values = filter_values.split()
                for filter_value in filter_values:
                    notif_value = info_dict.get(section_filter, None)
                    if not notif_value:
                        break
                    if fnmatch.fnmatch(notif_value, filter_value):
                        yawn_type = yawn_type_value + 1
                        break

        if yawn_type == YawnType.CORNER.value:
            self.show_corner_yawn(info_dict)
        elif yawn_type == YawnType.CENTER.value:
            self.show_center_yawn(info_dict)
        elif yawn_type == YawnType.MEDIA.value:
            self.show_media_yawn(info_dict)
        else:
            fallback(info_dict)

        # Run command after showing the yawn
        if "general" in self.config.sections() and "command" in self.config["general"]:
            command = os.path.expanduser(self.config["general"]["command"])
            urgency_struct = info_dict["hints"].get("urgency", None)
            urgency = 1
            if urgency_struct:
                urgency = int(urgency_struct.value)
            try:
                subprocess.call(
                    [
                        command,
                        info_dict["app_name"],
                        info_dict["summary"],
                        info_dict["body"],
                        info_dict["app_icon"],
                        str(urgency),
                    ]
                )
            except Exception as e:
                print("Error running command:", command)
                print(e)

    def _handle_replace(self, info_dict, target_type, other_types):
        """
        Handles notification replacement logic.
        Returns True if the notification was handled (replaced or updated),
        False if a new notification needs to be created.
        """
        if info_dict["replaces_id"] == 0:
            return False

        # Close matching notifications in other yawn types
        for type_name in other_types:
            # Iterate over copy since we might modify list
            for notif in self.yawn_arrays[type_name][:]:
                if notif.info_dict["replaces_id"] == info_dict["replaces_id"]:
                    notif.info_dict = info_dict
                    notif.close()

        # Update in-place if same type
        for notif in self.yawn_arrays[target_type]:
            if notif.info_dict["replaces_id"] == info_dict["replaces_id"]:
                notif.info_dict = info_dict
                notif.update_content()
                return True

        return False

    def show_corner_yawn(self, info_dict):
        if self._handle_replace(
            info_dict, "CornerYawn", ["CenterYawn", "MediaYawn"]
        ):
            return

        yawn = CornerYawn(self, self.config, info_dict)
        min_urgency = self.config.getint("corner", "fs_urgency", fallback=0)
        
        should_hide = yawn.urgency < min_urgency and self.fullscreen_detected
        if not should_hide:
            yawn.show()

    def show_center_yawn(self, info_dict):
        if self._handle_replace(
            info_dict, "CenterYawn", ["CornerYawn", "MediaYawn"]
        ):
            return

        yawn = CenterYawn(self, self.config, info_dict)
        min_urgency = self.config.getint("center", "fs_urgency", fallback=0)
        
        should_hide = yawn.urgency < min_urgency and self.fullscreen_detected
        if not should_hide:
            yawn.show()

    def show_media_yawn(self, info_dict):
        # Media yawn is unique: it acts as a singleton, replacing the existing one
        # regardless of ID if one exists, OR it respects the standard replace ID logic.
        # The original code just checked if *any* MediaYawn existed.
        if self.yawn_arrays["MediaYawn"]:
            notification = self.yawn_arrays["MediaYawn"][0]
            notification.info_dict = info_dict
            notification.update_content()
            return

        yawn = MediaYawn(self, self.config, info_dict)
        min_urgency = self.config.getint("media", "fs_urgency", fallback=0)
        
        should_hide = yawn.urgency < min_urgency and self.fullscreen_detected
        if not should_hide:
            yawn.show()

    def close_notification(self, notification_id):
        """
        Close the notification with the given ID
        """
        for key in self.yawn_arrays:
            for notification in self.yawn_arrays[key]:
                if notification.info_dict["notification_id"] == notification_id:
                    notification.close()
                    return


def handle_sigint(manager_thread, app):
    """Handle Ctrl+C to gracefully exit."""
    print("\nCtrl+C pressed. Exiting...")
    if manager_thread:
        manager_thread.stop()
    if app:
        app.quit()


def check_notification_service():
    """
    Check if there's already a notification service running
    """

    async def async_check():
        bus = await MessageBus().connect()
        message = Message(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="GetNameOwner",
            signature="s",
            body=["org.freedesktop.Notifications"],
        )

        reply = await bus.call(message)

        if reply.message_type == MessageType.ERROR:
            if "org.freedesktop.DBus.Error.NameHasNoOwner" in reply.error_name:
                return False  # Name is not taken
            else:
                print(f"An unexpected error occurred: {reply.error_name}")
                sys.exit(1)
        else:
            return True  # Name is taken

    return asyncio.run(async_check())


def parse_args():
    argparser = argparse.ArgumentParser(
        prog="yawns", description="Your Adaptable Widget Notification System"
    )
    argparser.add_argument(
        "-c", "--config", type=str, default=None, help="Path to the config.ini file"
    )
    argparser.add_argument(
        "-s", "--style", type=str, default=None, help="Path to the style.qss file"
    )
    argparser.add_argument("-v", "--version", action="version", version=VERSION)
    return argparser.parse_args()


def load_config(args):
    config_dir = os.path.expanduser("~/.config/yawns")
    config_path = args.config if args.config else f"{config_dir}/config.ini"
    style_path = args.style if args.style else f"{config_dir}/style.qss"

    if not os.path.isfile(config_path):
        print(f"Warning: Configuration file '{config_path}' does not exist.")

    if not os.path.isfile(style_path):
        print(f"Warning: Style file '{style_path}' does not exist.")

    config = configparser.ConfigParser()
    config.read(config_path)
    return config, config_path, style_path


def detect_display_server():
    if "WAYLAND_DISPLAY" in os.environ:
        return "Wayland"

    if "DISPLAY" in os.environ:
        try:
            result = subprocess.run(
                ["xdpyinfo"], stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            if result.returncode == 0:
                return "Xorg"
        except FileNotFoundError:
            pass

    print("Unable to detect the display server (Xorg or Wayland). Exiting...")
    sys.exit(1)


if __name__ == "__main__":
    if check_notification_service():
        print("A notification service is already running. Exiting...")
        sys.exit(1)

    args = parse_args()
    config, config_path, style_path = load_config(args)
    server_type = detect_display_server()

    # Initialize the app and the display-server backend
    fullscreen_monitor = None
    app = YawnsApp(
        ["yawns"], {"display_server": server_type}, config, config_path, style_path
    )

    if app.platformName() == "wayland":
        from backends import Wayland as wayland_backend

        app.is_wayland = True
        app.setup_yawn_window = wayland_backend.setup_yawn_window
        if not wayland_backend.init():
            print("Warning: layer-shell is unavailable; yawns cannot be shown.")
        fullscreen_monitor = wayland_backend.FullscreenMonitor()
    else:
        from backends.X11 import FullscreenMonitor, setup_yawn_window
        from Xlib.display import Display

        display = Display()
        app.display_info = {"display_server": "Xorg", "X11_display": display}
        app.is_wayland = False
        app.setup_yawn_window = setup_yawn_window
        fullscreen_monitor = FullscreenMonitor(display)

    fullscreen_monitor.fullscreen_active.connect(app.handle_fullscreen_change)
    fullscreen_monitor.start()

    app.setQuitOnLastWindowClosed(False)

    # Start Manager Thread
    manager_thread = NotificationManagerThread()
    manager_thread.notification_received.connect(app.select_yawn_type)
    app.request_notification_closing.connect(manager_thread.close_notification)
    app.request_notification_action.connect(manager_thread.do_action_on_notification)
    manager_thread.notification_closed.connect(app.close_notification)
    manager_thread.start()

    # Reload the config and stylesheet when they change on disk, and on
    # SIGHUP (the usual convention for daemons).
    watcher = ConfigWatcher([config_path, style_path], app.reload_all, parent=app)
    signal.signal(signal.SIGHUP, lambda *_: app.request_reload())

    # Handle Ctrl+C
    signal.signal(signal.SIGINT, lambda *_: handle_sigint(manager_thread, app))
    timer = QTimer()
    timer.timeout.connect(app.poll_signals)  # Also lets Python run signal handlers
    timer.start(100)

    try:
        sys.exit(app.exec())
    finally:
        manager_thread.stop()
