"""Offline tests for the ruida-pa driver (no hardware / mock required)."""

import importlib.util
import os
import sys
import tempfile
import unittest
from test import bootstrap


def _gui_tests_available():
    """True when wxPython is importable and a display exists (Linux)."""
    if importlib.util.find_spec("wx") is None:
        return False
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        return False
    return True


_GUI_AVAILABLE = _gui_tests_available()


class FakeChannel:
    """Records messages written to a named channel on a FakeService."""

    def __init__(self, service, name):
        self.service = service
        self.name = name

    def __call__(self, message=None):
        self.service.messages.append((self.name, message))

    def watch(self, fn):
        pass

    def unwatch(self, fn):
        pass


class FakeService:
    """Minimal stand-in for a RuidaPADevice for adapter/driver unit tests."""

    driver_mode = "direct"
    connection_mode = "auto"
    network_protocol = "udp"
    network_host = ""
    usb_device = ""
    rpc_host = "127.0.0.1"
    rpc_port = 18812
    rpc_token = ""
    rpc_timeout = 30.0
    magic = 0x88
    enable_power_scaling = False
    power_floor = 8.0
    default_power = 20.0
    interpolate = 500
    label = "ruida_pa"
    safe_label = "ruida_pa"
    connected = False

    def __init__(self):
        self.messages = []
        self.signals = []

    def channel(self, name):
        return FakeChannel(self, name)

    def signal(self, *args, **kwargs):
        self.signals.append(args)

    # Config-backed lookup shared by RuidaPADriver and MKAdapter: return the
    # value stored under ``key`` (tests configure attributes such as
    # home_corner), falling back to ``default``. ``current`` is the reported
    # machine position.
    def setting(self, typ, key, default=None):
        return getattr(self, key, default)

    @property
    def current(self):
        return (0.0, 0.0)


class FakeCut:
    """A minimal cut object exposing start/end/settings."""

    def __init__(self, x, y, settings=None):
        self.start = (0.0, 0.0)
        self.end = (x, y)
        self.settings = settings or {}


class StrictDriver:
    """Driver enforcing the ruida-pa server contract: connect before listeners."""

    def __init__(self):
        self.connected = False
        self.order = []

    def connect(self, **kwargs):
        self.connected = True
        self.order.append("connect")
        return True

    def register_status_listener(self, listener):
        self.order.append("reg_status")

    def register_error_listener(self, listener):
        self.order.append("reg_error")

    def register_reply_listener(self, listener):
        self.order.append("reg_reply")

    def unregister_status_listener(self, listener):
        self.order.append("unreg_status")

    def unregister_error_listener(self, listener):
        self.order.append("unreg_error")

    def unregister_reply_listener(self, listener):
        self.order.append("unreg_reply")

    def disconnect(self):
        self.order.append("disconnect")

    def close(self):
        self.order.append("close")


class FakeStatusDriver:
    """Minimal driver stand-in exposing an empty ``current_status`` snapshot.

    Sufficient for status tests that only need ``_driver`` to exist (e.g.
    ``driver_exists`` / ``connected_status()`` assertions).
    """

    current_status = {}


class RecordingDriver:
    """Records coordinate-bearing calls made through the adapter."""

    def __init__(self):
        self.calls = []

    def cut_xy_to(self, x, y):
        self.calls.append(("cut_xy_to", x, y))

    def move_xy_to(self, x, y):
        self.calls.append(("move_xy_to", x, y))

    def jog_xy_to(self, x, y):
        self.calls.append(("jog_xy_to", x, y))

    def jog_xy_rel(self, dx, dy):
        self.calls.append(("jog_xy_rel", dx, dy))


class RecordingAdapter:
    """Records MKAdapter authoring/gluescript calls made by the driver.

    Mirrors the real MKAdapter authoring API (write_header/write_settings/
    write_tail and the low-level cut_speed/power_range/mark/jump calls) so
    RuidaPADriver can be exercised without hardware or the ruida-pa package.
    """

    def __init__(self, service):
        self.service = service
        self.calls = []
        self.job_running = False

    def _rec(self, name, *args):
        self.calls.append((name, args))

    # MKAdapter authoring API (called by RuidaPADriver.plot_start)
    def write_header(self, queue):
        label = getattr(self.service, "label", "RuidaPA")
        self._rec("declare_job", label, "MACHINE")
        self._rec("set_power_scaling_enabled", self.service.enable_power_scaling)
        if self.service.enable_power_scaling:
            self._rec("set_power_floor", self.service.power_floor)

    def write_settings(self, settings, raster=False):
        part = settings.get("part", 0)
        layer = int(part) + 1
        label = settings.get("desc") or f"Layer {layer}"
        color = settings.get("color") or "#000000"
        mode = "IMAGE" if raster else "VECTOR"
        speed = settings.get("speed", 100.0)
        if speed <= 0:
            speed = 100.0
        frequency = settings.get("frequency", 20.0)
        power = settings.get("power", self.service.default_power * 10.0) / 10.0
        self._rec(
            "declare_layer", label, color, mode, "NONE", speed, frequency, power, power
        )
        coolant = settings.get("coolant", 0)
        if coolant == 1:
            self._rec("air_assist_on")
        elif coolant == 2:
            self._rec("air_assist_off")

    def write_tail(self):
        self._rec("end_job")
        self._rec("stage_gluescript")
        self._rec("run_job")

    # Low-level gluescript calls
    def cut_speed(self, speed):
        self._rec("cut_speed", speed)

    def power_range(self, lo, hi):
        self._rec("power_range", lo, hi)

    def mark(self, x, y):
        self._rec("cut_xy_to", x / 1000.0, y / 1000.0)

    def jump(self, x, y):
        self._rec("move_xy_to", x / 1000.0, y / 1000.0)

    def add_delay(self, ms):
        self._rec("add_delay", ms)

    def pierce(self, ms):
        self._rec("pierce", ms)


