import json
import logging
import sys
from pathlib import Path
from typing import Any

from nicegui import app, ui

from starbinder.logging_config import configure_logging
from starbinder.hardware_input import (
    controls_from_gamepads,
    match_gamepad_instance,
    update_control_events,
)
from starbinder.presentation import ProfileBrowser
from starbinder.profile import Profile, ProfileParseError, parse_profile_file


_current_profile: Profile | None = None
_profile_browser: ProfileBrowser | None = None
_profile_ui_state: dict[str, Any] | None = None
_logger = logging.getLogger(__name__)


def build_ui() -> None:
    global _profile_ui_state
    with ui.column().classes("w-full gap-4 p-4"):
        ui.label("StarBinder").classes("text-h4")
        with ui.row().classes("w-full gap-2"):
            ui.button("Open", on_click=open_profile_dialog).props("flat")
            ui.button("Clear", on_click=lambda: clear_filters()).props("flat")
        with ui.row().classes("w-full items-center gap-3"):
            binding_filter = ui.input(
                "Filter by binding (e.g. Joystick 1, js1_button3)",
                on_change=lambda _: refresh_profile(),
            ).props("clearable").classes("flex-1")
            name_filter = ui.input(
                "Filter by action",
                on_change=lambda _: refresh_profile(),
            ).props("clearable").classes("flex-1")
        with ui.column().classes("w-full gap-1"):
            capture_toggle = ui.switch(
                "Detect joystick / gamepad input",
                on_change=lambda event: toggle_gamepad_detection(
                    event.value,
                    capture_timer,
                    capture_state,
                    capture_status,
                ),
            )
            capture_status = ui.label("Detection is off.").classes(
                "w-full min-h-6 text-caption text-grey-7 whitespace-normal"
            )
        with ui.row().classes("w-full items-center gap-2"):
            joystick_select = ui.select(
                options={},
                label="Profile joystick (if device isn't auto-matched)",
                on_change=lambda _: enable_pending_capture(joystick_select, apply_capture_button),
            ).classes("min-w-64")
            apply_capture_button = ui.button(
                "Filter by selected joystick",
                on_click=lambda: apply_pending_capture(binding_filter, capture_status),
            )
            apply_capture_button.disable()
        match_count = ui.label("Open a profile to browse bindings.")
        browser_container = ui.column().classes("w-full")
        capture_state = {
            "active": False,
            "manual_instance_by_gamepad_id": {},
            "active_controls": {},
            "last_axis_values": {},
            "has_detected_input": False,
            "capture_toggle": capture_toggle,
        }
        capture_timer = ui.timer(
            0.15,
            lambda: poll_gamepad(binding_filter, capture_status, capture_state, capture_timer),
            active=False,
        )
        _profile_ui_state = {
            "binding": binding_filter,
            "name": name_filter,
            "count": match_count,
            "container": browser_container,
            "capture_timer": capture_timer,
            "capture_state": capture_state,
            "capture_status": capture_status,
            "joystick_select": joystick_select,
            "apply_capture_button": apply_capture_button,
        }


def start_gamepad_detection(timer: Any, state: dict[str, Any], status: Any) -> None:
    state["active"] = True
    state["pending_control"] = None
    state["active_controls"] = {}
    state["last_axis_values"] = {}
    state["has_detected_input"] = False
    if _profile_ui_state:
        _profile_ui_state["apply_capture_button"].disable()
    state["last_status"] = "Move an axis or press a joystick/gamepad button…"
    status.set_text(state["last_status"])
    _logger.info("Started gamepad capture")
    timer.activate()


def toggle_gamepad_detection(
    enabled: bool | None,
    timer: Any,
    state: dict[str, Any],
    status: Any,
) -> None:
    if enabled:
        start_gamepad_detection(timer, state, status)
    else:
        stop_gamepad_detection(timer, state, status)


def stop_gamepad_detection(timer: Any, state: dict[str, Any], status: Any) -> None:
    was_active = state["active"]
    state["active"] = False
    timer.deactivate()
    toggle = state.get("capture_toggle")
    if toggle is not None and toggle.value:
        toggle.set_value(False)
    status.set_text("Detection is off.")
    if was_active:
        _logger.info("Stopped gamepad capture")


def _profile_joystick_instances(profile: Profile) -> list[int]:
    instances: set[int] = set()
    for option in profile.joystick_options:
        try:
            instances.add(int(option["instance"]))
        except (KeyError, ValueError):
            continue
    if profile.header:
        for device in profile.header.devices:
            if device.get("type") == "joystick":
                try:
                    instances.add(int(device["instance"]))
                except (KeyError, ValueError):
                    continue
    return sorted(instances)


def enable_pending_capture(select: Any, button: Any) -> None:
    if select.value:
        button.enable()
    else:
        button.disable()


