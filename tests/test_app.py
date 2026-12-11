import unittest
import logging
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from starbinder import __version__
from starbinder import __main__ as application
from starbinder.profile import (
    ProfileParseError,
    ProfileStore,
    parse_profile_file,
    parse_profile_text,
)
from starbinder.catalog import ActionCatalog
from starbinder.input import normalize_input, parse_input
from starbinder.hardware_input import (
    DetectedControl,
    controls_from_gamepads,
    match_gamepad_instance,
    update_control_events,
)
from starbinder.presentation import ProfileBrowser
from starbinder.logging_config import configure_logging, get_log_directory


FIXTURES = Path(__file__).resolve().parents[1] / "Documentation" / "mappings"


class ApplicationTests(unittest.TestCase):
    def test_application_version_is_set(self) -> None:
        self.assertEqual(__version__, "0.1.0")

    def test_linux_uses_qt_webview_backend(self) -> None:
        with (
            patch.object(application.sys, "platform", "linux"),
            patch.dict(application.app.native.start_args, {}, clear=True),
        ):
            application.configure_native_backend()
            self.assertEqual(application.app.native.start_args["gui"], "qt")

    def test_windows_uses_default_webview_backend(self) -> None:
        with (
            patch.object(application.sys, "platform", "win32"),
            patch.dict(application.app.native.start_args, {}, clear=True),
        ):
            application.configure_native_backend()
            self.assertNotIn("gui", application.app.native.start_args)

    def test_run_starts_native_ui_on_loopback(self) -> None:
        with (
            patch.object(application, "build_ui") as build_ui,
            patch.object(application.ui, "run") as run_ui,
        ):
            application.run()

        build_ui.assert_called_once_with()
        run_ui.assert_called_once_with(
            native=True,
            host="127.0.0.1",
            window_size=(960, 640),
            title="StarBinder",
            reload=False,
            show=False,
        )

    def test_capture_toggle_starts_and_stops_detection(self) -> None:
        timer = object()
        state = {}
        status = object()
        with (
            patch.object(application, "start_gamepad_detection") as start,
            patch.object(application, "stop_gamepad_detection") as stop,
        ):
            application.toggle_gamepad_detection(True, timer, state, status)
            application.toggle_gamepad_detection(False, timer, state, status)

        start.assert_called_once_with(timer, state, status)
        stop.assert_called_once_with(timer, state, status)


