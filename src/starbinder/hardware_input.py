from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


AXIS_TOKENS = ("x", "y", "z", "rotz", "slider1", "slider2")


@dataclass(frozen=True)
class DetectedControl:
    query: str | None
    input_token: str
    gamepad_id: str
    description: str
    control_type: str
    axis_value: float | None = None

    def query_for_instance(self, instance: int) -> str:
        return f"js{instance}_{self.input_token}"

    @property
    def event_key(self) -> tuple[str, str]:
        return self.gamepad_id, self.input_token

    @property
    def axis_direction(self) -> int | None:
        if self.control_type != "axis" or self.axis_value is None:
            return None
        return 1 if self.axis_value > 0 else -1


def controls_from_gamepads(
    gamepads: list[dict[str, Any]],
    *,
    instance_by_gamepad_id: dict[str, int] | None = None,
    axis_threshold: float = 0.5,
) -> list[DetectedControl]:
    """Convert active browser Gamepad API controls to partial Star Citizen searches."""
    controls: list[DetectedControl] = []
    seen: set[tuple[str, str, int]] = set()

    for gamepad in gamepads:
        gamepad_id = str(gamepad.get("id") or "Unknown controller")
        instance = (instance_by_gamepad_id or {}).get(gamepad_id)
        for index, button in enumerate(gamepad.get("buttons") or []):
            if not isinstance(button, dict):
                continue
            if not button.get("pressed") and float(button.get("value", 0.0)) < 0.8:
                continue
            query = f"js{instance}_button{index + 1}" if instance is not None else None
            key = ("button", gamepad_id, index)
            if key not in seen:
                seen.add(key)
                controls.append(DetectedControl(
                    query=query,
                    input_token=f"button{index + 1}",
                    gamepad_id=gamepad_id,
                    description=(
                        f"Joystick {instance} - Button {index + 1}"
                        if instance is not None else f"Button {index + 1}"
                    ),
                    control_type="button",
                ))

        for index, value in enumerate(gamepad.get("axes") or []):
            axis_value = float(value)
            if abs(axis_value) < axis_threshold:
                continue
            if index >= len(AXIS_TOKENS):
                continue
            token = AXIS_TOKENS[index]
            query = f"js{instance}_{token}" if instance is not None else None
            key = ("axis", gamepad_id, index)
            if key not in seen:
                seen.add(key)
                direction = "positive" if axis_value > 0 else "negative"
                controls.append(DetectedControl(
                    query=query,
                    input_token=token,
                    gamepad_id=gamepad_id,
                    description=(
                        f"Joystick {instance} - Axis {token.upper()} ({direction})"
                        if instance is not None else f"Axis {token.upper()} ({direction})"
                    ),
                    control_type="axis",
                    axis_value=axis_value,
                ))
    return controls


def update_control_events(
    current_controls: list[DetectedControl],
    previous_controls: dict[tuple[str, str], DetectedControl],
    last_axis_values: dict[tuple[str, str], float],
    *,
    axis_log_delta: float = 0.25,
) -> tuple[
    list[tuple[DetectedControl, str]],
    dict[tuple[str, str], DetectedControl],
    dict[tuple[str, str], float],
]:
    """Return control transitions and updated state, coalescing repeated poll samples."""
    current_by_key = {control.event_key: control for control in current_controls}
    events: list[tuple[DetectedControl, str]] = []
    updated_axis_values = dict(last_axis_values)

    for key, control in current_by_key.items():
        previous = previous_controls.get(key)
        if control.control_type == "button":
            if previous is None:
                events.append((control, "pressed"))
            continue

        value = control.axis_value
        if value is None:
            continue
        last_logged_value = last_axis_values.get(key)
        direction_changed = previous is not None and previous.axis_direction != control.axis_direction
        if (
            previous is None
            or direction_changed
            or last_logged_value is None
            or abs(value - last_logged_value) >= axis_log_delta
        ):
            events.append((control, "moved"))
            updated_axis_values[key] = value

    for key, previous in previous_controls.items():
        if key in current_by_key:
            continue
        if previous.control_type == "button":
            events.append((previous, "released"))
        else:
            events.append((previous, "returned to center"))
            updated_axis_values.pop(key, None)

    return events, current_by_key, updated_axis_values


def match_gamepad_instance(
    gamepad_id: str,
    joystick_options: list[dict[str, str]],
) -> int | None:
    """Match browser controller identity to a profile's explicit joystick Product metadata."""
    identifier_tokens = _device_tokens(gamepad_id)
    if not identifier_tokens:
        return None

    candidates: list[tuple[int, int]] = []
    for option in joystick_options:
        if option.get("type") != "joystick" or "Product" not in option:
            continue
        product_tokens = _device_tokens(option["Product"])
        overlap = len(identifier_tokens & product_tokens)
        if overlap >= 2:
            try:
                instance = int(option["instance"])
            except (KeyError, ValueError):
                continue
            candidates.append((overlap, instance))

    if not candidates:
        return None
    best_overlap = max(overlap for overlap, _ in candidates)
    best_instances = {instance for overlap, instance in candidates if overlap == best_overlap}
    return best_instances.pop() if len(best_instances) == 1 else None


def _device_tokens(value: str) -> set[str]:
    ignored = {
        "usb", "controller", "joystick", "gamepad", "vendor", "product", "hid",
        "sim",
    }
    return {
        token
        for token in re.findall(r"[a-z]+|\d+", value.lower())
        if token not in ignored and len(token) > 1 and not token.isdigit()
    }