def apply_pending_capture(binding_filter: Any, status: Any) -> None:
    state = _profile_ui_state
    if state is None:
        return
    capture_state = state["capture_state"]
    control = capture_state.get("pending_control")
    try:
        instance = int(state["joystick_select"].value)
    except (TypeError, ValueError):
        return
    if control is None:
        return
    capture_state.setdefault("manual_instance_by_gamepad_id", {})[control.gamepad_id] = instance
    query = control.query_for_instance(instance)
    binding_filter.set_value(query)
    refresh_profile()
    capture_state["pending_control"] = None
    state["apply_capture_button"].disable()
    status.set_text(f"Detected {control.description}; filtering by {query}. Capture remains active.")
    _logger.info("Applied manually mapped control %s from %r", query, control.gamepad_id)


def _record_capture_event(
    control: Any,
    event: str,
    binding_filter: Any,
    status: Any,
    state: dict[str, Any],
) -> None:
    is_assignment = event in {"pressed", "moved"}
    if is_assignment and control.query is None:
        previous_pending = state.get("pending_control")
        state["pending_control"] = control
        available_instances = _profile_joystick_instances(_current_profile) if _current_profile else []
        select = _profile_ui_state["joystick_select"] if _profile_ui_state else None
        apply_button = _profile_ui_state["apply_capture_button"] if _profile_ui_state else None
        if select is not None:
            selected = (
                select.value
                if previous_pending is not None
                and previous_pending.gamepad_id == control.gamepad_id
                else None
            )
            select.set_options(
                {str(instance): f"Joystick {instance}" for instance in available_instances},
                value=selected,
            )
        if apply_button is not None and select is not None:
            enable_pending_capture(select, apply_button)
        if _current_profile and not _current_profile.joystick_options:
            mapping_reason = "This profile has no joystick Product metadata."
        else:
            mapping_reason = "Its name did not uniquely match a profile joystick."
        status_text = (
            f"Detected {control.description} on {control.gamepad_id}. {mapping_reason} "
            f"Choose a profile joystick ({', '.join(map(str, available_instances)) or 'none listed'}) "
            "to apply an exact filter. Capture remains active."
        )
    elif is_assignment and control.query:
        binding_filter.set_value(control.query)
        refresh_profile()
        state["pending_control"] = None
        if _profile_ui_state:
            _profile_ui_state["apply_capture_button"].disable()
        status_text = (
            f"Detected {control.description} on {control.gamepad_id}; "
            f"filtering by {control.query}. Capture remains active."
        )
    else:
        status_text = f"{control.description} {event} on {control.gamepad_id}."

    query = control.query or "unmapped"
    state["has_detected_input"] = True
    if event == "returned to center":
        value = "below-threshold"
    elif control.axis_value is not None:
        value = f"{control.axis_value:+.3f}"
    else:
        value = "n/a"

    _logger.info(
        "Gamepad input %s: controller=%r token=%s value=%s profile_query=%s",
        event,
        control.gamepad_id,
        control.input_token,
        value,
        query,
    )
    status.set_text(status_text)


async def poll_gamepad(binding_filter: Any, status: Any, state: dict[str, Any], timer: Any) -> None:
    if not state["active"]:
        return
    result = await ui.run_javascript(
        """(() => {
            if (!navigator.getGamepads) return JSON.stringify({available: false, gamepads: []});
            const gamepads = Array.from(navigator.getGamepads())
                .filter(gamepad => gamepad !== null)
                .map(gamepad => ({
                    index: gamepad.index,
                    id: gamepad.id,
                    mapping: gamepad.mapping,
                    buttons: Array.from(gamepad.buttons, button => ({
                        pressed: button.pressed,
                        value: button.value
                    })),
                    axes: Array.from(gamepad.axes)
                }));
            return JSON.stringify({available: true, gamepads});
        })()""",
        timeout=1.0,
    )
    if result is None:
        status.set_text("Controller detection is unavailable in this window.")
        return
    try:
        payload = json.loads(result)
        if not payload.get("available"):
            stop_gamepad_detection(timer, state, status)
            status.set_text("This webview does not support gamepad detection.")
            return
        gamepads = payload.get("gamepads", [])
        joystick_options = _current_profile.joystick_options if _current_profile else []
        instance_by_gamepad_id: dict[str, int] = dict(
            state.get("manual_instance_by_gamepad_id", {})
        )
        gamepad_status: list[str] = []
        for gamepad in gamepads:
            gamepad_id = str(gamepad.get("id") or "Unknown controller")
            instance = instance_by_gamepad_id.get(gamepad_id)
            if instance is None:
                instance = match_gamepad_instance(gamepad_id, joystick_options)
            if instance is not None:
                instance_by_gamepad_id[gamepad_id] = instance
            profile_mapping = f"profile js{instance}" if instance is not None else "profile device unmatched"
            gamepad_status.append(
                f"{gamepad_id} (browser index {gamepad.get('index')}, "
                f"{gamepad.get('mapping') or 'non-standard'}; {profile_mapping})"
            )
        controls = controls_from_gamepads(
            gamepads,
            instance_by_gamepad_id=instance_by_gamepad_id,
        )
    except (TypeError, ValueError, KeyError) as exc:
        _logger.exception("Could not read gamepad state")
        stop_gamepad_detection(timer, state, status)
        status.set_text(f"Controller detection failed: {exc}")
        return
    events, active_controls, axis_values = update_control_events(
        controls,
        state.get("active_controls", {}),
        state.get("last_axis_values", {}),
    )
    state["active_controls"] = active_controls
    state["last_axis_values"] = axis_values
    for control, event in events:
        _record_capture_event(control, event, binding_filter, status, state)

    if not events and gamepads and not state.get("has_detected_input"):
        message = "Listening; browser sees " + "; ".join(gamepad_status) + ". Move an axis or press a button."
        if state.get("last_status") != message:
            status.set_text(message)
            state["last_status"] = message
    elif not events and not gamepads and not state.get("has_detected_input"):
        message = "Listening; the webview currently reports no connected gamepads."
        if state.get("last_status") != message:
            status.set_text(message)
            state["last_status"] = message