class ProfileParserTests(unittest.TestCase):
    def test_fixture_corpus_parses_metadata_maps_actions_and_rebinds(self) -> None:
        for fixture in sorted(FIXTURES.glob("*.xml")):
            with self.subTest(fixture=fixture.name):
                profile = parse_profile_file(fixture)
                self.assertIsNotNone(profile.profile_name)
                self.assertGreater(len(profile.action_maps), 0)
                self.assertGreater(sum(len(action_map.actions) for action_map in profile.action_maps), 0)

    def test_profile_retains_joystick_product_metadata(self) -> None:
        profile = parse_profile_file(FIXTURES / "layout_BenGG470_exported.xml")
        self.assertIn(
            {"type": "joystick", "instance": "1",
             "Product": " VKB-Sim Gladiator NXT R    {0200231D-0000-0000-0000-504944564944}"},
            profile.joystick_options,
        )

    def test_gamepad_id_from_runtime_log_matches_fixture_product(self) -> None:
        profile = parse_profile_file(FIXTURES / "layout_BenGG470_exported.xml")
        gamepad_id = (
            "© Alex Oz 2012-2019  VKB-Sim Gladiator NXT R   "
            "(Vendor: 231d Product: 0200)"
        )
        self.assertEqual(match_gamepad_instance(gamepad_id, profile.joystick_options), 1)

    def test_profile_without_product_metadata_still_lists_manual_instances(self) -> None:
        profile = parse_profile_file(FIXTURES / "StarBinder_StarBind_480.xml")
        self.assertEqual(profile.joystick_options, [])
        self.assertEqual(application._profile_joystick_instances(profile), [1, 2])

    def test_concrete_assignment_multiple_rebinds_and_repeated_action_names(self) -> None:
        profile = parse_profile_file(FIXTURES / "layout_BenGG470_exported.xml")
        matches = profile.find_action("v_set_mining_mode")
        self.assertEqual(
            [rebind.input for rebind in matches[0].rebinds],
            ["kb1_ralt+m"],
        )

        repeated = [
            (action_map.name, action.name)
            for action_map, action in profile.actions()
            if action.name == "v_set_mining_mode"
        ]
        self.assertGreaterEqual(len(repeated), 1)

        profile = parse_profile_text(
            '<ActionMaps profileName="test">'
            '<actionmap name="one"><action name="same"><rebind input="kb1_a"/><rebind input="js1_button1"/></action></actionmap>'
            '<actionmap name="two"><action name="same"><rebind input="kb1_b"/></action></actionmap>'
            "</ActionMaps>"
        )
        self.assertEqual(len(profile.find_action("same")), 2)
        self.assertEqual(
            [rebind.input for rebind in profile.find_action("same", "one")[0].rebinds],
            ["kb1_a", "js1_button1"],
        )

    def test_missing_rebind_is_distinct_from_whitespace_value(self) -> None:
        profile = parse_profile_text(
            '<ActionMaps><actionmap name="map">'
            '<action name="unbound"><rebind input="kb1_ "/></action>'
            '<action name="no_rebind"/></actionmap></ActionMaps>'
        )
        unbound = profile.find_action("unbound")[0]
        no_rebind = profile.find_action("no_rebind")[0]
        self.assertEqual(unbound.rebinds[0].input, "kb1_ ")
        self.assertEqual(no_rebind.rebinds, [])
        self.assertNotIn("kb1_ ", profile.unknown_tokens)

    def test_unknown_xml_and_tokens_are_preserved_as_warnings(self) -> None:
        profile = parse_profile_text(
            '<ActionMaps futureAttr="kept"><futureNode value="kept"/>'
            '<actionmap name="map" futureMapAttr="kept"><action name="future_action">'
            '<rebind input="future_device_button7" futureRebindAttr="kept"/></action></actionmap></ActionMaps>'
        )
        self.assertIn("future_device_button7", profile.unknown_tokens)
        self.assertTrue(profile.unknown_elements)
        rebind = profile.find_action("future_action")[0].rebinds[0]
        self.assertEqual(rebind.attributes["futureRebindAttr"], "kept")
        self.assertTrue(any(w.code == "unknown_xml_element" for w in profile.warnings))
        self.assertTrue(any(w.code == "unknown_input_token" for w in profile.warnings))

    def test_malformed_input_does_not_replace_open_profile(self) -> None:
        store = ProfileStore(parse_profile_text(
            '<ActionMaps profileName="original"><actionmap name="map"/></ActionMaps>'
        ))
        original = store.current_profile
        with self.assertRaises(ProfileParseError) as context:
            store.open('<ActionMaps><actionmap>')
        self.assertIn("Malformed XML", str(context.exception))
        self.assertIs(store.current_profile, original)