class TestMockAdapter(unittest.TestCase):
    def setUp(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        self.service = FakeService()
        self.adapter = MKAdapter(self.service)

    def test_01_start_args_auto(self):
        self.service.connection_mode = "auto"
        self.assertEqual(self.adapter.resolve_start_args(), (None, None, "udp"))

    def test_02_start_args_network(self):
        self.service.connection_mode = "network"
        self.service.network_host = "192.168.1.100"
        self.service.network_protocol = "tcp"
        self.assertEqual(
            self.adapter.resolve_start_args(), ("192.168.1.100", None, "tcp")
        )

    def test_03_start_args_usb(self):
        self.service.connection_mode = "usb"
        self.service.usb_device = "0403:6001"
        self.assertEqual(self.adapter.resolve_start_args(), (None, "0403:6001", "udp"))

    def test_04_rpc_driver_timeout(self):
        from unittest import mock

        from meerk40t.ruida_pa.mk_adapter import MKAdapter, RpcRdDriver

        def fake_init(
            self,
            svc=None,
            *,
            host="127.0.0.1",
            port=18812,
            token=None,
            config=None,
            timeout=5,
        ):
            self._timeout = timeout

        self.service.driver_mode = "rpc"
        adapter = MKAdapter(self.service)
        with mock.patch.object(RpcRdDriver, "__init__", fake_init):
            driver = adapter._make_driver()
        self.assertIsInstance(driver, RpcRdDriver)
        self.assertEqual(driver._timeout, 30.0)

    def test_05_power_scaling_emitted(self):
        self.service.enable_power_scaling = True
        self.service.power_floor = 8.0
        self.adapter.write_header([])
        transcript = self.adapter._driver.gluescript
        self.assertTrue(
            any(line.startswith("set_power_scaling_enabled") for line in transcript)
        )
        self.assertEqual(self.adapter._driver.power_floor, 8.0)

    def test_05b_power_scaling_disabled_emitted(self):
        self.service.enable_power_scaling = False
        self.adapter.write_header([])
        transcript = self.adapter._driver.gluescript
        self.assertTrue(
            any("set_power_scaling_enabled(False)" in line for line in transcript)
        )

    def test_10_register_before_start(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        self.service.driver_mode = "rpc"
        adapter = MKAdapter(self.service)
        strict = StrictDriver()
        adapter._make_driver = lambda: strict
        result = adapter.start()
        self.assertTrue(result)
        self.assertEqual(
            strict.order, ["reg_status", "reg_error", "reg_reply", "connect"]
        )

    def test_10_close_stops_before_deregister(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        adapter = MKAdapter(self.service)
        strict = StrictDriver()
        adapter._make_driver = lambda: strict
        adapter.open()
        strict.order = []
        adapter.close()
        self.assertEqual(
            strict.order,
            ["disconnect", "unreg_status", "unreg_error", "unreg_reply", "close"],
        )
        self.assertIsNone(adapter._driver)
        self.assertFalse(adapter.connected)

    def test_10_open_rebuilds_driver(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        adapter = MKAdapter(self.service)
        drivers = []

        def factory():
            strict = StrictDriver()
            drivers.append(strict)
            return strict

        adapter._make_driver = factory
        adapter.open()
        first = adapter._driver
        adapter.open()
        second = adapter._driver
        self.assertIsNot(first, second)
        self.assertEqual(len(drivers), 2)
        self.assertIn("disconnect", first.order)
        self.assertIn("close", first.order)
        self.assertEqual(second.order[-1], "connect")

    def test_10_start_reuses_existing_driver(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        adapter = MKAdapter(self.service)
        drivers = []

        def factory():
            strict = StrictDriver()
            drivers.append(strict)
            return strict

        adapter._make_driver = factory
        adapter.open()
        first = adapter._driver
        adapter.start()
        self.assertIs(adapter._driver, first)
        self.assertEqual(len(drivers), 1)
        self.assertEqual(first.order.count("connect"), 2)

    def test_11_status_words_emitted(self):
        self.adapter._driver = FakeStatusDriver()
        self.adapter._handle_status_event("TRANSPORT_UDP")
        self.adapter._handle_status_event("CONNECTED")
        self.assertTrue(self.adapter.connected)
        self.assertEqual(self.adapter.connected_status(), "Connected (UDP)")
        self.adapter._handle_status_event("DISCONNECTED")
        self.assertFalse(self.adapter.connected)
        self.adapter._handle_status_dict({"MACHINE_STATUS_JOB_RUNNING": True})
        self.adapter._handle_status_dict({"MACHINE_STATUS_JOB_RUNNING": True})
        self.adapter._handle_status_dict({"MACHINE_STATUS_JOB_RUNNING": False})
        recorded = [m[1] for m in self.service.messages]
        self.assertIn("Connected (UDP)", recorded)
        self.assertIn("Disconnected", recorded)
        self.assertEqual(recorded.count("Busy"), 1)
        self.assertEqual(recorded.count("Idle"), 1)
        self.assertIn(("pipe;usb_status", "Connected (UDP)"), self.service.signals)

    def test_12_transport_event_sets_interface(self):
        self.adapter._driver = FakeStatusDriver()
        self.adapter._handle_status_event("TRANSPORT_USB")
        # Transport events set the interface type but do NOT indicate a
        # connection is active — connected status remains "Disconnected"
        # until a CONNECTED event arrives.
        self.assertFalse(self.adapter.connected)
        self.assertEqual(self.adapter.transport_type, "usb")
        self.assertEqual(self.adapter.connected_status(), "Disconnected")

    def test_12_transport_event_followed_by_connected(self):
        """A transport event sets the interface; CONNECTED then shows it."""
        self.adapter._driver = FakeStatusDriver()
        self.adapter._handle_status_event("TRANSPORT_USB")
        self.assertFalse(self.adapter.connected)
        self.adapter._handle_status_event("CONNECTED")
        self.assertTrue(self.adapter.connected)
        self.assertEqual(self.adapter.connected_status(), "Connected (USB)")

    def test_12_transport_from_current_status(self):
        class FakeDriver:
            current_status = {"TRANSPORT": "TRANSPORT_TCP"}

        self.adapter._driver = FakeDriver()
        self.adapter._handle_status_event("CONNECTED")
        self.assertEqual(self.adapter.connected_status(), "Connected (TCP)")

    def test_12_interface_fallback_from_settings(self):
        # _interface_label no longer guesses from service settings when
        # transport is unknown — it returns "UNKNOWN" instead.
        self.assertEqual(self.adapter._interface_label(), "UNKNOWN")
        self.service.connection_mode = "usb"
        self.assertEqual(self.adapter._interface_label(), "UNKNOWN")

    def test_13_disabled_initial_state(self):
        # No driver constructed → "Disabled"; once constructed → "Disconnected".
        self.assertFalse(self.adapter.driver_exists)
        self.assertEqual(self.adapter.connected_status(), "Disabled")
        self.adapter._driver = FakeStatusDriver()
        self.assertTrue(self.adapter.driver_exists)
        self.assertEqual(self.adapter.connected_status(), "Disconnected")

    def test_14_tearing_down_suppresses_status(self):
        # Teardown suppresses the driver's terminal DISCONNECTED event so a
        # stale "Disconnected" status cannot repaint the controller state.
        self.adapter._driver = FakeStatusDriver()
        self.adapter._handle_status_event("CONNECTED")
        self.assertTrue(self.adapter.connected)
        self.adapter._tearing_down = True
        self.adapter._handle_status_event("DISCONNECTED")
        self.assertTrue(self.adapter.connected)
        self.assertNotIn(("ruida_pa/events", "Disconnected"), self.service.messages)
        self.assertNotIn(("pipe;usb_status", "Disconnected"), self.service.signals)

    def test_06_pierce_and_add_delay(self):
        self.adapter.write_header([])
        self.adapter.write_settings(
            {"part": 0, "power": 1000.0, "speed": 40.0, "color": 0}, raster=False
        )
        self.adapter.pierce(100.0)
        self.adapter.add_delay(5.0)
        self.adapter._driver.end_job()
        self.adapter._driver.stage_gluescript()
        script = self.adapter._driver.rpascript
        self.assertIn("CUT_PIERCE 100.000mS", script)
        self.assertIn("ADD_CUT_DELAY 5.000mS", script)

    def test_07_scan_rows(self):
        self.adapter.write_header([])
        self.adapter.write_settings(
            {
                "part": 0,
                "power": 1000.0,
                "speed": 100.0,
                "color": 0,
                "raster_step_x": 100,
                "raster_step_y": 100,
            },
            raster=True,
        )
        self.adapter._driver.scan_rows(
            [[50.0, 50.0]], (10.0, 10.0), (0.1, 0.1), True, True
        )
        self.adapter._driver.end_job()
        self.adapter._driver.stage_gluescript()
        script = self.adapter._driver.rpascript
        self.assertTrue(any(line.startswith("CUT_") for line in script))

    def test_08_rd_export(self):
        from meerk40t.ruida_pa.device import RuidaPADevice

        cut = FakeCut(
            50000.0,
            75000.0,
            settings={"part": 0, "power": 1000.0, "speed": 40.0, "color": 0},
        )
        script = self.adapter.stage_script([cut])
        self.assertTrue(script)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "test.rd")
            RuidaPADevice._write_rd(out, script, 0x88)
            self.assertTrue(os.path.exists(out))
            with open(out, "rb") as f:
                data = f.read()
            self.assertTrue(data.startswith(b"RDWORKV"))
            self.assertTrue(len(data) > 8)

    def test_09_stage_script_does_not_run_job(self):
        from unittest import mock

        from meerk40t.ruida_pa import mk_adapter

        cut = FakeCut(
            50000.0,
            75000.0,
            settings={"part": 0, "power": 1000.0, "speed": 40.0, "color": 0},
        )
        with mock.patch.object(mk_adapter.RdDriver, "run_job") as run_job:
            self.adapter.stage_script([cut])
            run_job.assert_not_called()

    def test_09_stage_script_interpolates_quad(self):
        from meerk40t.core.cutcode.quadcut import QuadCut

        cut = QuadCut(
            (0, 0),
            (5000, 5000),
            (10000, 0),
            settings={"part": 0, "power": 1000.0, "speed": 40.0, "color": 0},
        )
        script = self.adapter.stage_script([cut])
        cuts = [line for line in script if line.startswith("CUT_")]
        # A curved cut must be emitted as multiple interpolated cut segments.
        self.assertGreater(len(cuts), 1)


class TestOverscanMapping(unittest.TestCase):
    """Raster overscan mode selection in MKAdapter._overscan_for()."""

    def setUp(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        self.MKAdapter = MKAdapter
        self.service = FakeService()
        self.adapter = MKAdapter(self.service)

    def _stage(self, settings, raster=True):
        self.adapter.write_header([])
        self.adapter.write_settings(settings, raster=raster)
        self.adapter._driver.end_job()
        self.adapter._driver.stage_gluescript()
        return self.adapter._driver.rpascript

    def test_overscan_for_horizontal_bidirectional(self):
        settings = {"raster_step_x": 0, "raster_step_y": 3.0, "bidirectional": True}
        self.assertEqual(
            self.MKAdapter._overscan_for(settings, raster=True), "X_BI"
        )

    def test_overscan_for_horizontal_unidirectional(self):
        settings = {"raster_step_x": 0, "raster_step_y": 3.0, "bidirectional": False}
        self.assertEqual(self.MKAdapter._overscan_for(settings, raster=True), "X")

    def test_overscan_for_vertical_bidirectional(self):
        settings = {"raster_step_x": 3.0, "raster_step_y": 0, "bidirectional": True}
        self.assertEqual(
            self.MKAdapter._overscan_for(settings, raster=True), "Y_BI"
        )

    def test_overscan_for_vertical_unidirectional(self):
        settings = {"raster_step_x": 3.0, "raster_step_y": 0, "bidirectional": False}
        self.assertEqual(self.MKAdapter._overscan_for(settings, raster=True), "Y")

    def test_overscan_for_mixed_axes(self):
        settings = {"raster_step_x": 3.0, "raster_step_y": 3.0, "bidirectional": True}
        self.assertEqual(self.MKAdapter._overscan_for(settings, raster=True), "NONE")

    def test_overscan_for_missing_steps(self):
        self.assertEqual(
            self.MKAdapter._overscan_for({"bidirectional": True}, raster=True),
            "NONE",
        )

    def test_overscan_for_vector(self):
        settings = {"raster_step_x": 3.0, "raster_step_y": 0, "bidirectional": True}
        self.assertEqual(
            self.MKAdapter._overscan_for(settings, raster=False), "NONE"
        )

    def test_overscan_for_bidirectional_default(self):
        self.assertEqual(
            self.MKAdapter._overscan_for({"raster_step_y": 3.0}, raster=True),
            "X_BI",
        )

    def test_overscan_for_zero_length_still_emits(self):
        settings = {
            "overscan": 0,
            "raster_step_x": 0,
            "raster_step_y": 3.0,
            "bidirectional": True,
        }
        self.assertEqual(
            self.MKAdapter._overscan_for(settings, raster=True), "X_BI"
        )

    def test_overscan_horizontal_bidirectional_script(self):
        settings = {
            "part": 0,
            "power": 1000.0,
            "speed": 100.0,
            "color": 0,
            "raster_step_x": 0,
            "raster_step_y": 3.0,
            "bidirectional": True,
        }
        script = self._stage(settings, raster=True)
        self.assertIn("OVERSCAN_H_BI", script)

    def test_overscan_mixed_axes_script(self):
        settings = {
            "part": 0,
            "power": 1000.0,
            "speed": 100.0,
            "color": 0,
            "raster_step_x": 3.0,
            "raster_step_y": 3.0,
            "bidirectional": True,
        }
        script = self._stage(settings, raster=True)
        # Mixed axes resolve to NONE; no single-axis overscan mode is emitted.
        self.assertIn("OVERSCAN_OFF", script)
        self.assertNotIn("OVERSCAN_H_BI", script)


class TestLoader(unittest.TestCase):
    def test_loader_builds_ops_and_elements(self):
        kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        try:
            cglu = (
                "declare_job('test', 'MACHINE', [0.0, 0.0], 1, 1, 0.0, 0.0)\n"
                "declare_layer('Cut', '#ff0000', mode='VECTOR', overscan='NONE', "
                "speed=40.0, frequency=20.0, min_power_1=70.0, max_power_1=70.0)\n"
                "move_xy_to(0.0, 0.0)\n"
                "cut_xy_to(10.0, 10.0)\n"
                "cut_xy_to(20.0, 10.0)\n"
                "end_job()\n"
            )
            from meerk40t.ruida_pa.loader import GlueScriptLoader

            elements = kernel.elements
            with tempfile.NamedTemporaryFile("w", suffix=".cglu", delete=False) as f:
                f.write(cglu)
                pathname = f.name
            try:
                self.assertTrue(GlueScriptLoader.load(kernel, elements, pathname))
                ops = list(elements.op_branch.children)
                self.assertTrue(any(op.type == "op cut" for op in ops))
                elems = list(elements.elem_branch.children)
                self.assertTrue(any("file" == node.type for node in elems))
            finally:
                os.unlink(pathname)
        finally:
            kernel()

    @staticmethod
    def _ruida_pa_plugin():
        from meerk40t.ruida_pa import plugin as ruida_pa_driver

        return ruida_pa_driver.plugin


class TestDevice(unittest.TestCase):
    def test_device_start(self):
        kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        try:
            kernel.console("service device start -i ruida_pa 0\n")
            device = kernel.device
            self.assertIsNotNone(device)
            self.assertEqual(device.name, "RuidaPADevice")
        finally:
            kernel()

    @staticmethod
    def _ruida_pa_plugin():
        from meerk40t.ruida_pa import plugin as ruida_pa_driver

        return ruida_pa_driver.plugin


class TestConnectionDriverLifecycle(unittest.TestCase):
    """`reconnect` rebuilds the driver; `disconnect` tears it down."""

    def _boot(self):
        kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        kernel.console("service device start -i ruida_pa 0\n")
        return kernel, kernel.device

    def test_reconnect_rebuilds_driver(self):
        kernel, device = self._boot()
        try:
            drivers = []

            def factory():
                strict = StrictDriver()
                drivers.append(strict)
                return strict

            device.driver.adapter._make_driver = factory
            device("reconnect\n")
            first = device.driver.adapter._driver
            device("reconnect\n")
            second = device.driver.adapter._driver
            self.assertIsNot(first, second)
            self.assertEqual(len(drivers), 2)
            self.assertIn("disconnect", first.order)
            self.assertIn("close", first.order)
        finally:
            kernel()

    def test_disconnect_tears_down_driver(self):
        kernel, device = self._boot()
        try:
            drivers = []

            def factory():
                strict = StrictDriver()
                drivers.append(strict)
                return strict

            device.driver.adapter._make_driver = factory
            device("connect\n")
            first = device.driver.adapter._driver
            self.assertTrue(device.driver.adapter.driver_exists)
            device("disconnect\n")
            self.assertIsNone(device.driver.adapter._driver)
            self.assertFalse(device.driver.adapter.driver_exists)
            self.assertEqual(device.driver.adapter.connected_status(), "Disabled")
            device("connect\n")
            second = device.driver.adapter._driver
            self.assertIsNot(first, second)
            self.assertEqual(len(drivers), 2)
            self.assertIn("disconnect", first.order)
            self.assertIn("close", first.order)
        finally:
            kernel()

    def test_connected_status_reflects_device_state(self):
        kernel, device = self._boot()
        try:
            # Fresh device: no driver constructed yet → "Disabled".
            self.assertFalse(device.driver.adapter.driver_exists)
            self.assertEqual(device.driver.adapter.connected_status(), "Disabled")
            # The real device exposes `connected` as a read-only property;
            # the status handler must not assign to it (that raised before).
            device.driver.adapter._driver = FakeStatusDriver()
            device.driver.adapter._handle_status_event("TRANSPORT_UDP")
            device.driver.adapter._handle_status_event("CONNECTED")
            self.assertTrue(device.connected)
            self.assertEqual(
                device.driver.adapter.connected_status(), "Connected (UDP)"
            )
            device.driver.adapter._handle_status_event("DISCONNECTED")
            self.assertFalse(device.connected)
            self.assertEqual(device.driver.adapter.connected_status(), "Disconnected")
        finally:
            kernel()

    @staticmethod
    def _ruida_pa_plugin():
        from meerk40t.ruida_pa import plugin as ruida_pa_driver

        return ruida_pa_driver.plugin


class TestDeviceUnits(unittest.TestCase):
    """Bed dimensions follow the global preferred units (Preferences -> Units)."""

    def setUp(self):
        from meerk40t.core.units import Length

        self.Length = Length
        self.kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        self.kernel.console("service device start -i ruida_pa 0\n")
        self.device = self.kernel.device

    def tearDown(self):
        self.kernel()

    def test_bed_dims_expressed_in_global_units(self):
        device = self.device
        units = device._global_units()
        self.assertEqual(
            str(device.bedwidth),
            str(self.Length("24in", preferred_units=units).preferred_length),
        )
        self.assertEqual(
            str(device.bedheight),
            str(self.Length("16in", preferred_units=units).preferred_length),
        )
        self.assertIn("mm", str(device.bedwidth))

    def test_edit_renormalized_to_global_units(self):
        device = self.device
        units = device._global_units()
        device.bedwidth = self.Length("24in").preferred_length
        device.signal("bedwidth", device.bedwidth, device)
        self.kernel.process_queue()
        self.assertEqual(
            str(device.bedwidth),
            str(self.Length("24in", preferred_units=units).preferred_length),
        )

    def test_units_change_reexpresses(self):
        device = self.device
        self.kernel.root.units_name = "cm"
        self.kernel.signal("units", "cm")
        self.kernel.process_queue()
        self.assertEqual(
            str(device.bedwidth),
            str(self.Length("24in", preferred_units="cm").preferred_length),
        )
        self.assertTrue(str(device.bedwidth).endswith("cm"))

    @staticmethod
    def _ruida_pa_plugin():
        from meerk40t.ruida_pa import plugin as ruida_pa_driver

        return ruida_pa_driver.plugin


class TestRpcSupport(unittest.TestCase):
    """RPC (rpyc) support detection and graceful failure reporting."""

    def test_rpc_support_available_reflects_import(self):
        from meerk40t.ruida_pa import mk_adapter

        self.assertEqual(
            mk_adapter.rpc_support_available(), mk_adapter.RpcRdDriver is not None
        )
        self.assertIsInstance(mk_adapter.rpc_support_available(), bool)

    def test_connect_rpc_unavailable_reports_gracefully(self):
        from unittest import mock

        from meerk40t.ruida_pa import mk_adapter

        kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        try:
            kernel.console("service device start -i ruida_pa 0\n")
            device = kernel.device
            messages = []
            kernel.channel("console").watch(lambda m: messages.append(m))
            device.driver_mode = "rpc"
            with mock.patch.object(mk_adapter, "RpcRdDriver", None), mock.patch.object(
                mk_adapter, "_rpc_import_error", ImportError("no rpyc")
            ):
                device("connect\n")
            self.assertTrue(
                any("Connection failed" in str(m) for m in messages),
                messages,
            )
        finally:
            kernel()

    @staticmethod
    def _ruida_pa_plugin():
        from meerk40t.ruida_pa import plugin as ruida_pa_driver

        return ruida_pa_driver.plugin


@unittest.skipUnless(_GUI_AVAILABLE, "GUI tests require wxPython and a display")
class TestControllerPanel(unittest.TestCase):
    """RuidaPA Controller panel color/label/icon driven by ruida-pa status words."""

    def test_controller_state_updates(self):
        import wx

        from meerk40t.ruida_pa.gui.ruidapacontroller import RuidaPaControllerPanel

        kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        try:
            kernel.console("service device start -i ruida_pa 0\n")
            device = kernel.root.device
            app = wx.App(False)
            frame = wx.Frame(None)

            def bg_hex():
                return (
                    panel.button_device_connect.GetBackgroundColour()
                    .GetAsString(wx.C2S_HTML_SYNTAX)
                    .upper()
                )

            panel = RuidaPaControllerPanel(frame, wx.ID_ANY, context=device)
            self.assertEqual(panel.color, panel.initial_color)

            panel.set_button_disconnected()
            self.assertEqual(bg_hex(), panel.disconnected_color.upper())

            device.driver.adapter.connected = True
            panel.update_text("Connected")
            self.assertEqual(panel.color, panel.idle_color)
            panel.update_text_gui(None)
            self.assertEqual(bg_hex(), panel.idle_color.upper())
            panel.on_usb_update(device.path, "Connected")
            self.assertEqual(panel.button_device_connect.GetLabel(), "Connected")
            self.assertEqual(bg_hex(), panel.idle_color.upper())

            panel.update_text("Busy")
            self.assertTrue(panel.busy)
            self.assertEqual(panel.color, panel.busy_color)
            panel.update_text("Plotting")
            self.assertEqual(panel.color, panel.plotting_color)
            panel.update_text("Idle")
            self.assertFalse(panel.busy)
            self.assertEqual(panel.color, panel.idle_color)
            panel.update_text_gui(None)
            self.assertEqual(bg_hex(), panel.idle_color.upper())
            log = panel.text_usb_log.GetValue()
            self.assertIn("Busy", log)
            self.assertIn("Idle", log)

            device.driver.adapter.connected = False
            panel.on_usb_update(device.path, "Disconnected")
            self.assertEqual(panel.button_device_connect.GetLabel(), "Disconnected")
            self.assertEqual(bg_hex(), panel.disconnected_color.upper())

            device.driver.adapter.connected = True
            device.driver.adapter.transport_type = "udp"
            panel.update_text("Connected (UDP)")
            panel.on_usb_update(device.path, "Connected (UDP)")
            self.assertEqual(panel.button_device_connect.GetLabel(), "Connected (UDP)")
            self.assertEqual(bg_hex(), panel.idle_color.upper())

            panel.set_button_initial()
            self.assertEqual(bg_hex(), panel.initial_color.upper())

            panel.on_usb_update(device.path, "Disabled")
            self.assertEqual(panel.button_device_connect.GetLabel(), "Disabled")
            self.assertEqual(bg_hex(), panel.initial_color.upper())

            frame.Destroy()
            app.Destroy()
        finally:
            kernel()

    def test_button_busy_guard(self):
        import wx

        from meerk40t.ruida_pa.gui.ruidapacontroller import RuidaPaControllerPanel

        kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        try:
            kernel.console("service device start -i ruida_pa 0\n")
            device = kernel.root.device
            app = wx.App(False)
            frame = wx.Frame(None)
            panel = RuidaPaControllerPanel(frame, wx.ID_ANY, context=device)

            device.driver.adapter.job_running = True
            panel.on_button_start_connection(None)
            panel.update_text_gui(None)
            self.assertIn(
                "Job in progress. Abort the job or wait for it to complete.",
                panel.text_usb_log.GetValue(),
            )
            # The ignored press must not construct a driver or change state.
            self.assertFalse(device.driver.adapter.driver_exists)
            self.assertIsNone(device.driver.adapter._driver)

            frame.Destroy()
            app.Destroy()
        finally:
            kernel()

    def test_button_press_round_trip(self):
        import wx

        from meerk40t.ruida_pa.gui.ruidapacontroller import RuidaPaControllerPanel

        kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        try:
            kernel.console("service device start -i ruida_pa 0\n")
            device = kernel.root.device
            app = wx.App(False)
            frame = wx.Frame(None)

            def bg_hex():
                return (
                    panel.button_device_connect.GetBackgroundColour()
                    .GetAsString(wx.C2S_HTML_SYNTAX)
                    .upper()
                )

            drivers = []

            def factory():
                strict = StrictDriver()
                drivers.append(strict)
                return strict

            device.driver.adapter._make_driver = factory
            panel = RuidaPaControllerPanel(frame, wx.ID_ANY, context=device)
            # Attach the status listener the way the real window does.
            kernel.listen("pipe;usb_status", panel.on_usb_update, panel)
            kernel.process_queue()

            # First press: no driver exists → connect constructs one.
            panel.on_button_start_connection(None)
            kernel.process_queue()
            self.assertTrue(device.driver.adapter.driver_exists)
            self.assertEqual(len(drivers), 1)

            # Second press: driver exists → teardown back to the initial state.
            panel.on_button_start_connection(None)
            kernel.process_queue()
            self.assertFalse(device.driver.adapter.driver_exists)
            self.assertIsNone(device.driver.adapter._driver)
            self.assertEqual(panel.button_device_connect.GetLabel(), "Disabled")
            self.assertEqual(bg_hex(), panel.initial_color.upper())

            frame.Destroy()
            app.Destroy()
        finally:
            kernel()

    @staticmethod
    def _ruida_pa_plugin():
        from meerk40t.ruida_pa import plugin as ruida_pa_driver

        return ruida_pa_driver.plugin


class StubAdapter:
    """Adapter stub that records write_tail() calls; all other calls no-op."""

    def __init__(self):
        self.tails = 0
        self.job_running = False

    def write_header(self, queue):
        pass

    def write_settings(self, settings, raster=False):
        pass

    def write_tail(self):
        self.tails += 1

    def power_range(self, *a):
        pass

    def cut_speed(self, *a):
        pass

    def mark(self, *a):
        pass

    def jump(self, *a):
        pass

    def pierce(self, *a):
        pass


class TestDriverJobIdle(unittest.TestCase):
    """RuidaPADriver reports Idle when a plot job finishes."""

    def test_plot_start_emits_idle(self):
        from meerk40t.core.cutcode.linecut import LineCut

        kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        try:
            kernel.console("service device start -i ruida_pa 0\n")
            device = kernel.root.device

            stub = StubAdapter()
            device.driver.adapter = stub
            events = []
            device.channel(f"{device.safe_label}/events").watch(events.append)
            cut = LineCut(
                (0, 0),
                (10000, 10000),
                settings={"power": 700.0, "speed": 40.0, "color": "#ff0000"},
            )
            device.driver.queue.append(cut)
            device.driver.plot_start()
            self.assertEqual(stub.tails, 1)
            self.assertTrue(events and events[-1].endswith("Idle"), events)
        finally:
            kernel()

    @staticmethod
    def _ruida_pa_plugin():
        from meerk40t.ruida_pa import plugin as ruida_pa_driver

        return ruida_pa_driver.plugin


class TestJobRunningWarning(unittest.TestCase):
    """JobRunningError from ruida-pa is reported as a "Job Running" warning."""

    def setUp(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        self.service = FakeService()
        self.adapter = MKAdapter(self.service)

    def test_live_command_warns_instead_of_raising(self):
        from ruida_pa.rpascript.gluescript import JobRunningError

        class RaisingDriver:
            def jog_xy_to(self, x, y):
                raise JobRunningError("busy")

        self.adapter._driver = RaisingDriver()
        result = self.adapter.jog_xy_to(1000.0, 2000.0)
        self.assertIsNone(result)
        recorded = [m[1] for m in self.service.messages]
        self.assertIn("Job Running", recorded)

    def test_live_command_still_runs_when_idle(self):
        rec = RecordingDriver()
        self.adapter._driver = rec
        self.adapter.jog_xy_to(1000.0, 2000.0)
        self.assertEqual(rec.calls[-1], ("jog_xy_to", 1.0, 2.0))

    def test_job_control_commands_not_swallowed(self):
        class ControlDriver:
            def __init__(self):
                self.calls = []

            def pause(self):
                self.calls.append("pause")

            def resume(self):
                self.calls.append("resume")

            def stop_job(self):
                self.calls.append("stop_job")

        driver = ControlDriver()
        self.adapter._driver = driver
        self.adapter.pause()
        self.adapter.resume()
        self.adapter.stop_job()
        self.assertEqual(driver.calls, ["pause", "resume", "stop_job"])

    def test_plot_start_guard_warns_and_skips(self):
        from meerk40t.core.cutcode.linecut import LineCut

        kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        try:
            kernel.console("service device start -i ruida_pa 0\n")
            device = kernel.root.device
            driver = device.driver
            driver.adapter.job_running = True
            events = []
            device.channel(f"{device.safe_label}/events").watch(events.append)
            cut = LineCut(
                (0, 0),
                (10000, 10000),
                settings={"power": 700.0, "speed": 40.0, "color": "#ff0000"},
            )
            driver.queue.append(cut)
            result = driver.plot_start()
            self.assertFalse(result)
            stripped = [e.strip() for e in events]
            self.assertIn("Job Running", stripped)
            self.assertNotIn("Plotting", stripped)
            self.assertNotIn("Idle", stripped)
            self.assertEqual(driver.queue, [])
            self.assertEqual(driver.get_internal_queue_status(), (0, 0))
        finally:
            kernel()

    @staticmethod
    def _ruida_pa_plugin():
        from meerk40t.ruida_pa import plugin as ruida_pa_driver

        return ruida_pa_driver.plugin


class TestDriverPerJobSpeedPowerState(unittest.TestCase):
    """Every plot_start run re-arms per-job speed/power state.

    Regression tests for the cut_speed()/power_range() emission bug: a
    repeat run of the same job must re-emit both with the layer's speed
    (not the Parameters fallback), and a multi-layer job must emit each
    layer's speed/power. Uses the real RuidaPADriver with a recording
    stub adapter — no kernel bootstrap, no hardware.
    """

    SETTINGS_L1 = {
        "part": 0,
        "desc": "Layer 1",
        "color": "#00ffff",
        "speed": 150.0,
        "frequency": 30.0,
        "power": 150,
    }
    SETTINGS_L2 = {
        "part": 1,
        "desc": "Layer 2",
        "color": "#ff0000",
        "speed": 200.0,
        "frequency": 30.0,
        "power": 300,
    }

    def _driver(self):
        from meerk40t.ruida_pa.driver import RuidaPADriver

        service = FakeService()
        driver = RuidaPADriver(service)
        driver.adapter = RecordingAdapter(service)
        return driver

    def _rectangle(self):
        """The reported 20x30 mm rectangle: 4 LineCuts sharing one settings dict."""
        from meerk40t.core.cutcode.linecut import LineCut

        points = [
            ((380000, 190000), (360000, 190000)),
            ((360000, 190000), (360000, 220000)),
            ((360000, 220000), (380000, 220000)),
            ((380000, 220000), (380000, 190000)),
        ]
        settings = dict(self.SETTINGS_L1)
        return [LineCut(start, end, settings=settings) for start, end in points]

    def _run(self, driver, queue):
        """Run plot_start() once; return the recorded calls and clear them."""
        driver.queue = queue
        driver.plot_start()
        calls = list(driver.adapter.calls)
        driver.adapter.calls = []
        return calls

    def test_repeat_run_emits_cut_speed_and_power_range(self):
        driver = self._driver()
        run1 = self._run(driver, self._rectangle())
        run2 = self._run(driver, self._rectangle())
        for calls in (run1, run2):
            self.assertEqual(calls.count(("cut_speed", (150.0,))), 1)
            self.assertEqual(calls.count(("power_range", (15.0, 15.0))), 1)
            names = [name for name, _ in calls]
            self.assertLess(names.index("cut_speed"), names.index("move_xy_to"))
            self.assertLess(names.index("move_xy_to"), names.index("power_range"))
            self.assertLess(names.index("power_range"), names.index("cut_xy_to"))
        motion = ("cut_speed", "move_xy_to", "power_range", "cut_xy_to")
        filtered = [
            [call for call in calls if call[0] in motion] for calls in (run1, run2)
        ]
        self.assertEqual(filtered[1], filtered[0])

    def test_two_layer_job_emits_per_layer_speed_power(self):
        from meerk40t.core.cutcode.linecut import LineCut

        driver = self._driver()
        queue = [
            LineCut((0, 0), (20000, 0), settings=dict(self.SETTINGS_L1)),
            LineCut((20000, 0), (20000, 20000), settings=dict(self.SETTINGS_L2)),
        ]
        calls = self._run(driver, queue)
        layers = [args for name, args in calls if name == "declare_layer"]
        self.assertEqual(len(layers), 2)
        # declare_layer args: (label, color, mode, overscan, speed, ...).
        self.assertEqual([args[4] for args in layers], [150.0, 200.0])
        speeds = [args[0] for name, args in calls if name == "cut_speed"]
        for value in (150.0, 200.0):
            self.assertIn(value, speeds)
        powers = [args for name, args in calls if name == "power_range"]
        for value in ((15.0, 15.0), (30.0, 30.0)):
            self.assertIn(value, powers)


class _ThemesStub:
    def set_window_colors(self, window):
        pass


class FakeConnectionService:
    """Minimal service for ConnectionPanel unit tests (records commands)."""

    def __init__(self):
        self.driver_mode = "direct"
        self.connection_mode = "auto"
        self.network_protocol = "udp"
        self.network_host = ""
        self.usb_device = ""
        self.magic = 0x88
        self.rpc_host = "127.0.0.1"
        self.rpc_port = 18812
        self.rpc_token = ""
        self.rpc_timeout = 30.0
        self.enable_power_scaling = False
        self.power_floor = 8.0
        self.themes = _ThemesStub()
        self.commands = []

    def __call__(self, data, **kwargs):
        self.commands.append(data.strip())


@unittest.skipUnless(_GUI_AVAILABLE, "GUI tests require wxPython and a display")
class TestConnectionPanelApply(unittest.TestCase):
    """The Apply/Connect button rebuilds or dispatches disconnect+connect."""

    def setUp(self):
        import wx

        from meerk40t.ruida_pa.gui.ruidapaconfig import ConnectionPanel

        self.app = wx.App(False)
        self.frame = wx.Frame(None)
        self.service = FakeConnectionService()
        self.panel = ConnectionPanel(self.frame, wx.ID_ANY, context=self.service)

    def tearDown(self):
        self.frame.Destroy()
        self.app.Destroy()

    def test_unchanged_uses_disconnect_connect(self):
        self.panel.on_button_apply(None)
        self.assertEqual(self.service.commands, ["disconnect", "connect"])

    def test_driver_mode_change_uses_reconnect(self):
        self.panel._set_driver_mode("rpc")
        self.panel.on_button_apply(None)
        self.assertEqual(self.service.commands, ["reconnect"])
        self.assertEqual(self.service.driver_mode, "rpc")

    def test_connection_mode_change_uses_reconnect(self):
        self.panel._set_connection_mode("network")
        self.panel.on_button_apply(None)
        self.assertEqual(self.service.commands, ["reconnect"])
        self.assertEqual(self.service.connection_mode, "network")

    def test_protocol_change_uses_reconnect(self):
        self.panel._set_protocol("tcp")
        self.panel.on_button_apply(None)
        self.assertEqual(self.service.commands, ["reconnect"])
        self.assertEqual(self.service.network_protocol, "tcp")

    def test_rpc_field_change_uses_reconnect(self):
        self.panel.text_rpc_host.SetValue("10.0.0.5")
        self.panel.on_button_apply(None)
        self.assertEqual(self.service.commands, ["reconnect"])
        self.assertEqual(self.service.rpc_host, "10.0.0.5")

    def test_network_field_change_uses_disconnect_connect(self):
        self.panel.text_host.SetValue("192.168.1.50")
        self.panel.on_button_apply(None)
        self.assertEqual(self.service.commands, ["disconnect", "connect"])
        self.assertEqual(self.service.network_host, "192.168.1.50")
        self.assertEqual(self.service.driver_mode, "direct")


class TestCoordinateTransforms(unittest.TestCase):
    """Scene<->native coordinate transforms selected by home_corner."""

    W = 609600.0  # 24in in µm
    H = 406400.0  # 16in in µm

    def setUp(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        self.service = FakeService()
        self.adapter = MKAdapter(self.service)

    def _set_corner(self, corner):
        self.service.home_corner = corner
        self.adapter._bed_x_um = self.W
        self.adapter._bed_y_um = self.H
        self.adapter._select_transforms()

    def test_top_left_identity(self):
        self._set_corner("top-left")
        self.assertEqual(self.adapter._to_native(1000.0, 2000.0), (1000.0, 2000.0))
        self.assertEqual(self.adapter._to_native_delta(300.0, -400.0), (300.0, -400.0))
        self.assertEqual(self.adapter._from_native(1000.0, 2000.0), (1000.0, 2000.0))

    def test_top_right_flips_x(self):
        self._set_corner("top-right")
        self.assertEqual(self.adapter._to_native(0.0, 0.0), (self.W, 0.0))
        self.assertEqual(self.adapter._to_native(self.W, self.H), (0.0, self.H))
        self.assertEqual(self.adapter._to_native_delta(300.0, -400.0), (-300.0, -400.0))
        self.assertEqual(self.adapter._from_native(self.W, 0.0), (0.0, 0.0))

    def test_bottom_left_flips_y(self):
        self._set_corner("bottom-left")
        self.assertEqual(self.adapter._to_native(0.0, 0.0), (0.0, self.H))
        self.assertEqual(self.adapter._to_native_delta(300.0, -400.0), (300.0, 400.0))
        self.assertEqual(self.adapter._from_native(0.0, self.H), (0.0, 0.0))

    def test_bottom_right_flips_both(self):
        self._set_corner("bottom-right")
        self.assertEqual(self.adapter._to_native(0.0, 0.0), (self.W, self.H))
        self.assertEqual(self.adapter._to_native_delta(300.0, -400.0), (-300.0, 400.0))

    def test_round_trip_all_corners(self):
        points = [(0.0, 0.0), (1000.0, 2000.0), (self.W, self.H), (12345.6, 6789.1)]
        for corner in ("top-left", "top-right", "bottom-left", "bottom-right"):
            self._set_corner(corner)
            for px, py in points:
                nx, ny = self.adapter._to_native(px, py)
                rx, ry = self.adapter._from_native(nx, ny)
                self.assertAlmostEqual(rx, px, places=3, msg=f"{corner} x")
                self.assertAlmostEqual(ry, py, places=3, msg=f"{corner} y")

    def test_jog_xy_rel_not_swapped(self):
        self._set_corner("top-left")
        rec = RecordingDriver()
        self.adapter._driver = rec
        self.adapter.jog_xy_rel(1000.0, -2000.0)
        self.assertEqual(rec.calls[-1], ("jog_xy_rel", 1.0, -2.0))

    def test_jog_xy_rel_top_right_flips_x(self):
        self._set_corner("top-right")
        rec = RecordingDriver()
        self.adapter._driver = rec
        self.adapter.jog_xy_rel(1000.0, -2000.0)
        self.assertEqual(rec.calls[-1], ("jog_xy_rel", -1.0, -2.0))

    def test_mark_applies_transform(self):
        self._set_corner("top-right")
        rec = RecordingDriver()
        self.adapter._driver = rec
        self.adapter.mark(1000.0, 2000.0)
        self.assertEqual(rec.calls[-1], ("cut_xy_to", (self.W - 1000.0) / 1000.0, 2.0))

    def test_status_position_top_right(self):
        self._set_corner("top-right")
        self.adapter._handle_status_dict(
            {"POSITION_X": (self.W / 1000.0, "mm"), "POSITION_Y": (0.0, "mm")}
        )
        self.assertEqual(self.adapter.native_x, 0.0)
        self.assertEqual(self.adapter.native_y, 0.0)

    def test_apply_current_status_populates(self):
        class FakeDriver:
            current_status = {
                "BED_SIZE_X": (1000.0, "mm"),
                "BED_SIZE_Y": (800.0, "mm"),
                "CARD_ID": ("CARD", "ABC123"),
            }

        self.adapter._driver = FakeDriver()
        self.adapter._apply_current_status()
        self.assertEqual(self.adapter.bed_x, 1000.0)
        self.assertEqual(self.adapter.bed_y, 800.0)
        self.assertEqual(self.adapter.card_id, "ABC123")
        self.assertEqual(self.adapter._bed_x_um, 1000000.0)
        self.assertEqual(self.adapter._bed_y_um, 800000.0)


class TestHomeMapping(unittest.TestCase):
    """Home lands on MeerK40t (0,0) -> Ruida (W,0) for a top-right machine."""

    def _boot(self):
        kernel = bootstrap.bootstrap(plugins=[self._ruida_pa_plugin()])
        kernel.console("service device start -i ruida_pa 0\n")
        return kernel, kernel.device

    def test_home_moves_to_scene_origin(self):
        kernel, device = self._boot()
        try:
            driver = device.driver
            device.home_corner = "top-right"
            driver.adapter._bed_x_um = 609600.0
            driver.adapter._bed_y_um = 406400.0
            driver.adapter._select_transforms()

            rec = RecordingDriver()
            driver.adapter._driver = rec

            driver.home()
            self.assertEqual(rec.calls[-1], ("jog_xy_to", 609.6, 0.0))
        finally:
            kernel()

    def test_physical_home_moves_to_scene_origin(self):
        kernel, device = self._boot()
        try:
            driver = device.driver
            device.home_corner = "top-right"
            driver.adapter._bed_x_um = 609600.0
            driver.adapter._bed_y_um = 406400.0
            driver.adapter._select_transforms()

            rec = RecordingDriver()
            driver.adapter._driver = rec

            driver.physical_home()
            self.assertEqual(rec.calls[-1], ("jog_xy_to", 609.6, 0.0))
        finally:
            kernel()

    @staticmethod
    def _ruida_pa_plugin():
        from meerk40t.ruida_pa import plugin as ruida_pa_driver

        return ruida_pa_driver.plugin


class TestConnectedReadsStatusOnce(unittest.TestCase):
    """A single CONNECTED status event reads current_status exactly once."""

    def test_connected_reads_current_status_once(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        service = FakeService()
        adapter = MKAdapter(service)

        class FakeDriver:
            def __init__(self):
                self.reads = 0

            @property
            def current_status(self):
                self.reads += 1
                return {
                    "TRANSPORT": "TRANSPORT_TCP",
                    "CARD_ID": ("CARD", "ABC123"),
                    "BED_SIZE_X": (1000.0, "mm"),
                    "BED_SIZE_Y": (800.0, "mm"),
                }

        fake = FakeDriver()
        adapter._driver = fake

        adapter._handle_status_event("CONNECTED")

        self.assertEqual(fake.reads, 1)
        self.assertTrue(adapter.connected)
        self.assertEqual(adapter.card_id, "ABC123")
        self.assertEqual(adapter.bed_x, 1000.0)
        self.assertIn(("pipe;usb_status", "Connected (TCP)"), service.signals)


class TestEventWorkerSerialization(unittest.TestCase):
    """The event worker applies status/error/reply callbacks in FIFO order.

    Registered listeners only enqueue; a single worker thread drains the
    queue, so controller state is never updated concurrently and events are
    applied in arrival order (fixes the delayed/reversed RPC event symptom).
    """

    def _wait_until(self, predicate, timeout=5.0):
        import time

        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def test_on_error_enqueues_and_worker_applies_in_order(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        service = FakeService()
        adapter = MKAdapter(service)
        adapter._start_event_worker()
        try:
            adapter._on_error("first")
            adapter._on_error("second")
            adapter._on_error("third")
            self.assertTrue(
                self._wait_until(lambda: len(service.messages) >= 3),
                "worker did not apply the queued error events",
            )
            emitted = [m[1] for m in service.messages]
            self.assertEqual(emitted, ["first", "second", "third"])
        finally:
            adapter.close()

    def test_job_running_transitions_apply_in_order(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        service = FakeService()
        adapter = MKAdapter(service)
        adapter._start_event_worker()
        try:
            adapter._on_status({"MACHINE_STATUS_JOB_RUNNING": True})
            adapter._on_status({"MACHINE_STATUS_JOB_RUNNING": False})
            self.assertTrue(
                self._wait_until(lambda: len(service.messages) >= 2),
                "worker did not apply the job-running events",
            )
            emitted = [m[1] for m in service.messages]
            self.assertEqual(emitted, ["Busy", "Idle"])
            self.assertFalse(adapter.job_running)
        finally:
            adapter.close()

    def test_close_stops_worker(self):
        from meerk40t.ruida_pa.mk_adapter import MKAdapter

        service = FakeService()
        adapter = MKAdapter(service)
        adapter._start_event_worker()
        worker = adapter._event_worker
        self.assertIsNotNone(worker)
        self.assertTrue(worker.is_alive())
        adapter.close()
        self.assertIsNone(adapter._event_worker)
        self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