async def open_profile_dialog() -> None:
    if app.native.main_window:
        result = await app.native.main_window.create_file_dialog(
            allow_multiple=False,
            file_types=("XML files (*.xml)", "All files (*.*)"),
        )
        if result:
            open_profile(result[0])
            return
    show_path_entry_dialog()


def show_path_entry_dialog() -> None:
    dialog = ui.dialog()
    with dialog:
        with ui.card():
            ui.label("Open XML profile")
            path_input = ui.input("Full XML path").classes("w-full")

            def submit() -> None:
                path = (path_input.value or "").strip()
                if path:
                    open_profile(path)
                    dialog.close()

            ui.button("Open", on_click=submit)
    dialog.open()


def open_profile(path: str | Path) -> None:
    global _current_profile, _profile_browser
    try:
        profile = parse_profile_file(path)
        browser = ProfileBrowser(profile)
        _current_profile = profile
        _profile_browser = browser
        if _profile_ui_state:
            _profile_ui_state["joystick_select"].set_options(
                {str(instance): f"Joystick {instance}" for instance in _profile_joystick_instances(profile)},
                value=None,
            )
            capture_state = _profile_ui_state["capture_state"]
            capture_state["pending_control"] = None
            capture_state["manual_instance_by_gamepad_id"] = {}
            capture_state["active_controls"] = {}
            capture_state["last_axis_values"] = {}
            capture_state["has_detected_input"] = False
            _profile_ui_state["apply_capture_button"].disable()
        refresh_profile()
    except ProfileParseError as exc:
        ui.notify(str(exc), type="negative")


def clear_filters() -> None:
    state = _profile_ui_state
    if state is None:
        return
    state["binding"].set_value("")
    state["name"].set_value("")
    refresh_profile()


def refresh_profile() -> None:
    state = _profile_ui_state
    browser = _profile_browser
    if state is None or browser is None:
        return
    state["container"].clear()
    binding = state["binding"].value or ""
    name = state["name"].value or ""
    entries = browser.filter(binding_filter=binding, name_filter=name)
    state["count"].set_text(f"{len(entries)} matching binding row(s)")
    if not entries:
        with state["container"]:
            ui.label("No bindings match these filters.").classes("text-grey")
        return
    grouped = browser.grouped_entries(entries)
    filters_active = bool(binding.strip() or name.strip())
    with state["container"]:
        for category, subsections in grouped.items():
            with ui.expansion(category, value=filters_active).classes("w-full"):
                for subsection, subsection_entries in subsections.items():
                    with ui.expansion(subsection, value=filters_active).classes("w-full"):
                        with ui.element("div").classes(
                            "grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3 w-full p-2"
                        ):
                            for entry in subsection_entries:
                                details = entry.description or "No description available."
                                with ui.card().classes("w-full min-w-0"):
                                    with ui.row().classes("items-center flex-wrap gap-2"):
                                        ui.badge(entry.display_input).props("outline")
                                        action_label = ui.label(entry.action_label).classes("font-medium")
                                        action_label.tooltip(details)
                                        if entry.text_source == "fallback":
                                            ui.badge("Unreviewed").props("color=warning")
                                    ui.label(details).classes("text-body2").props(
                                        'aria-label="Action description"'
                                    )
                                    with ui.expansion("Details").classes("w-full"):
                                        ui.label(f"Action map: {entry.action_map_name or 'Unknown'}")
                                        ui.label(f"Action: {entry.action_name or 'Unknown'}")
                                        ui.label("Raw assignments:")
                                        if entry.all_rebinds:
                                            for raw_input in entry.all_rebinds:
                                                ui.label(raw_input or "(Missing input attribute)").classes(
                                                    "font-mono text-caption"
                                                )
                                        else:
                                            ui.label("(No rebind elements)").classes("font-mono text-caption")


def configure_native_backend() -> None:
    if sys.platform == "linux":
        app.native.start_args["gui"] = "qt"


configure_native_backend()


def run() -> None:
    configure_logging()
    build_ui()
    ui.run(
        native=True,
        host="127.0.0.1",
        window_size=(960, 640),
        title="StarBinder",
        reload=False,
        show=False,
    )


if __name__ == "__main__":
    run()