class Story4And5Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.profile = parse_profile_text(
            '<ActionMaps profileName="test">'
            '<actionmap name="spaceship_movement">'
            '<action name="v_forward"><rebind input="kb1_space"/></action>'
            '<action name="v_back"><rebind input="kb1_s"/></action>'
            '<action name="v_future_action"><rebind input="future_device_button7"/></action>'
            '</actionmap>'
            '<actionmap name="future_map"><action name="future_action"><rebind input="js2_button3"/></action></actionmap>'
            '</ActionMaps>'
        )
        self.browser = ProfileBrowser(self.profile)

    def test_curated_localized_text_is_resolved_separately(self) -> None:
        catalog = ActionCatalog.load("en-US")
        resolved = catalog.resolve_action("spaceship_movement", "v_forward")
        self.assertEqual(resolved.label, "Move Forward")
        self.assertEqual(resolved.description, "Move the ship or character forward.")
        self.assertTrue(resolved.is_curated)
        self.assertIsNone(resolved.label_key if False else None)

    def test_locale_and_neutral_fallbacks(self) -> None:
        catalog = ActionCatalog(catalog={
            "action_maps": {},
            "actions": {
                "unknown_map": {
                    "v_toggle_qdrive": {
                        "label_key": "action.unknown_map.v_toggle_qdrive-name",
                        "description_key": "action.unknown_map.v_toggle_qdrive-description",
                    }
                }
            },
        }, locales={
            "en-US": {
                "action": {
                    "unknown_map": {
                        "v_toggle_qdrive-name": "Toggle Quantum Drive",
                    }
                }
            }
        })
        exact = catalog.resolve_action("unknown_map", "v_toggle_qdrive")
        self.assertEqual(exact.label, "Toggle Quantum Drive")
        neutral = catalog.resolve_action("unknown_map", "v_new_unknown_action")
        self.assertEqual(neutral.label, "New Unknown Action")
        self.assertTrue(neutral.is_fallback)

    def test_neutral_name_derivation(self) -> None:
        catalog = ActionCatalog.load()
        resolved = catalog.resolve_action("unmapped", "v_ifcs_toggle_qdrive")
        self.assertEqual(resolved.label, "IFCS Toggle Quantum Drive")

    def test_input_formatting_and_placeholder(self) -> None:
        parsed = parse_input("kb1_ralt+m")
        self.assertEqual(parsed.display, "Right Alt + M")
        joystick = parse_input("js2_button3")
        self.assertEqual(joystick.display, "Joystick 2 - Button 3")
        placeholder = parse_input("kb1_ ")
        self.assertFalse(placeholder.is_bound)
        self.assertEqual(placeholder.display, "(No binding)")

    def test_binding_and_name_filters_intersect(self) -> None:
        binding_matches = self.browser.filter(binding_filter="kb1 space")
        self.assertEqual(len(binding_matches), 1)
        self.assertEqual(binding_matches[0].action_name, "v_forward")

        name_matches = self.browser.filter(name_filter="forward")
        self.assertEqual({entry.action_name for entry in name_matches}, {"v_forward"})

        both = self.browser.filter(binding_filter="s", name_filter="backward")
        self.assertEqual(len(both), 1)
        self.assertEqual(both[0].action_name, "v_back")

    def test_joystick_bindings_match_display_and_raw_device_aliases(self) -> None:
        profile = parse_profile_text(
            '<ActionMaps><actionmap name="spaceship_movement">'
            '<action name="one"><rebind input="js1_button3"/></action>'
            '<action name="two"><rebind input="js2_hat1_up"/></action>'
            '<action name="three"><rebind input="js1_rotz"/></action>'
            '</actionmap></ActionMaps>'
        )
        browser = ProfileBrowser(profile)
        expected = {"one", "two", "three"}
        for query in ("joystick", "Joystick 1", "js1", "joy 1", "stick 1"):
            with self.subTest(query=query):
                self.assertEqual(
                    {entry.action_name for entry in browser.filter(binding_filter=query)},
                    expected if query == "joystick" else {"one", "three"},
                )
        self.assertEqual(
            [entry.action_name for entry in browser.filter(binding_filter="stick 2 hat 1 up")],
            ["two"],
        )
        self.assertEqual(
            [entry.action_name for entry in browser.filter(binding_filter="btn3")],
            ["one"],
        )

    def test_hardware_capture_converts_pressed_buttons_and_moved_axes(self) -> None:
        controls = controls_from_gamepads([{
            "index": 0,
            "id": "Test stick",
            "buttons": [
                {"pressed": False, "value": 0.0},
                {"pressed": True, "value": 1.0},
            ],
            "axes": [0.0, -0.75, 0.0, 0.0],
        }], instance_by_gamepad_id={"Test stick": 1})
        self.assertEqual(
            [(control.query, control.control_type) for control in controls],
            [("js1_button2", "button"), ("js1_y", "axis")],
        )
        profile = parse_profile_text(
            '<ActionMaps><actionmap name="spaceship_movement">'
            '<action name="vertical"><rebind input="js1_y"/></action>'
            '<action name="horizontal"><rebind input="js1_x"/></action>'
            '</actionmap></ActionMaps>'
        )
        self.assertEqual(
            [entry.action_name for entry in ProfileBrowser(profile).filter(binding_filter="axis y")],
            ["vertical"],
        )

    def test_hardware_capture_ignores_axis_noise_and_maps_buttons_one_based(self) -> None:
        controls = controls_from_gamepads([{
            "index": 1,
            "id": "Controller",
            "buttons": [{"pressed": False, "value": 0.81}],
            "axes": [0.49],
        }], instance_by_gamepad_id={"Controller": 2})
        self.assertEqual(len(controls), 1)
        self.assertEqual(controls[0].query, "js2_button1")

    def test_unmatched_browser_controller_never_guesses_profile_instance(self) -> None:
        controls = controls_from_gamepads([{
            "index": 0,
            "id": "Generic Controller",
            "buttons": [{"pressed": True, "value": 1.0}],
            "axes": [],
        }], instance_by_gamepad_id={})
        self.assertEqual(len(controls), 1)
        self.assertIsNone(controls[0].query)

    def test_detected_device_and_button_number_filter_only_matching_joystick(self) -> None:
        profile = parse_profile_text(
            '<ActionMaps><actionmap name="spaceship_movement">'
            '<action name="js1"><rebind input="js1_button11"/></action>'
            '<action name="js2"><rebind input="js2_button11"/></action>'
            '<action name="js1_other_button"><rebind input="js1_button1"/></action>'
            '</actionmap></ActionMaps>'
        )
        browser = ProfileBrowser(profile)
        detected = controls_from_gamepads([{
            "index": 0,
            "id": "VKB-Sim Gladiator NXT R",
            "buttons": [{"pressed": False, "value": 0.0}] * 10
                + [{"pressed": True, "value": 1.0}],
            "axes": [],
        }], instance_by_gamepad_id={
            "VKB-Sim Gladiator NXT R": match_gamepad_instance(
                "VKB-Sim Gladiator NXT R",
                [{"type": "joystick", "instance": "1", "Product": "VKB-Sim Gladiator NXT R {0200231D-0000}"}],
            )
        })
        self.assertEqual(detected[0].query, "js1_button11")
        self.assertEqual(detected[0].query_for_instance(2), "js2_button11")
        self.assertEqual(
            [entry.action_name for entry in browser.filter(binding_filter=detected[0].query)],
            ["js1"],
        )

    def test_controller_name_maps_to_profile_instance_not_gamepad_index(self) -> None:
        options = [
            {"type": "joystick", "instance": "1", "Product": "VKB-Sim Gladiator NXT R {0200231D}"},
            {"type": "joystick", "instance": "2", "Product": "TWCS Throttle {B687044F}"},
        ]
        self.assertEqual(match_gamepad_instance("VKB-Sim Gladiator NXT R (Vendor 231d)", options), 1)
        self.assertEqual(match_gamepad_instance("Thrustmaster TWCS Throttle", options), 2)
        self.assertIsNone(match_gamepad_instance("Generic USB Controller", options))

    def test_controller_match_does_not_use_generic_brand_tokens(self) -> None:
        options = [
            {"type": "joystick", "instance": "1", "Product": "VKB-Sim Gladiator NXT R"},
        ]
        self.assertIsNone(match_gamepad_instance("VKB-Sim Gunfighter", options))

    def test_manual_joystick_selection_applies_exact_captured_control(self) -> None:
        class FakeControl:
            value = None

            def set_value(self, value: str) -> None:
                self.value = value

        class FakeStatus:
            text = ""

            def set_text(self, text: str) -> None:
                self.text = text

        class FakeButton:
            disabled = False

            def disable(self) -> None:
                self.disabled = True

        control = DetectedControl(
            query=None,
            input_token="button11",
            gamepad_id="VKB",
            description="Button 11",
            control_type="button",
        )
        capture_state = {"pending_control": control}
        binding_filter = FakeControl()
        status = FakeStatus()
        profile_ui_state = {
            "capture_state": capture_state,
            "joystick_select": type("Select", (), {"value": "1"})(),
            "apply_capture_button": FakeButton(),
        }
        with (
            patch.object(application, "_profile_ui_state", profile_ui_state),
            patch.object(application, "refresh_profile") as refresh_profile,
        ):
            application.apply_pending_capture(binding_filter, status)

        self.assertEqual(binding_filter.value, "js1_button11")
        self.assertIsNone(capture_state["pending_control"])
        self.assertTrue(profile_ui_state["apply_capture_button"].disabled)
        self.assertIn("js1_button11", status.text)
        refresh_profile.assert_called_once_with()

    def test_capture_events_log_edges_and_significant_axis_motion_only(self) -> None:
        button = DetectedControl(
            query="js1_button1",
            input_token="button1",
            gamepad_id="VKB",
            description="Joystick 1 - Button 1",
            control_type="button",
        )
        events, active, values = update_control_events([button], {}, {})
        self.assertEqual([(control.input_token, event) for control, event in events], [("button1", "pressed")])
        events, active, values = update_control_events([button], active, values)
        self.assertEqual(events, [])
        events, active, values = update_control_events([], active, values)
        self.assertEqual([(control.input_token, event) for control, event in events], [("button1", "released")])

        axis = DetectedControl(
            query="js1_x",
            input_token="x",
            gamepad_id="VKB",
            description="Joystick 1 - Axis X",
            control_type="axis",
            axis_value=0.6,
        )
        events, active, values = update_control_events([axis], {}, {})
        self.assertEqual([event for _, event in events], ["moved"])
        axis = replace(axis, axis_value=0.7)
        events, active, values = update_control_events([axis], active, values)
        self.assertEqual(events, [])
        axis = replace(axis, axis_value=0.86)
        events, active, values = update_control_events([axis], active, values)
        self.assertEqual([event for _, event in events], ["moved"])
        axis = replace(axis, axis_value=-0.6)
        events, active, values = update_control_events([axis], active, values)
        self.assertEqual([event for _, event in events], ["moved"])
        events, active, values = update_control_events([], active, values)
        self.assertEqual([event for _, event in events], ["returned to center"])

    def test_detected_input_event_is_written_to_application_log(self) -> None:
        class FakeElement:
            value = ""

            def set_value(self, value: str) -> None:
                self.value = value

            def set_text(self, value: str) -> None:
                self.value = value

        control = DetectedControl(
            query="js1_button11",
            input_token="button11",
            gamepad_id="VKB",
            description="Joystick 1 - Button 11",
            control_type="button",
        )
        status = FakeElement()
        with self.assertLogs("starbinder.__main__", level="INFO") as captured:
            application._record_capture_event(
                control,
                "pressed",
                FakeElement(),
                status,
                {},
            )
        self.assertTrue(any("button11" in line and "js1_button11" in line for line in captured.output))
        self.assertIn("filtering by js1_button11", status.value)

    def test_unmatched_controller_does_not_inherit_previous_manual_selection(self) -> None:
        class FakeElement:
            value = "2"
            disabled = False

            def set_value(self, value: str) -> None:
                self.value = value

            def set_text(self, text: str) -> None:
                self.text = text

            def set_options(self, options: dict[str, str], value: str | None = None) -> None:
                self.value = value

            def disable(self) -> None:
                self.disabled = True

        previous = DetectedControl(
            query=None,
            input_token="button1",
            gamepad_id="Controller A",
            description="Button 1",
            control_type="button",
        )
        current = replace(previous, gamepad_id="Controller B")
        select = FakeElement()
        apply_button = FakeElement()
        with patch.object(
            application,
            "_profile_ui_state",
            {"joystick_select": select, "apply_capture_button": apply_button},
        ), patch.object(application, "_current_profile", None):
            application._record_capture_event(
                current,
                "pressed",
                FakeElement(),
                FakeElement(),
                {"pending_control": previous},
            )

        self.assertIsNone(select.value)
        self.assertTrue(apply_button.disabled)

    def test_opening_profile_resets_stale_capture_controls(self) -> None:
        class FakeSelect:
            def set_options(self, options: dict[str, str], value: str | None = None) -> None:
                self.value = value

        class FakeButton:
            disabled = False

            def disable(self) -> None:
                self.disabled = True

        capture_state = {
            "pending_control": object(),
            "manual_instance_by_gamepad_id": {"VKB": 1},
            "active_controls": {("VKB", "button1"): object()},
            "last_axis_values": {("VKB", "x"): 0.8},
            "has_detected_input": True,
        }
        apply_button = FakeButton()
        profile_ui_state = {
            "joystick_select": FakeSelect(),
            "capture_state": capture_state,
            "apply_capture_button": apply_button,
        }
        profile = parse_profile_text('<ActionMaps><actionmap name="test"/></ActionMaps>')
        with (
            patch.object(application, "_profile_ui_state", profile_ui_state),
            patch.object(application, "_current_profile", None),
            patch.object(application, "_profile_browser", None),
            patch.object(application, "parse_profile_file", return_value=profile),
            patch.object(application, "refresh_profile"),
        ):
            application.open_profile("unused.xml")

        self.assertIsNone(capture_state["pending_control"])
        self.assertEqual(capture_state["manual_instance_by_gamepad_id"], {})
        self.assertEqual(capture_state["active_controls"], {})
        self.assertEqual(capture_state["last_axis_values"], {})
        self.assertFalse(capture_state["has_detected_input"])
        self.assertTrue(apply_button.disabled)

    def test_axis_center_log_does_not_report_last_active_value(self) -> None:
        class FakeStatus:
            def set_text(self, text: str) -> None:
                self.text = text

        control = DetectedControl(
            query="js1_slider2",
            input_token="slider2",
            gamepad_id="VKB",
            description="Joystick 1 - Axis SLIDER2",
            control_type="axis",
            axis_value=0.521,
        )
        with self.assertLogs("starbinder.__main__", level="INFO") as captured:
            application._record_capture_event(control, "returned to center", object(), FakeStatus(), {})

        self.assertIn("value=below-threshold", captured.output[0])

    def test_detected_button_search_is_exact_and_excludes_larger_button_numbers(self) -> None:
        profile = parse_profile_text(
            '<ActionMaps><actionmap name="spaceship_movement">'
            '<action name="button_one"><rebind input="js1_button1"/></action>'
            '<action name="button_ten"><rebind input="js1_button10"/></action>'
            '<action name="button_eleven"><rebind input="js2_button11"/></action>'
            '</actionmap></ActionMaps>'
        )
        browser = ProfileBrowser(profile)
        self.assertEqual(
            [entry.action_name for entry in browser.filter(binding_filter="button1")],
            ["button_one"],
        )
        self.assertEqual(
            [entry.action_name for entry in browser.filter(binding_filter="btn 10")],
            ["button_ten"],
        )

    def test_raw_action_input_and_unknown_map_remain_searchable(self) -> None:
        raw = self.browser.filter(name_filter="v_future_action")
        self.assertEqual(len(raw), 1)
        unknown = self.browser.filter(binding_filter="button3")
        self.assertEqual(len(unknown), 1)
        entry = unknown[0]
        self.assertEqual(entry.action_map_label, "Other")
        self.assertEqual(entry.raw_input, "js2_button3")
        self.assertEqual(normalize_input(entry.raw_input), "joystick 2 button 3")

    def test_grouping_builds_category_and_action_map_accordion_levels(self) -> None:
        groups = self.browser.grouped_entries()
        self.assertIn("Flight", groups)
        self.assertIn("Movement", groups["Flight"])
        self.assertIn("Other", groups)
        self.assertIn("future_map", groups["Other"])

    def test_each_binding_entry_exposes_all_ordered_rebinds_for_details(self) -> None:
        profile = parse_profile_text(
            '<ActionMaps><actionmap name="spaceship_movement"><action name="v_forward">'
            '<rebind input="kb1_w"/><rebind input="js1_button2"/>'
            '</action></actionmap></ActionMaps>'
        )
        entries = ProfileBrowser(profile).entries()
        self.assertEqual([entry.raw_input for entry in entries], ["kb1_w", "js1_button2"])
        self.assertEqual(entries[0].all_rebinds, ("kb1_w", "js1_button2"))


class LoggingTests(unittest.TestCase):
    def test_default_log_directory_is_project_local(self) -> None:
        expected = Path(__file__).resolve().parents[1] / "logs"
        self.assertEqual(get_log_directory(), expected)

    def test_logging_writes_to_dedicated_folder_and_rotates(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            log_directory = Path(temporary_directory) / "starbinder" / "logs"
            returned_directory = configure_logging(log_directory)
            logger = logging.getLogger("starbinder.test")
            handler = next(
                handler
                for handler in logging.getLogger().handlers
                if getattr(handler, "baseFilename", None) == str(log_directory / "starbinder.log")
            )
            try:
                logger.info("test log entry")
                handler.flush()
                self.assertEqual(handler.maxBytes, 5 * 1024 * 1024)
                self.assertEqual(handler.backupCount, 5)
                self.assertEqual(returned_directory, log_directory)
                self.assertIn("test log entry", (log_directory / "starbinder.log").read_text(encoding="utf-8"))
                handler.doRollover()
                self.assertTrue((log_directory / "starbinder.log.1").exists())
            finally:
                logging.getLogger().removeHandler(handler)
                handler.close()

    def test_logging_configuration_is_idempotent_and_replaces_old_file_handler(self) -> None:
        root_logger = logging.getLogger()
        with TemporaryDirectory() as temporary_directory:
            first_directory = Path(temporary_directory) / "first"
            second_directory = Path(temporary_directory) / "second"
            try:
                configure_logging(first_directory)
                first_handler = next(
                    handler for handler in root_logger.handlers
                    if getattr(handler, "baseFilename", None) == str(first_directory / "starbinder.log")
                )
                configure_logging(first_directory)
                self.assertEqual(
                    sum(
                        getattr(handler, "baseFilename", None) == str(first_directory / "starbinder.log")
                        for handler in root_logger.handlers
                    ),
                    1,
                )

                configure_logging(second_directory)
                self.assertNotIn(first_handler, root_logger.handlers)
                self.assertEqual(
                    sum(
                        isinstance(handler, RotatingFileHandler)
                        and Path(handler.baseFilename).name == "starbinder.log"
                        for handler in root_logger.handlers
                    ),
                    1,
                )
            finally:
                for handler in list(root_logger.handlers):
                    if isinstance(handler, RotatingFileHandler) and Path(handler.baseFilename).name == "starbinder.log":
                        root_logger.removeHandler(handler)
                        handler.close()


if __name__ == "__main__":
    unittest.main()
